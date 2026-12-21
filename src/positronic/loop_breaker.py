#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Deterministic stuck & loop self-interruption detectors for local-LLM agents.

Why this exists:
    Small and medium local models occasionally fall into repetition loops—calling
    the exact same failing tool with identical arguments, emitting duplicated
    paragraphs until hitting max_tokens, or getting physically wedged in a
    spatial/game environment. Rather than burning context and GPU/CPU time on
    a doomed sprint, these lightweight, zero-dependency detectors inspect each
    step and inject a concise, structured recovery nudge ("stop, name 2
    alternatives, try a different approach").

Provides:
    1. HarnessLoopDetector — tracks tool-call signatures, consecutive errors,
       and repeated output blocks across a single agent turn.
    2. SpatialStuckDetector — tracks (x, y) movement and repeated action
       failures for spatial/game/robotics agent loops.
    3. log_loop_event — best-effort JSONL event logger for nightly failure
       replay and observability.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

VERSION = "1.0.0"
DEFAULT_LOG_PATH = Path(os.environ.get("AGENT_LOOP_LOG") or (Path(os.environ.get("POSITRONIC_DATA_DIR") or os.environ.get("AGENT_DATA_DIR") or "./data") / "dream" / "loop-breaker.jsonl"))
def _local_tz():
    """Configured timezone: AGENT_TIMEZONE, else the system local zone."""
    name = os.environ.get("AGENT_TIMEZONE", "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            return dt.timezone.utc
    return None  # system local time


LOCAL_TZ = _local_tz()


def _sha12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _normalize_args(args: Any) -> str:
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False)
    except Exception:
        return str(args)


def log_loop_event(
    source: str,
    kind: str,
    count: int,
    detail: str,
    session: str = "",
    log_path: Path | None = DEFAULT_LOG_PATH,
) -> None:
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        now = dt.datetime.now(dt.timezone.utc)
        rec = {
            "ts": round(now.timestamp(), 3),
            "ts_local": now.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S %Z"),
            "source": source,
            "kind": kind,
            "count": count,
            "session": session,
            "detail": detail[:300],
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def detect_repeated_paragraphs(text: str, min_chars: int = 80, min_repeats: int = 3) -> tuple[bool, int, str]:
    """Detect duplicate paragraph/block repetition inside an assistant reply."""
    if not text or len(text) < min_chars * min_repeats:
        return False, 0, ""
    blocks = [b.strip() for b in re.split(r"\n\s*\n+", text) if len(b.strip()) >= min_chars]
    if len(blocks) >= min_repeats:
        counts = Counter(_norm_ws(b) for b in blocks)
        top_norm, top_n = counts.most_common(1)[0]
        if top_n >= min_repeats:
            return True, top_n, top_norm[:120]
    # Also check repeated non-empty lines >= min_chars
    lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) >= min_chars]
    if len(lines) >= min_repeats:
        counts = Counter(_norm_ws(ln) for ln in lines)
        top_norm, top_n = counts.most_common(1)[0]
        if top_n >= min_repeats:
            return True, top_n, top_norm[:120]
    return False, 0, ""


