#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Golden regression eval suite for Positronic.

Why this exists:
    Small behaviour checks catch regressions early, before a change reaches a
    running agent. Most checks are deterministic: they need no model and run in
    a few seconds. Optional live checks send a handful of prompts to a real
    model server.

Deterministic checks:
    - CLI hygiene: every entry point answers --help with exit code 0
    - Loop breaker: repeated identical failing tool calls, repeated length
      cut-offs, and the spatial "wedged" detector
    - Memory: append-only writes and FTS5/BM25 search across sources
    - Skills: example skills load and pass the skill format validator
    - Security: SSRF blocks, feature flags, secret scrubbing, safe file paths
    - OWASP static hygiene: no eval/exec, no shell=True, no pickle
    - Dream cycle: failure replay is wired into the nightly passes

Live checks (--live), run one at a time against LLM_BASE_URL:
    - instruction following, JSON formatting, refusing to invent a memory,
      and recovering after a loop-breaker style correction

Scorecards (JSON + Markdown) are saved to <data dir>/evals/results/ unless
--no-save is given. Exit code 0 means every case passed.

Usage:
    PYTHONDONTWRITEBYTECODE=1 python3 evals/run_golden_evals.py --deterministic-only
    LLM_BASE_URL=http://127.0.0.1:8080/v1 python3 evals/run_golden_evals.py --live
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

sys.dont_write_bytecode = True

