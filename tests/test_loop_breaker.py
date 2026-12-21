# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Unit tests for positronic.loop_breaker (HarnessLoopDetector & SpatialStuckDetector)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from positronic.loop_breaker import (
    HarnessLoopDetector,
    SpatialStuckDetector,
    detect_repeated_paragraphs,
)


class TestLoopBreaker(unittest.TestCase):
    def test_repeated_failing_tool_triggers_at_3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logp = Path(td) / "lb.jsonl"
            det = HarnessLoopDetector(session="test-1", log_path=logp)
            self.assertIsNone(det.observe_tool_result("shell", {"command": "false"}, {"returncode": 1}))
            self.assertIsNone(det.observe_tool_result("shell", {"command": "false"}, {"returncode": 1}))
            nudge = det.observe_tool_result("shell", {"command": "false"}, {"returncode": 1})
            self.assertIsNotNone(nudge)
            self.assertIn("STOP", nudge)
            self.assertIn("2 genuinely different", nudge)
            self.assertTrue(logp.is_file())

    def test_normal_distinct_tool_calls_no_false_positive(self) -> None:
        det = HarnessLoopDetector(session="test-2", log_path=None)
        for i in range(10):
            nudge = det.observe_tool_result("read_file", {"path": f"/tmp/f{i}.txt"}, {"content": f"line {i}"})
            self.assertIsNone(nudge)

    def test_identical_output_repeat_triggers(self) -> None:
        det = HarnessLoopDetector(session="test-3", log_path=None)
        self.assertIsNone(det.observe_tool_result("shell", {"command": "ls a"}, {"stdout": "same"}))
        self.assertIsNone(det.observe_tool_result("shell", {"command": "ls b"}, {"stdout": "same"}))
        nudge = det.observe_tool_result("shell", {"command": "ls c"}, {"stdout": "same"})
        self.assertIsNotNone(nudge)
        self.assertIn("repeated_identical_tool_output", nudge)

    def test_length_cutoff_streak_triggers_at_2(self) -> None:
        det = HarnessLoopDetector(session="test-4", log_path=None)
        self.assertIsNone(det.observe_model_output("length", "partial 1"))
        nudge = det.observe_model_output("length", "partial 2")
        self.assertIsNotNone(nudge)
        self.assertIn("length_cutoff_streak", nudge)
        self.assertIsNone(det.observe_model_output("stop", "clean finish"))
        self.assertIsNone(det.observe_model_output("length", "partial 3"))

    def test_duplicate_paragraph_detection(self) -> None:
        para = "System health check complete: all local services are nominal and backups verified cleanly."
        bad = f"{para}\n\n{para}\n\n{para}"
        dup, count, _ = detect_repeated_paragraphs(bad)
        self.assertTrue(dup)
        self.assertEqual(count, 3)

        good = (
            "Section 1: Backups completed on schedule with zero errors across all targets.\n\n"
            "Section 2: Network telemetry remained nominal with average latency under 35 milliseconds.\n\n"
            "Section 3: No unauthorized SSH logins or firewall anomalies were detected overnight."
        )
        dup2, _, _ = detect_repeated_paragraphs(good)
        self.assertFalse(dup2)

    def test_spatial_wedged_triggers_and_moving_does_not(self) -> None:
        det = SpatialStuckDetector(radius_tiles=1.5, streak_threshold=4, log_path=None)
        self.assertIsNone(det.observe_step((51.3, 11.7), score=929))
        self.assertIsNone(det.observe_step((51.4, 11.6), score=929))
        self.assertIsNone(det.observe_step((51.2, 11.8), score=929))
        nudge = det.observe_step((51.3, 11.7), score=929)
        self.assertIsNotNone(nudge)
        self.assertIn("wedged", nudge)

        det2 = SpatialStuckDetector(radius_tiles=1.5, streak_threshold=4, log_path=None)
        for i in range(10):
            self.assertIsNone(det2.observe_step((float(i * 3), 0.0), score=929))

        det3 = SpatialStuckDetector(radius_tiles=1.5, streak_threshold=4, log_path=None)
        for i in range(6):
            self.assertIsNone(det3.observe_step((10.0, 10.0), score=100.0 + i * 10.0))


if __name__ == "__main__":
    unittest.main()