class HarnessLoopDetector:
    """Tracks per-turn tool failures, identical tool outputs, length cutoffs, and duplicate text."""

    def __init__(
        self,
        session: str = "",
        fail_repeat_threshold: int = 3,
        output_repeat_threshold: int = 3,
        length_cutoff_threshold: int = 2,
        log_path: Path | None = DEFAULT_LOG_PATH,
    ) -> None:
        self.session = session
        self.fail_repeat_threshold = max(2, fail_repeat_threshold)
        self.output_repeat_threshold = max(2, output_repeat_threshold)
        self.length_cutoff_threshold = max(2, length_cutoff_threshold)
        self.log_path = log_path

        self._last_fail_sig: str | None = None
        self._fail_streak: int = 0
        self._last_out_sig: str | None = None
        self._out_streak: int = 0
        self._length_streak: int = 0
        self.triggers: list[dict[str, Any]] = []

    def _make_nudge(self, kind: str, count: int, detail: str) -> str:
        ev = {"kind": kind, "count": count, "detail": detail}
        self.triggers.append(ev)
        log_loop_event("harness", kind, count, detail, session=self.session, log_path=self.log_path)
        return (
            f"[harness note] STOP — you have repeated the same failing/stalled pattern "
            f"({kind}, {count} times: {detail}). Do not retry the same step. "
            f"Briefly state 2 genuinely different hypotheses or approaches, pick a different one, "
            f"and take a smaller verifiable step."
        )

    def observe_model_output(self, finish_reason: str | None, answer: str | None) -> str | None:
        """Check consecutive finish_reason=='length' cutoffs and duplicate paragraph blocks."""
        if (finish_reason or "").lower() == "length":
            self._length_streak += 1
            if self._length_streak >= self.length_cutoff_threshold:
                n = self._length_streak
                self._length_streak = 0
                return self._make_nudge(
                    "length_cutoff_streak",
                    n,
                    "consecutive output-limit cutoffs (finish_reason=length)",
                )
        else:
            self._length_streak = 0

        dup, count, sample = detect_repeated_paragraphs(answer or "")
        if dup:
            return self._make_nudge(
                "duplicate_output_block",
                count,
                f"repeated block: {sample[:80]}",
            )
        return None

    def observe_tool_result(self, tool_name: str, args: Any, result: dict[str, Any]) -> str | None:
        """Check repeated identical failing tool calls or repeated identical tool outputs."""
        norm_args = _normalize_args(args)
        is_error = bool(
            isinstance(result, dict)
            and (
                result.get("error")
                or (isinstance(result.get("returncode"), int) and result.get("returncode") != 0)
                or (isinstance(result.get("exit_code"), int) and result.get("exit_code") != 0)
            )
        )
        out_str = _normalize_args(result)
        out_sig = f"{tool_name}:{_sha12(out_str)}"

        if is_error:
            fail_sig = f"{tool_name}:{_sha12(norm_args)}"
            if fail_sig == self._last_fail_sig:
                self._fail_streak += 1
            else:
                self._last_fail_sig = fail_sig
                self._fail_streak = 1
            if self._fail_streak >= self.fail_repeat_threshold:
                n = self._fail_streak
                self._fail_streak = 0
                self._last_fail_sig = None
                return self._make_nudge(
                    "repeated_failing_tool",
                    n,
                    f"{tool_name} failed repeatedly with identical args",
                )
        else:
            self._last_fail_sig = None
            self._fail_streak = 0

        if out_sig == self._last_out_sig:
            self._out_streak += 1
        else:
            self._last_out_sig = out_sig
            self._out_streak = 1
        if self._out_streak >= self.output_repeat_threshold:
            n = self._out_streak
            self._out_streak = 0
            self._last_out_sig = None
            return self._make_nudge(
                "repeated_identical_tool_output",
                n,
                f"{tool_name} returned identical output {n} times in a row",
            )
        return None


class SpatialStuckDetector:
    """Detects zero-movement / wedged-coordinate streaks in Spatial sessions."""

    def __init__(
        self,
        radius_tiles: float = 1.5,
        streak_threshold: int = 4,
        session: str = "spatial",
        log_path: Path | None = DEFAULT_LOG_PATH,
    ) -> None:
        self.radius_tiles = max(0.25, float(radius_tiles))
        self.streak_threshold = max(2, int(streak_threshold))
        self.session = session
        self.log_path = log_path

        self._anchor: tuple[float, float] | None = None
        self._streak: int = 0
        self._last_score: float | None = None
        self.triggers: list[dict[str, Any]] = []

    def observe_step(
        self,
        pos: tuple[float, float] | None,
        score: float | None = None,
        attempted_action: bool = True,
    ) -> str | None:
        if pos is None or not attempted_action:
            return None
        x, y = float(pos[0]), float(pos[1])

        # Score advancement resets wedged streak (e.g., crafting/smelting productively in place)
        if score is not None and self._last_score is not None and score > self._last_score + 0.5:
            self._last_score = score
            self._anchor = (x, y)
            self._streak = 1
            return None
        if score is not None:
            self._last_score = score

        if self._anchor is None:
            self._anchor = (x, y)
            self._streak = 1
            return None

        dist = math.hypot(x - self._anchor[0], y - self._anchor[1])
        if dist <= self.radius_tiles:
            self._streak += 1
        else:
            self._anchor = (x, y)
            self._streak = 1
            return None

        if self._streak >= self.streak_threshold:
            n = self._streak
            ax, ay = self._anchor
            self._streak = 0
            self._anchor = (x, y)
            detail = f"wedged within {self.radius_tiles:.1f} tiles of ({ax:.1f}, {ay:.1f}) for {n} steps"
            self.triggers.append({"kind": "spatial_wedged", "count": n, "detail": detail})
            log_loop_event("spatial", "spatial_wedged", n, detail, session=self.session, log_path=self.log_path)
            return (
                f"STOP — you have been wedged within {self.radius_tiles:.1f} tiles of "
                f"({ax:.1f}, {ay:.1f}) for {n} consecutive steps without score progress. "
                f"Do NOT retry the same move_to or placement. "
                f"State 2 genuinely different unstuck approaches (e.g., inspect get_entities(radius=8) "
                f"and move or clear whatever is blocking the path, step sideways, or approach from another direction), "
                f"pick a different one, and take one small verifiable step."
            )
        return None