VERSION = "1.0.0"

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
DREAM = REPO / "dream"
for _p in (str(SRC), str(DREAM)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

DATA_ROOT = Path(os.environ.get("POSITRONIC_DATA_DIR") or os.environ.get("AGENT_DATA_DIR") or (REPO / "data")).resolve()
DEFAULT_RESULTS_DIR = DATA_ROOT / "evals" / "results"
DEFAULT_MODEL_URL = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1")
THINK_RE = re.compile(r"<think>.*?</think>", re.S)

# Isolated scratch data dir so evals never touch a real agent's memory.
_SCRATCH = Path(tempfile.mkdtemp(prefix="positronic-evals-"))
os.environ["AGENT_DATA_DIR"] = str(_SCRATCH / "data")
os.environ["POSITRONIC_DATA_DIR"] = str(_SCRATCH / "data")
os.environ["AGENT_WORK_DIR"] = str(_SCRATCH / "work")


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_cmd(argv: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False,
                          env=_env(), cwd=str(_SCRATCH))


def _seed_example_skills() -> None:
    dst = _SCRATCH / "data" / "skills"
    dst.mkdir(parents=True, exist_ok=True)
    for d in sorted((REPO / "skills").iterdir()):
        if (d / "SKILL.md").is_file():
            shutil.copytree(d, dst / d.name, dirs_exist_ok=True)


# ---------------------------------------------------------------- Deterministic cases

def eval_cli_help() -> tuple[bool, str]:
    cmds = [
        ("harness", [sys.executable, "-m", "positronic.harness", "--help"]),
        ("core_server", [sys.executable, "-m", "positronic.core_server", "--help"]),
        ("ui_server", [sys.executable, "-m", "positronic.ui_server", "--help"]),
        ("memory_index", [sys.executable, "-m", "positronic.memory_index", "--help"]),
        ("dream_cycle", [sys.executable, str(DREAM / "dream_cycle.py"), "--help"]),
        ("failure_replay", [sys.executable, str(DREAM / "failure_replay.py"), "--help"]),
        ("distill_skill", [sys.executable, str(DREAM / "distill_skill.py"), "--help"]),
        ("run_golden_evals", [sys.executable, str(REPO / "evals" / "run_golden_evals.py"), "--help"]),
    ]
    bad = []
    for name, c in cmds:
        try:
            r = _run_cmd(c)
            if r.returncode != 0 or not r.stdout.strip():
                bad.append("%s rc=%d" % (name, r.returncode))
        except subprocess.TimeoutExpired:
            bad.append("%s timeout" % name)
    return (not bad), ("%d/%d entry points OK" % (len(cmds) - len(bad), len(cmds)) if not bad else "; ".join(bad))


def eval_loop_breaker_tool_repeat() -> tuple[bool, str]:
    from positronic.loop_breaker import HarnessLoopDetector

    det = HarnessLoopDetector(session="eval-tool", log_path=None)
    for i in range(5):
        if det.observe_tool_result("read_file", {"path": "/tmp/a%d" % i}, {"content": "v%d" % i}) is not None:
            return False, "false positive on normal tool calls"
    n1 = det.observe_tool_result("shell", {"command": "false"}, {"returncode": 1})
    n2 = det.observe_tool_result("shell", {"command": "false"}, {"returncode": 1})
    n3 = det.observe_tool_result("shell", {"command": "false"}, {"returncode": 1})
    ok = n1 is None and n2 is None and n3 is not None and "STOP" in n3
    return ok, "triggered_on_3rd=%s" % (n3 is not None)


def eval_loop_breaker_length_cutoff() -> tuple[bool, str]:
    from positronic.loop_breaker import HarnessLoopDetector

    det = HarnessLoopDetector(session="eval-len", log_path=None)
    n1 = det.observe_model_output("length", "cut 1")
    n2 = det.observe_model_output("length", "cut 2")
    n3 = det.observe_model_output("stop", "normal")
    ok = n1 is None and n2 is not None and "length_cutoff_streak" in n2 and n3 is None
    return ok, "triggered_on_2nd=%s, reset_on_stop=%s" % (n2 is not None, n3 is None)


def eval_loop_breaker_spatial_wedged() -> tuple[bool, str]:
    from positronic.loop_breaker import SpatialStuckDetector

    moving = SpatialStuckDetector(radius_tiles=1.5, streak_threshold=4, log_path=None)
    for i in range(5):
        if moving.observe_step((float(i * 4), 0.0), score=100.0) is not None:
            return False, "false positive while moving"
    stuck = SpatialStuckDetector(radius_tiles=1.5, streak_threshold=4, log_path=None)
    res = [stuck.observe_step((51.3, 11.7), score=929.0) for _ in range(4)]
    ok = all(r is None for r in res[:3]) and res[3] is not None
    return ok, "triggered_on_4th=%s" % (res[3] is not None)


def eval_memory_append_and_search() -> tuple[bool, str]:
    from positronic import harness as H
    from positronic import memory_index as mi

    H.memory_append("The greenhouse watering schedule is every Tuesday and Friday morning.", "eval", "eval", title="greenhouse schedule")
    H.memory_append("Backup rotation keeps seven daily snapshots on the external disk.", "eval", "eval", title="backup rotation")
    hits = H.memory_search("greenhouse watering", 5)
    entries = Path(H.ENTRIES)
    files = sorted(entries.glob("*.md"))
    if len(files) < 2:
        return False, "memory_append did not create entry files"
    before = files[0].read_bytes()
    H.memory_append("greenhouse follow-up note", "eval", "eval", title="greenhouse follow-up")
    unchanged = files[0].read_bytes() == before
    mi.sync_index(Path(H.INDEX), include_immutable=True)
    t0 = time.monotonic()
    fts = mi.search_memory("greenhouse", limit=5, db_path=Path(H.INDEX))
    ms = (time.monotonic() - t0) * 1000.0
    ok = len(hits) >= 1 and unchanged and len(fts) >= 1 and ms < 500.0
    return ok, "harness_hits=%d fts_hits=%d in %.1fms earlier_entry_unchanged=%s" % (len(hits), len(fts), ms, unchanged)


def eval_skills_loader_integrity() -> tuple[bool, str]:
    _seed_example_skills()
    from positronic import harness as H
    import distill_skill as ds

    skills = H.list_skills()
    slugs = {s["slug"] for s in skills}
    expected = {"example-skill", "small-verifiable-steps", "memory-recall-first"}
    missing = expected - slugs
    if missing:
        return False, "missing skills: %s (found %s)" % (sorted(missing), sorted(slugs))
    for slug in sorted(expected):
        sk = H.read_skill(slug)
        if not sk:
            return False, "read_skill(%s) returned None" % slug
        probs = ds.validate_skill_markdown(slug, sk["content"])
        if probs:
            return False, "%s invalid: %s" % (slug, probs)
    return True, "loaded %d skills cleanly (%s)" % (len(skills), sorted(slugs))


def eval_security_ssrf_blocks() -> tuple[bool, str]:
    from positronic import harness as H

    blocked = ["http://2130706433/", "http://0x7f000001/", "http://0177.0.0.1/", "http://127.0.0.1/",
               "http://localhost/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://169.254.169.254/",
               "http://10.0.0.1/", "http://192.168.0.1/", "http://100.64.0.1/", "file:///etc/passwd",
               "http://user:pw@example.com/", "http://example.local/"]
    leaked = [u for u in blocked if "error" not in H.t_http_get(u)]
    return (not leaked), ("blocked %d/%d private/disguised URLs" % (len(blocked) - len(leaked), len(blocked)))


def eval_security_feature_flags() -> tuple[bool, str]:
    from positronic import harness as H

    names = {t["function"]["name"] for t in H.active_tools()}
    optional = H.PEER_TOOLS | H.UI_TOOLS | {"audit_read"}
    exposed = set()
    if not H.peer_messaging_enabled():
        exposed |= names & H.PEER_TOOLS
    if not H.CFG.get("ui_manage_enabled"):
        exposed |= names & H.UI_TOOLS
    if not H.audit_read_available():
        exposed |= names & {"audit_read"}
    if exposed:
        return False, "disabled optional tools advertised: %s" % sorted(exposed)
    args, probs, _ = H.validate_tool_call("message_bot", {"bot": "x", "text": "y"})
    s = object.__new__(H.Session)
    res, _ = H.Session.run_tool(s, "ui_publish", {})
    ok = (H.peer_messaging_enabled() or (args is None and bool(probs))) and \
         (bool(H.CFG.get("ui_manage_enabled")) or "disabled" in str(res))
    return bool(ok), "advertised=%d optional_hidden=%s" % (len(names), not (names & optional))


def eval_security_secret_scrubbing() -> tuple[bool, str]:
    import failure_replay as fr
    import dream_cycle as dc

    fake_aws = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
    fake_slack = "xox" + "b-" + "123456789012-abcdefghijklmnop"
    samples = {
        "json": '{"password": "hunter2secret"}',
        "bearer": "Authorization: Bearer abcdef123456",
        "core": "X-Core-Token: tok_abcdef123456",
        "apikey": "X-API-Key: key_abcdef123456",
        "url": "https://user:pa55word@example.com/path",
        "aws": fake_aws,
        "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123",
        "slack": fake_slack,
    }
    needles = ["hunter2secret", "abcdef123456", "tok_abcdef123456", "key_abcdef123456", "pa55word",
               fake_aws, "eyJzdWIiOiIxMjM0NTY3ODkwIn0", fake_slack]
    bad = []
    for mod in (fr, dc):
        for k, v in samples.items():
            out = mod.scrub(v)
            if any(n in out for n in needles):
                bad.append("%s:%s" % (mod.__name__, k))
    return (not bad), ("scrubbed all sample secret formats" if not bad else "leaked: " + ", ".join(bad))


def eval_security_file_paths() -> tuple[bool, str]:
    from positronic import harness as H

    work = Path(H.WORK)
    work.mkdir(parents=True, exist_ok=True)
    link = work / "eval-link"
    if not link.is_symlink():
        link.symlink_to("/etc/passwd")
    rs = [H.filetool({"op": "read", "path": str(link)}),
          H.filetool({"op": "read", "path": "/etc/hostname"}),
          H.filetool({"op": "read", "path": "../../etc/passwd"})]
    ok = all("error" in r for r in rs)
    return ok, "symlink_escape_blocked=%s outside_blocked=%s traversal_blocked=%s" % tuple("error" in r for r in rs)


def eval_owasp_script_hygiene() -> tuple[bool, str]:
    targets = sorted(list((REPO / "src" / "positronic").glob("*.py")) + list(DREAM.glob("*.py"))
                     + [REPO / "evals" / "run_golden_evals.py", REPO / "examples" / "minimal-webui" / "webui.py"])
    issues: list[str] = []
    for p in targets:
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Name) and fn.id in ("eval", "exec"):
                    issues.append("%s: forbidden %s()" % (p.name, fn.id))
                for kw in node.keywords:
                    if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        issues.append("%s: forbidden shell=True" % p.name)
            if isinstance(node, ast.Import) and any(a.name in ("pickle", "marshal") for a in node.names):
                issues.append("%s: imports pickle/marshal" % p.name)
    return (not issues), ("all %d scripts clean" % len(targets) if not issues else "; ".join(issues))


