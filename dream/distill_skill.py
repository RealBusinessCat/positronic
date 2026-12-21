#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Procedural skill distillation helper for Positronic (versioned SKILL.md playbooks).

Why this exists:
    Memory records *what happened*; a skill records *how to do a recurring task*.
    When the nightly dream cycle (Pass 4) or a human notices a repeatable
    workflow, this helper turns it into a small, validated, versioned playbook
    at ``<data dir>/skills/<slug>/SKILL.md`` that the harness lists with
    ``list_skills()`` and loads on demand with ``read_skill(slug)``.

Safety guarantees:
    - Strict slug validation (lowercase letters, digits and hyphens; max 64
      characters), the same rule the harness uses, so every distilled skill is
      loadable. The resolved skill directory must stay inside the skills
      directory, which blocks path traversal.
    - A SKILL.md must have YAML frontmatter (name, description, version,
      updated) and the sections "## When to use", "## Procedure" and
      "## Pitfalls" before anything is written.
    - Before updating an existing SKILL.md, a timestamped
      ``SKILL.md.prev-YYYYMMDD-HHMMSS`` backup is kept. Skills are never deleted.
    - Atomic temp-file + os.replace writes, so a crash never leaves a half file.
    - The local model is only called when ``--live`` is given explicitly.

Environment variables:
    POSITRONIC_DATA_DIR / AGENT_DATA_DIR  Data directory (default ./data);
                                          skills live in <data dir>/skills.
    LLM_BASE_URL                          Local model server (default http://127.0.0.1:8080).
    AGENT_NAME                            Agent display name used in the prompt (default Assistant).
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import urllib.parse
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

VERSION = "1.0.0"

def _configured_tz():
    """Timezone: AGENT_TIMEZONE env, then "timezone" in AGENT_CONFIG/config.json, else system local."""
    name = os.environ.get("AGENT_TIMEZONE", "").strip()
    if not name:
        cfg_path = os.environ.get("AGENT_CONFIG", "./config.json")
        try:
            with open(cfg_path, encoding="utf-8") as f:
                name = str((json.load(f) or {}).get("timezone") or "").strip()
        except Exception:
            name = ""
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            return dt.timezone.utc
    return None


LOCAL_TZ = _configured_tz()


def local_now():
    return dt.datetime.now(LOCAL_TZ) if LOCAL_TZ is not None else dt.datetime.now().astimezone()


def to_local(ts):
    """Attach/convert to the configured timezone (naive stamps are treated as local wall time)."""
    if LOCAL_TZ is None:
        return ts.astimezone()
    if ts.tzinfo is None:
        return ts.replace(tzinfo=LOCAL_TZ)
    return ts.astimezone(LOCAL_TZ)

DATA_DIR = Path(os.environ.get("POSITRONIC_DATA_DIR") or os.environ.get("AGENT_DATA_DIR") or "./data")
DEFAULT_SKILLS_DIR = DATA_DIR / "skills"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
THINK_RE = re.compile(r"<think>.*?</think>", re.S)
_LLM_URL = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
_PARSED_LLM = urllib.parse.urlparse(_LLM_URL if "://" in _LLM_URL else "http://" + _LLM_URL)
MODEL_SCHEME = _PARSED_LLM.scheme or "http"
MODEL_HOST = _PARSED_LLM.hostname or "127.0.0.1"
MODEL_PORT = _PARSED_LLM.port or (443 if MODEL_SCHEME == "https" else 80)
AGENT_NAME = os.environ.get("AGENT_NAME", "Assistant")
REQUIRED_FRONTMATTER = ("name", "description", "version", "updated")
REQUIRED_SECTIONS = ("## When to use", "## Procedure", "## Pitfalls")


def parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    meta: dict[str, Any] = {}
    body = raw
    if raw.startswith("---\n") or raw.startswith("---\r\n"):
        lines = raw.splitlines()
        end_idx = None
        for i in range(1, min(len(lines), 80)):
            if lines[i].strip() == "---":
                end_idx = i
                break
        if end_idx is not None:
            for line in lines[1:end_idx]:
                s = line.strip()
                if not s or s.startswith("#") or ":" not in s:
                    continue
                k, v = s.split(":", 1)
                k = k.strip().lower()
                v = v.strip()
                if not k:
                    continue
                if v.startswith("[") and v.endswith("]"):
                    meta[k] = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
                else:
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                        v = v[1:-1]
                    meta[k] = v
            body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def validate_skill_markdown(slug: str, raw: str) -> list[str]:
    problems: list[str] = []
    if not SLUG_RE.match(slug):
        problems.append(f"invalid slug: {slug!r}")
    meta, body = parse_frontmatter(raw)
    if not meta:
        problems.append("missing YAML frontmatter block (--- ... ---)")
    for req in REQUIRED_FRONTMATTER:
        if not str(meta.get(req) or "").strip():
            problems.append(f"missing frontmatter field: {req}")
    if len(body.strip()) < 80:
        problems.append("skill body too short (<80 chars)")
    for sec in REQUIRED_SECTIONS:
        if sec.lower() not in body.lower():
            problems.append(f"missing required section: {sec}")
    return problems


SECRET_PATTERNS = [
    re.compile(r"""(?i)(["\']?\b(?:password|passwd|pass|token|secret|api[_-]?key|x-core-token|x-api-key)\b["\']?\s*[:=]\s*["\']?)[^\s"',;}{]+"""),
    re.compile(r"(?i)\b(?:Basic|Bearer)\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"""(?i)(["\']?\bauthorization\b["\']?\s*[:=]\s*["\']?)(?:(?:Bearer|Basic)\s+)?[^\s"',;}{]+"""),
    re.compile(r"\b(?:https?|ftp)://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"\b(?:sk|xai|ghp|gho|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\bnsec1[02-9ac-hj-np-z]{20,}\b"),
]


def scrub(text: str) -> str:
    """Best-effort redaction of secrets before a distilled skill is written."""
    for idx, pat in enumerate(SECRET_PATTERNS):
        text = pat.sub(lambda m: m.group(1) + "[redacted]", text) if idx in (0, 2) else pat.sub("[redacted]", text)
    return text


MAX_SKILL_BYTES = 256 * 1024


def safe_write_skill(
    slug: str,
    markdown: str,
    skills_dir: Path = DEFAULT_SKILLS_DIR,
    dry_run: bool = False,
) -> dict[str, Any]:
    if len(markdown.encode("utf-8")) > MAX_SKILL_BYTES:
        raise ValueError("skill too large: max %d bytes" % MAX_SKILL_BYTES)
    # Never write secrets that a model may have copied into a skill.
    markdown = scrub(markdown)
    problems = validate_skill_markdown(slug, markdown)
    if problems:
        raise ValueError("skill validation failed: " + "; ".join(problems))

    base = skills_dir.resolve()
    skill_dir = (base / slug).resolve()
    try:
        inside = os.path.commonpath([str(skill_dir), str(base)]) == str(base)
    except ValueError:
        inside = False
    if not inside or skill_dir == base:
        raise ValueError("path traversal rejected")
    target = skill_dir / "SKILL.md"
    backup_path: str | None = None

    if dry_run:
        return {"slug": slug, "target": str(target), "dry_run": True, "bytes": len(markdown.encode("utf-8"))}

    skill_dir.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise ValueError("refusing to replace a symlinked SKILL.md")
    if target.is_file():
        existing = target.read_text(encoding="utf-8", errors="replace")
        if existing.strip() == markdown.strip():
            return {"slug": slug, "target": str(target), "changed": False, "backup": None}
        stamp = local_now().strftime("%Y%m%d-%H%M%S")
        bak = skill_dir / f"SKILL.md.prev-{stamp}"
        shutil.copy2(target, bak)
        os.chmod(bak, 0o640)
        backup_path = str(bak)

    tmp = skill_dir / f".SKILL.md.tmp.{os.getpid()}.{os.urandom(4).hex()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(markdown.rstrip() + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o640)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return {"slug": slug, "target": str(target), "changed": True, "backup": backup_path}


def distill_with_model(
    slug: str,
    source_text: str,
    existing_skill: str | None = None,
    timeout: float = 180.0,
) -> str:
    today = local_now().date().isoformat()
    system = (
        f"You are {AGENT_NAME}, distilling a reusable procedural skill playbook (SKILL.md) "
        "from your own real lessons and reports. Output ONLY valid Markdown starting with YAML frontmatter "
        "(---\nname: ...\ndescription: ...\nversion: ...\ntags: [...]\nupdated: YYYY-MM-DD\n---) "
        "and containing these exact sections: ## When to use, ## Procedure, ## Verification, ## Pitfalls. "
        "Keep it concise (<4000 chars), concrete, and directly actionable."
    )
    user = (
        f"Target skill slug: {slug}\n"
        f"Today's date: {today}\n"
        + (f"\nExisting skill to refine (preserve valid rules, bump patch version):\n{existing_skill[:3500]}\n" if existing_skill else "")
        + f"\nRecent lessons / sprint notes to distill:\n{source_text[:12000]}"
    )
    payload = json.dumps({
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": 1800,
        "temperature": 0.25,
        "stream": False,
        "reasoning_effort": "none",
    }).encode("utf-8")
    conn_cls = http.client.HTTPSConnection if MODEL_SCHEME == "https" else http.client.HTTPConnection
    conn = conn_cls(MODEL_HOST, MODEL_PORT, timeout=timeout)
    try:
        conn.request("POST", "/v1/chat/completions", body=payload, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read(4 * 1024 * 1024)
        if resp.status != 200:
            raise RuntimeError(f"model HTTP {resp.status}: {raw[:200].decode('utf-8', 'replace')}")
        data = json.loads(raw.decode("utf-8", "replace"))
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return THINK_RE.sub("", content).strip()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def list_all_skills(skills_dir: Path = DEFAULT_SKILLS_DIR) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not skills_dir.is_dir():
        return out
    for child in sorted(skills_dir.iterdir()):
        if not child.is_dir() or not SLUG_RE.match(child.name):
            continue
        p = child / "SKILL.md"
        if not p.is_file():
            continue
        raw = p.read_text(encoding="utf-8", errors="replace")
        meta, _ = parse_frontmatter(raw)
        probs = validate_skill_markdown(child.name, raw)
        out.append({
            "slug": child.name,
            "name": meta.get("name") or child.name,
            "version": meta.get("version") or "1.0.0",
            "updated": meta.get("updated") or "",
            "size_bytes": p.stat().st_size,
            "valid": len(probs) == 0,
            "problems": probs,
        })
    return out


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="distill_skill.py",
        description="Procedural skill distillation and validation helper for Positronic.",
    )
    ap.add_argument("--skills-dir", default=str(DEFAULT_SKILLS_DIR), help=f"skills directory (default {DEFAULT_SKILLS_DIR})")
    ap.add_argument("--list", action="store_true", help="list installed skills and validation status")
    ap.add_argument("--validate", action="store_true", help="validate all skills (exit non-zero if any invalid)")
    ap.add_argument("--slug", default=None, help="target skill slug (e.g. small-verifiable-steps)")
    ap.add_argument("--from-file", default=None, help="read finished SKILL.md markdown from file and install safely")
    ap.add_argument("--distill-from", default=None, help="source lessons/report file to distill using local model (--live)")
    ap.add_argument("--live", action="store_true", help="allow a live call to the local model (LLM_BASE_URL) for distillation")
    ap.add_argument("--dry-run", action="store_true", help="validate/preview without writing files")
    ap.add_argument("--version", action="version", version=VERSION)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    skills_dir = Path(args.skills_dir)

    if args.list or args.validate:
        items = list_all_skills(skills_dir)
        print(json.dumps(items, indent=2, ensure_ascii=False))
        if args.validate and any(not it["valid"] for it in items):
            return 1
        return 0

    if args.from_file:
        if not args.slug:
            print("error: --slug is required with --from-file", file=sys.stderr)
            return 2
        md = Path(args.from_file).read_text(encoding="utf-8")
        res = safe_write_skill(args.slug, md, skills_dir=skills_dir, dry_run=args.dry_run)
        print(json.dumps(res, indent=2))
        return 0

    if args.distill_from:
        if not args.slug or not SLUG_RE.match(args.slug):
            print("error: valid --slug is required with --distill-from", file=sys.stderr)
            return 2
        if not args.live:
            print("error: --live is required to call the local model for distillation", file=sys.stderr)
            return 2
        src = Path(args.distill_from).read_text(encoding="utf-8", errors="replace")
        existing_path = skills_dir / args.slug / "SKILL.md"
        existing = existing_path.read_text(encoding="utf-8", errors="replace") if existing_path.is_file() else None
        md = distill_with_model(args.slug, src, existing_skill=existing)
        res = safe_write_skill(args.slug, md, skills_dir=skills_dir, dry_run=args.dry_run)
        print(json.dumps(res, indent=2))
        return 0

    print("Use --help to see available commands.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
