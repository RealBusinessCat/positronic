#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Read-only failure replay extractor for the nightly dream cycle.

Why this exists:
    Raw request logs grow fast and are mostly routine successes. Feeding a full
    day of logs into a nightly reflection pass wastes context. Instead, this
    module scores recent turns for concrete failure signals (HTTP errors,
    output-limit truncation, empty replies, slow/stalled generations, and
    loop-breaker triggers) and extracts a compact digest of only the worst
    3-5 turns so the dream cycle can distill one concrete preventive rule per
    failure.

Environment variables:
    ACTIVITY_FEED_URL  Optional read-only JSON activity feed base URL
                       (default: http://127.0.0.1:8090)
    AGENT_DATA_DIR     Base data directory (default: ./data)
    POSITRONIC_DATA_DIR  Alias for AGENT_DATA_DIR
    AGENT_LOOP_LOG     Loop-breaker JSONL log (default: <data dir>/dream/loop-breaker.jsonl)
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

VERSION = "1.0.0"

DEFAULT_FEED_URL = os.environ.get("ACTIVITY_FEED_URL", "http://127.0.0.1:8090")
def _data_dir() -> Path:
    """Data directory: POSITRONIC_DATA_DIR, then AGENT_DATA_DIR, then ./data."""
    return Path(os.environ.get("POSITRONIC_DATA_DIR") or os.environ.get("AGENT_DATA_DIR") or "./data").resolve()


DEFAULT_LOOP_LOG = Path(os.environ.get("AGENT_LOOP_LOG") or (_data_dir() / "dream" / "loop-breaker.jsonl"))
MAX_PAGES = 12
PAGE_LIMIT = 500
MAX_DIGEST_CHARS = 4500

SECRET_PATTERNS = [
    # key: value and JSON "key": "value" forms (optional quotes around key and value)
    re.compile(r"""(?i)(["\']?\b(?:password|passwd|pass|token|secret|api[_-]?key|rcon[_-]?password|x-core-token|x-api-key)\b["\']?\s*[:=]\s*["\']?)[^\s"',;}{]+"""),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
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
    """Best-effort redaction of secrets. Keeps the key name so the text stays readable."""
    if not text:
        return ""
    for i, pat in enumerate(SECRET_PATTERNS):
        if i == 0:
            text = pat.sub(lambda m: m.group(1) + "[redacted]", text)
            continue
        text = pat.sub("[redacted]", text)
    return text


def scrub_obj(obj: Any) -> Any:
    """Recursively scrub every string inside dicts/lists (used for --json output)."""
    if isinstance(obj, str):
        return scrub(obj)
    if isinstance(obj, dict):
        return {k: scrub_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub_obj(v) for v in obj]
    return obj


def clip(text: str, n: int) -> str:
    s = (text or "").strip()
    if len(s) <= n:
        return s
    return s[: max(0, n - 18)].rstrip() + " [...truncated...]"


def _http_get_json(base_url: str, path: str, timeout: float = 15.0) -> Any:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"invalid feed URL: {base_url}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parsed.hostname, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "User-Agent": f"agent-failure-replay/{VERSION}"})
        resp = conn.getresponse()
        raw = resp.read(8 * 1024 * 1024)
        if resp.status != 200:
            raise RuntimeError(f"feed HTTP {resp.status}: {raw[:200].decode('utf-8', 'replace')}")
        return json.loads(raw.decode("utf-8", "replace"))
    finally:
        try:
            conn.close()
        except Exception:
            pass


def fetch_window_requests(
    start_ts: float,
    end_ts: float,
    feed_url: str = DEFAULT_FEED_URL,
    timeout: float = 15.0,
    max_pages: int = MAX_PAGES,
) -> list[dict[str, Any]]:
    """Paginate /api/requests backwards until ts < start_ts or max_pages reached."""
    rows: list[dict[str, Any]] = []
    before_id: int | None = None
    for _ in range(max_pages):
        q = f"/api/requests?limit={PAGE_LIMIT}"
        if before_id is not None:
            q += f"&before={before_id}"
        batch = _http_get_json(feed_url, q, timeout=timeout)
        if not isinstance(batch, list) or not batch:
            break
        reached_older = False
        min_id: int | None = None
        for r in batch:
            if not isinstance(r, dict):
                continue
            rid = r.get("id")
            if isinstance(rid, int):
                min_id = rid if min_id is None else min(min_id, rid)
            ts = r.get("ts")
            if not isinstance(ts, (int, float)):
                continue
            if ts > end_ts:
                continue
            if ts < start_ts:
                reached_older = True
                continue
            rows.append(r)
        if reached_older or min_id is None or len(batch) < PAGE_LIMIT:
            break
        before_id = min_id
    return rows


def load_loop_breaker_events(
    start_ts: float,
    end_ts: float,
    log_path: Path = DEFAULT_LOOP_LOG,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        if not log_path.is_file():
            return []
        with log_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                ts = ev.get("ts")
                if isinstance(ts, (int, float)) and start_ts <= ts <= end_ts:
                    out.append(ev)
    except OSError:
        return []
    return out


def score_request_failure(r: dict[str, Any]) -> tuple[int, list[str]]:
    """Return (severity_score, reasons). Score == 0 means normal/healthy turn."""
    kind = str(r.get("kind") or "")
    if kind in ("ui-asset", "health", "models", "metrics", "props", "slots"):
        return 0, []
    path = str(r.get("path") or "")
    if path in ("/health", "/v1/models", "/slots", "/props", "/metrics"):
        return 0, []

    score = 0
    reasons: list[str] = []
    status = r.get("status")
    err = str(r.get("error") or "").strip()
    fr = str(r.get("finish_reason") or "").strip().lower()
    truncated = bool(r.get("truncated"))
    dur_ms = float(r.get("duration_ms") or 0.0)
    ans = str(r.get("preview_answer") or "")
    prompt = str(r.get("preview_prompt") or "")

    if isinstance(status, int) and status >= 400:
        score += 100
        reasons.append(f"HTTP {status}")
    if err:
        score += 95
        reasons.append(f"error: {clip(scrub(err), 100)}")
    if fr == "length":
        score += 75
        reasons.append("finish_reason=length (output-limit cutoff)")
    if truncated:
        score += 45
        reasons.append("truncated=1")
    if dur_ms >= 180_000:
        score += 35
        reasons.append(f"slow ({dur_ms / 1000.0:.1f}s)")
    if "[harness note]" in prompt and ("STOP" in prompt or "cut off" in prompt.lower() or "invalid" in prompt.lower()):
        score += 65
        reasons.append("harness-correction/loop-nudge")
    if re.search(r"\b(Traceback|SyntaxError|AttributeError|TypeError|Could not get path)\b", prompt):
        score += 30
        reasons.append("runtime-error-in-context")
    if score > 0 and not ans.strip():
        score += 15
        reasons.append("empty-answer")

    return score, reasons


def extract_failure_digest(
    start_ts: float,
    end_ts: float,
    max_items: int = 5,
    feed_url: str = DEFAULT_FEED_URL,
    timeout: float = 15.0,
    loop_log: Path = DEFAULT_LOOP_LOG,
) -> dict[str, Any]:
    """Fetch and rank worst turns + loop-breaker events in [start_ts, end_ts]."""
    warnings: list[str] = []
    requests: list[dict[str, Any]] = []
    try:
        requests = fetch_window_requests(start_ts, end_ts, feed_url=feed_url, timeout=timeout)
    except Exception as e:
        warnings.append(f"Activity feed unavailable: {type(e).__name__}: {e}")

    scored: list[tuple[int, dict[str, Any], list[str]]] = []
    stats = {
        "total_requests": len(requests),
        "http_errors": 0,
        "length_cutoffs": 0,
        "truncated": 0,
        "error_field": 0,
    }
    for r in requests:
        st = r.get("status")
        if isinstance(st, int) and st >= 400:
            stats["http_errors"] += 1
        if str(r.get("finish_reason") or "").lower() == "length":
            stats["length_cutoffs"] += 1
        if r.get("truncated"):
            stats["truncated"] += 1
        if str(r.get("error") or "").strip():
            stats["error_field"] += 1
        sc, reasons = score_request_failure(r)
        if sc > 0:
            scored.append((sc, r, reasons))

    scored.sort(key=lambda x: (x[0], float(x[1].get("ts") or 0.0)), reverse=True)

    # Deduplicate by (reason_signature, prompt_prefix) so one repeated error doesn't crowd out all others.
    picked: list[dict[str, Any]] = []
    seen_sigs: set[tuple[str, str]] = set()
    for sc, r, reasons in scored:
        sig = ("|".join(reasons[:2]), clip(scrub(str(r.get("preview_prompt") or "")), 80))
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        picked.append({
            "id": r.get("id"),
            "ts_et": r.get("ts_local") or r.get("ts_et") or "",
            "score": sc,
            "reasons": reasons,
            "status": r.get("status"),
            "finish_reason": r.get("finish_reason"),
            "duration_s": round(float(r.get("duration_ms") or 0.0) / 1000.0, 1),
            "completion_tokens": r.get("completion_tokens"),
            "prompt_excerpt": clip(scrub(str(r.get("preview_prompt") or "")), 260),
            "answer_excerpt": clip(scrub(str(r.get("preview_answer") or "")), 260),
            "error": clip(scrub(str(r.get("error") or "")), 160),
        })
        if len(picked) >= max_items:
            break

    loop_events = load_loop_breaker_events(start_ts, end_ts, log_path=loop_log)
    stats["loop_breaker_triggers"] = len(loop_events)

    md_lines = [
        "## Failure Replay Digest (Read-Only Activity Log + Loop Breaker)",
        (
            f"- Window stats: {stats['total_requests']} requests | "
            f"HTTP>=400: {stats['http_errors']} | finish_reason=length: {stats['length_cutoffs']} | "
            f"truncated: {stats['truncated']} | error_field: {stats['error_field']} | "
            f"loop-breaker triggers: {stats['loop_breaker_triggers']}"
        ),
    ]
    if warnings:
        for w in warnings:
            md_lines.append(f"- Warning: {w}")

    if not picked and not loop_events:
        md_lines.append("- No failure, cutoff, or loop-breaker turns detected in this window.")
    else:
        for idx, item in enumerate(picked, 1):
            md_lines.append(
                f"\n### Failure {idx} (req #{item['id']} at {item['ts_et']}, severity={item['score']})"
            )
            md_lines.append(
                f"- Signals: {', '.join(item['reasons'])} | status={item['status']} | "
                f"finish={item['finish_reason']} | {item['duration_s']}s | out_tok={item['completion_tokens']}"
            )
            if item["error"]:
                md_lines.append(f"- Error: {item['error']}")
            if item["prompt_excerpt"]:
                md_lines.append(f"- Prompt excerpt: {item['prompt_excerpt']}")
            if item["answer_excerpt"]:
                md_lines.append(f"- Answer excerpt: {item['answer_excerpt']}")

        if loop_events:
            md_lines.append("\n### Loop-Breaker Triggers in Window")
            for ev in loop_events[-5:]:
                md_lines.append(
                    f"- [{ev.get('ts_local') or ev.get('ts_et', '?')}] source={ev.get('source', '?')} "
                    f"kind={ev.get('kind', '?')} count={ev.get('count', '?')}: "
                    f"{clip(scrub(str(ev.get('detail', ''))), 180)}"
                )

    markdown = clip("\n".join(md_lines), MAX_DIGEST_CHARS)
    return {
        "version": VERSION,
        "stats": stats,
        "warnings": warnings,
        "failures": picked,
        "loop_events": scrub_obj(loop_events[-10:]),
        "markdown": markdown,
    }


def _bounded_int(lo: int, hi: int):
    def _parse(val: str) -> int:
        if not re.match(r"^\d{1,5}$", val):
            raise argparse.ArgumentTypeError("must be a positive integer")
        n = int(val)
        if not (lo <= n <= hi):
            raise argparse.ArgumentTypeError(f"must be between {lo} and {hi}")
        return n
    return _parse


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="failure_replay.py",
        description="Read-only failure replay extractor for Assistant's nightly dream cycle.",
    )
    ap.add_argument("--hours", type=_bounded_int(1, 168), default=24, help="lookback hours (1-168, default 24)")
    ap.add_argument("--limit", type=_bounded_int(1, 15), default=5, help="max failure turns to include (1-15, default 5)")
    ap.add_argument("--feed-url", default=DEFAULT_FEED_URL, help=f"Activity feed URL (default {DEFAULT_FEED_URL})")
    ap.add_argument("--timeout", type=_bounded_int(2, 60), default=15, help="HTTP timeout seconds (2-60, default 15)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of Markdown")
    ap.add_argument("--out", default=None, help="optional output file path")
    ap.add_argument("--version", action="version", version=VERSION)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
    start_ts = now_ts - args.hours * 3600
    digest = extract_failure_digest(
        start_ts=start_ts,
        end_ts=now_ts,
        max_items=args.limit,
        feed_url=args.feed_url,
        timeout=float(args.timeout),
    )
    out_text = json.dumps(digest, indent=2, ensure_ascii=False) if args.json else digest["markdown"]
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(out_text + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, out_path)
    else:
        print(out_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