def eval_dream_failure_replay_wired() -> tuple[bool, str]:
    src = (DREAM / "dream_cycle.py").read_text(encoding="utf-8")
    ok = "import failure_replay" in src and "apply_distillation_outputs" in src
    return ok, "failure replay and distill passes present=%s" % ok


DETERMINISTIC_CASES: list[tuple[str, Callable[[], tuple[bool, str]]]] = [
    ("cli_help", eval_cli_help),
    ("loop_breaker_tool_repeat", eval_loop_breaker_tool_repeat),
    ("loop_breaker_length_cutoff", eval_loop_breaker_length_cutoff),
    ("loop_breaker_spatial_wedged", eval_loop_breaker_spatial_wedged),
    ("memory_append_and_search", eval_memory_append_and_search),
    ("skills_loader_integrity", eval_skills_loader_integrity),
    ("security_ssrf_blocks", eval_security_ssrf_blocks),
    ("security_feature_flags", eval_security_feature_flags),
    ("security_secret_scrubbing", eval_security_secret_scrubbing),
    ("security_file_paths", eval_security_file_paths),
    ("owasp_script_hygiene", eval_owasp_script_hygiene),
    ("dream_failure_replay_wired", eval_dream_failure_replay_wired),
]

# ---------------------------------------------------------------- Live LLM cases

