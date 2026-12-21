# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Safety & core logic unit tests for positronic.harness."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

# Point harness at an isolated temporary directory before importing
import atexit
import shutil

_TMP = tempfile.mkdtemp(prefix="positronic-safety-")
atexit.register(shutil.rmtree, _TMP, True)
os.environ["AGENT_DATA_DIR"] = str(Path(_TMP) / "data")
os.environ["AGENT_WORK_DIR"] = str(Path(_TMP) / "work")
os.environ["AGENT_CONFIG"] = str(Path(_TMP) / "nonexistent-config.json")
os.environ["AGENT_TIMEZONE"] = "UTC"

from positronic import harness as H  # noqa: E402


class TestHarnessSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        for d in (H.DATA, H.WORK, H.MEM, H.SEED, H.ENTRIES, H.LOGDIR, H.SKILLS):
            Path(d).mkdir(parents=True, exist_ok=True)

    def test_defaults_are_localhost_and_opt_in(self) -> None:
        self.assertEqual(H.CFG["api_base"], "http://127.0.0.1:8080/v1")
        self.assertEqual(H.CFG["web_bind"], "127.0.0.1")
        self.assertFalse(H.CFG["audit_read_enabled"])
        self.assertFalse(H.CFG["bot_messaging_enabled"])
        self.assertFalse(H.CFG["ui_manage_enabled"])

    def test_skill_slug_rejects_path_traversal(self) -> None:
        for bad in ("../etc/passwd", "bad/slug", "UPPERCASE", ""):
            with self.assertRaises(ValueError):
                H._resolve_skill_path(bad)

    def test_http_get_blocks_loopback_and_private_hosts(self) -> None:
        for bad_url in (
            "http://127.0.0.1:8080/v1/models",
            "http://localhost:8098/core/health",
            "http://10.0.0.1/secret",
            "http://192.168.1.1/admin",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
        ):
            res = H.t_http_get(bad_url)
            self.assertIsInstance(res, dict, f"Expected dict error for {bad_url}")
            self.assertIn("error", res, f"Expected SSRF error for {bad_url}")

    def test_validate_tool_call_rejects_unknown_and_missing_required(self) -> None:
        args, probs, _ = H.validate_tool_call("nonexistent_tool", "{}")
        self.assertIsNone(args)
        self.assertTrue(probs)

        args2, probs2, _ = H.validate_tool_call("read_file", "{}")
        self.assertTrue(probs2)

        args3, probs3, _ = H.validate_tool_call("read_file", '{"path": "notes.txt"}')
        self.assertEqual(probs3, [])
        self.assertEqual(args3["path"], "notes.txt")

    def test_append_only_memory_and_fts5_search(self) -> None:
        entry_name = H.memory_append(
            "Positronic uses SQLite FTS5 for fast keyword recall without external vector databases.",
            session="test-sess-1",
            author="unit-test",
            kind="note",
            title="FTS5 memory verification",
        )
        self.assertTrue(entry_name.endswith(".md"))
        hits = H.memory_search("SQLite FTS5")
        self.assertGreaterEqual(len(hits), 1)
        self.assertTrue(any("FTS5" in str(hit) for hit in hits))



def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
