# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Unit tests for dream/failure_replay.py."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import datetime as dt
import time
import unittest
from pathlib import Path

_REPLAY_PATH = Path(__file__).resolve().parent.parent / "dream" / "failure_replay.py"
_SPEC = importlib.util.spec_from_file_location("failure_replay", _REPLAY_PATH)
failure_replay = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(failure_replay)


class TestFailureReplay(unittest.TestCase):
    def test_scrub_redacts_secrets_and_api_keys(self) -> None:
        fake_sk = "sk" + "-" + "abcdef123456789012345678"
        raw = "api_key=super_secret_token_1234567890 and " + fake_sk
        cleaned = failure_replay.scrub(raw)
        self.assertNotIn("super_secret_token_1234567890", cleaned)
        self.assertNotIn(fake_sk, cleaned)
        self.assertIn("redacted", cleaned.lower())

    def test_score_request_failure_flags_errors_and_truncation(self) -> None:
        bad = {
            "status": 500,
            "finish_reason": "length",
            "duration_ms": 150000,
            "completion_tokens": 0,
            "error": "upstream timeout",
        }
        score, reasons = failure_replay.score_request_failure(bad)
        self.assertGreater(score, 0)
        self.assertGreaterEqual(len(reasons), 2)

    def test_score_request_failure_clean_turn_is_zero(self) -> None:
        good = {
            "status": 200,
            "finish_reason": "stop",
            "duration_ms": 1200,
            "completion_tokens": 120,
            "error": "",
        }
        score, reasons = failure_replay.score_request_failure(good)
        self.assertEqual(score, 0)
        self.assertEqual(reasons, [])

    def test_load_loop_breaker_events_filters_by_window(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "loop-breaker.jsonl"
            rec = {
                "ts": now,
                "source": "harness",
                "session": "s-1",
                "kind": "consecutive_tool_errors",
                "detail": "3 errors",
            }
            log_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            events = failure_replay.load_loop_breaker_events(now - 60, now + 60, log_path=log_path)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["kind"], "consecutive_tool_errors")


if __name__ == "__main__":
    unittest.main()