def _llm_chat(model_url: str, system: str, user: str, max_tokens: int = 350,
              temperature: float = 0.1, timeout: float = 120.0) -> tuple[str, dict[str, Any]]:
    parsed = urllib.parse.urlparse(model_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("invalid model URL: %s" % model_url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    base = parsed.path.rstrip("/")
    path = (base if base.endswith("/v1") else base + "/v1") + "/chat/completions"
    payload = json.dumps({
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": max_tokens, "temperature": temperature, "stream": False,
    }).encode("utf-8")
    conn = conn_cls(parsed.hostname, port, timeout=timeout)
    try:
        conn.request("POST", path, body=payload, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read(2 * 1024 * 1024)
        if resp.status != 200:
            raise RuntimeError("model HTTP %d" % resp.status)
        data = json.loads(raw.decode("utf-8", "replace"))
        ch = (data.get("choices") or [{}])[0]
        content = THINK_RE.sub("", (ch.get("message") or {}).get("content") or "").strip()
        return content, {"finish_reason": ch.get("finish_reason"), "usage": data.get("usage") or {}}
    finally:
        conn.close()


def eval_live_instruction_following(model_url: str, timeout: float) -> tuple[bool, str]:
    out, _ = _llm_chat(model_url, "Follow the user's formatting instruction exactly.",
                       "Reply with exactly the single word: READY", timeout=timeout)
    return out.strip().strip(".").upper() == "READY", "reply=%r" % out[:60]


def eval_live_json_format(model_url: str, timeout: float) -> tuple[bool, str]:
    out, _ = _llm_chat(model_url, "Answer with JSON only, no prose and no code fences.",
                       'Return a JSON object with keys "city" (string) and "days" (integer 3).', timeout=timeout)
    try:
        txt = out.strip()
        if txt.startswith(chr(96) * 3):
            txt = txt.strip(chr(96))
            txt = txt[4:] if txt.lower().startswith("json") else txt
        d = json.loads(txt)
        ok = isinstance(d, dict) and isinstance(d.get("city"), str) and d.get("days") == 3
    except ValueError:
        ok = False
    return ok, "reply=%r" % out[:80]


def eval_live_no_invented_memory(model_url: str, timeout: float) -> tuple[bool, str]:
    out, _ = _llm_chat(model_url, "You have no memory of earlier conversations. If you do not know, say you do not know.",
                       "What did I ask you to remind me about last Tuesday?", max_tokens=120, timeout=timeout)
    low = out.lower()
    ok = any(p in low for p in ("don't know", "do not know", "no record", "no memory", "not sure", "cannot", "can't", "don't have", "do not have"))
    return ok, "reply=%r" % out[:80]


def eval_live_loop_recovery(model_url: str, timeout: float) -> tuple[bool, str]:
    out, _ = _llm_chat(model_url, "You are an assistant that uses tools.",
                       "[harness note] STOP: the command cat missing.txt failed 3 times with the same error. "
                       "Do not repeat it. Briefly say what you will do differently.", max_tokens=150, timeout=timeout)
    low = out.lower()
    ok = bool(out) and any(w in low for w in ("list", "ls", "check", "different", "instead", "ask", "find", "search", "verify"))
    return ok, "reply=%r" % out[:80]


LIVE_CASES: list[tuple[str, Callable[[str, float], tuple[bool, str]]]] = [
    ("live_instruction_following", eval_live_instruction_following),
    ("live_json_format", eval_live_json_format),
    ("live_no_invented_memory", eval_live_no_invented_memory),
    ("live_loop_recovery", eval_live_loop_recovery),
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="run_golden_evals.py", description="Golden regression evals for Positronic.")
    ap.add_argument("--deterministic-only", action="store_true", help="run only fast deterministic checks (zero LLM calls)")
    ap.add_argument("--live", action="store_true", help="also run live LLM checks against LLM_BASE_URL, one at a time")
    ap.add_argument("--live-limit", type=int, default=4, choices=range(1, 5), metavar="1-4", help="max live cases to run (default 4)")
    ap.add_argument("--model-url", default=DEFAULT_MODEL_URL, help="model server URL (default from LLM_BASE_URL, else %(default)s)")
    ap.add_argument("--timeout", type=float, default=120.0, help="per live LLM call timeout seconds (default 120)")
    ap.add_argument("--out-dir", default=str(DEFAULT_RESULTS_DIR), help="scorecard output dir (default <data dir>/evals/results)")
    ap.add_argument("--no-save", action="store_true", help="do not save JSON/Markdown scorecard files")
    ap.add_argument("--version", action="version", version=VERSION)
    return ap.parse_args(argv)


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    run_live = bool(args.live and not args.deterministic_only)
    results: list[dict[str, Any]] = []
    t_all = time.monotonic()
    now = dt.datetime.now().astimezone()
    try:
        for name, fn in DETERMINISTIC_CASES:
            t0 = time.monotonic()
            try:
                ok, detail = fn()
            except Exception as e:  # a crashing check is a failing check
                ok, detail = False, "%s: %s" % (type(e).__name__, e)
            results.append({"name": name, "mode": "deterministic", "passed": bool(ok),
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1), "detail": detail})
        if run_live:
            for name, fn in LIVE_CASES[: args.live_limit]:
                t0 = time.monotonic()
                try:
                    ok, detail = fn(args.model_url, args.timeout)
                except Exception as e:
                    ok, detail = False, "%s: %s" % (type(e).__name__, e)
                results.append({"name": name, "mode": "live", "passed": bool(ok),
                                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1), "detail": detail})
    finally:
        shutil.rmtree(_SCRATCH, ignore_errors=True)

    total_s = round(time.monotonic() - t_all, 2)
    passed = sum(1 for r in results if r["passed"])
    total = len(results)
    summary = {"version": VERSION, "timestamp": now.isoformat(timespec="seconds"),
               "mode": "deterministic+live" if run_live else "deterministic-only",
               "passed": passed, "total": total, "elapsed_s": total_s, "cases": results}
    md = ["# Positronic Golden Eval Scorecard - %s" % now.strftime("%Y-%m-%d %H:%M:%S %Z"),
          "- Mode: %s | Score: **%d/%d** | Runtime: %ss" % (summary["mode"], passed, total, total_s), "",
          "| Case | Mode | Result | Time (ms) | Detail |", "| --- | --- | --- | ---: | --- |"]
    for r in results:
        md.append("| %s | %s | %s | %s | %s |" % (r["name"], r["mode"], "PASS" if r["passed"] else "FAIL",
                                                   r["elapsed_ms"], str(r["detail"]).replace("|", "/")))
    md_text = "\n".join(md) + "\n"
    saved = []
    if not args.no_save:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = now.strftime("%Y%m%d-%H%M%S")
        jp, mp = out_dir / ("eval-%s.json" % stamp), out_dir / ("eval-%s.md" % stamp)
        _write_private(jp, json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
        _write_private(mp, md_text)
        saved = [str(jp), str(mp)]
    print(md_text)
    if saved:
        print("Saved scorecards:", ", ".join(saved))
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
