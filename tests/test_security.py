# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Security regression tests for Positronic (OWASP review follow-up).

Covers SSRF blocking, feature flags, the loop-breaker import, tool subprocess
limits, safe file paths, web UI headers/CSRF/body limits, secret scrubbing and
lazy Core token loading. Every test uses a temporary data directory.
"""
from __future__ import annotations

import http.client
import importlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "dream"))

_TMP = tempfile.mkdtemp(prefix="positronic-sec-")
os.environ["AGENT_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["POSITRONIC_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["AGENT_WORK_DIR"] = os.path.join(_TMP, "work")

from positronic import harness as H  # noqa: E402


class TestSSRF(unittest.TestCase):
    BLOCKED = [
        "http://2130706433/", "http://0x7f000001/", "http://0177.0.0.1/", "http://127.1/",
        "http://127.0.0.1:8080/", "http://localhost/", "http://LOCALHOST./", "http://[::1]/",
        "http://[::ffff:127.0.0.1]/", "http://169.254.169.254/latest/meta-data/",
        "http://10.1.2.3/", "http://172.16.0.1/", "http://192.168.1.1/", "http://100.64.0.1/",
        "http://0.0.0.0/", "file:///etc/passwd", "ftp://example.com/", "http://user:pw@example.com/",
        "http://printer.local/", "http://db.internal/",
    ]

    def test_blocks_private_and_disguised_hosts(self):
        for url in self.BLOCKED:
            with self.subTest(url=url):
                r = H.t_http_get(url)
                self.assertIn("error", r, url)

    def test_every_resolved_address_must_be_public(self):
        fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 80)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 80))]
        with mock.patch.object(H.socket, "getaddrinfo", return_value=fake):
            with self.assertRaises(H.SSRFBlocked):
                H.resolve_public_host("mixed.example", 80)

    def test_dns_name_resolving_to_loopback_is_blocked(self):
        fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        with mock.patch.object(H.socket, "getaddrinfo", return_value=fake):
            r = H.t_http_get("http://rebind.example/")
        self.assertIn("error", r)

    def test_public_ip_classification(self):
        for ip in ("8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"):
            self.assertTrue(H._ip_is_public(ip), ip)
        for ip in ("127.0.0.1", "10.0.0.1", "100.64.0.1", "169.254.1.1", "192.168.0.1", "::1",
                   "::ffff:127.0.0.1", "fe80::1", "fc00::1", "224.0.0.1", "0.0.0.0", "240.0.0.1"):
            self.assertFalse(H._ip_is_public(ip), ip)

    def test_redirects_are_not_followed(self):
        hits = []

        class Redir(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:%d/secret" % self.server.server_port)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"SECRET")

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Redir)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_port
            u = H.urllib.parse.urlsplit("http://public.example:%d/start" % port)
            status, headers, body = H._pinned_get(u, "127.0.0.1", port, 5, 1000)
            self.assertEqual(status, 302)
            self.assertEqual(hits, ["/start"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_redirect_reported_not_followed_by_tool(self):
        fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 80))]
        hdrs = http.client.HTTPMessage()
        hdrs["Location"] = "http://127.0.0.1/admin"
        with mock.patch.object(H.socket, "getaddrinfo", return_value=fake), \
                mock.patch.object(H, "_pinned_get", return_value=(302, hdrs, b"")):
            r = H.t_http_get("http://public.example/start")
        self.assertEqual(r.get("status"), 302)
        self.assertEqual(r.get("redirect_to"), "http://127.0.0.1/admin")
        self.assertNotIn("text", r)


class TestFeatureFlags(unittest.TestCase):
    def test_optional_tools_hidden_and_refused_by_default(self):
        names = {t["function"]["name"] for t in H.active_tools()}
        self.assertFalse(names & (H.PEER_TOOLS | H.UI_TOOLS | {"audit_read"}))
        for tool in sorted(H.PEER_TOOLS | H.UI_TOOLS | {"audit_read"}):
            args, probs, _ = H.validate_tool_call(tool, {})
            self.assertIsNone(args, tool)
            self.assertTrue(probs, tool)
            res, _ = H.Session.run_tool(object.__new__(H.Session), tool, {})
            self.assertIn("disabled", res.get("error", ""), tool)

    def test_prompt_omits_disabled_tools(self):
        sp = H.build_system_prompt("t", "hello")
        self.assertNotIn("- message_bot(", sp)
        self.assertNotIn("- ui_publish(", sp)
        self.assertIn("- list_skills(", sp)

    def test_audit_read_defaults_off_and_needs_base(self):
        self.assertFalse(H.CFG.get("audit_read_enabled", False))
        self.assertIn("disabled", H.t_audit_read("latest/run-summary.json").get("error", ""))

    def test_peer_host_is_config_driven(self):
        src = Path(H.__file__).read_text()
        self.assertNotIn("BOTMSG_ALLOWED_HOST =", src)
        self.assertIn('CFG.get("peer_msg_allowed_host")', src)


class TestLoopBreakerImport(unittest.TestCase):
    def test_loop_breaker_is_loaded(self):
        self.assertIsNotNone(H.HarnessLoopDetector)
        from positronic.loop_breaker import HarnessLoopDetector
        self.assertIs(H.HarnessLoopDetector, HarnessLoopDetector)

    def test_no_dynamic_import_from_data_dir(self):
        src = Path(H.__file__).read_text()
        self.assertNotIn("spec_from_file_location", src)
        self.assertIn("from positronic import memory_index", src)


class TestToolSubprocess(unittest.TestCase):
    def test_child_env_is_clean(self):
        with mock.patch.dict(os.environ, {"MY_API_TOKEN": "supersecret"}):
            rc, out, err = H.run_as_tool_user(["/usr/bin/env"])
        self.assertEqual(rc, 0)
        self.assertNotIn(b"supersecret", out)
        self.assertNotIn(b"MY_API_TOKEN", out)

    def test_output_is_bounded(self):
        rc, out, err = H.run_as_tool_user(["/usr/bin/yes", "0123456789"], timeout=2)
        self.assertLessEqual(len(out), H.TOOL_CAPTURE_MAX_BYTES)
        self.assertEqual(rc, 124)

    def test_empty_tool_user_does_not_crash(self):
        self.assertEqual(H.tool_uid(), os.geteuid())


class TestFilePaths(unittest.TestCase):
    def setUp(self):
        Path(H.WORK).mkdir(parents=True, exist_ok=True)

    def test_symlink_escape_blocked(self):
        link = Path(H.WORK) / "esc"
        if not link.is_symlink():
            link.symlink_to("/etc/passwd")
        self.assertIn("error", H.filetool({"op": "read", "path": str(link)}))

    def test_outside_roots_blocked(self):
        self.assertIn("error", H.filetool({"op": "read", "path": "/etc/hostname"}))
        self.assertIn("error", H.filetool({"op": "read", "path": "../../../etc/passwd"}))

    def test_prefix_sibling_not_treated_as_inside(self):
        sibling = H.WORK + "-evil"
        os.makedirs(sibling, exist_ok=True)
        Path(sibling, "x.txt").write_text("x")
        self.assertIn("error", H.filetool({"op": "read", "path": os.path.join(sibling, "x.txt")}))


class TestBodyParsing(unittest.TestCase):
    class Fake:
        def __init__(self, headers, body=b""):
            self.headers = headers
            self.rfile = io.BytesIO(body)

    def test_invalid_lengths_rejected(self):
        for cl in ("-5", "abc", "", "1.5", "+3"):
            with self.subTest(cl=cl):
                with self.assertRaises(H.BodyError) as cm:
                    H.read_body(self.Fake({"Content-Length": cl}), 100)
                self.assertEqual(cm.exception.code, 400)

    def test_oversized_rejected(self):
        with self.assertRaises(H.BodyError) as cm:
            H.read_body(self.Fake({"Content-Length": "1000"}), 100)
        self.assertEqual(cm.exception.code, 413)

    def test_valid_body(self):
        self.assertEqual(H.read_body(self.Fake({"Content-Length": "3"}, b"abc"), 100), b"abc")


class TestWebUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H.Web)
        cls.port = cls.srv.server_port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def req(self, method, path, headers=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, hdrs, data

    def raw(self, text):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(text.encode())
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
        return data.decode(errors="replace").splitlines()[0] if data else ""

    def test_security_headers_and_no_version(self):
        st, h, body = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("script-src 'self'", h["content-security-policy"])
        self.assertIn("frame-ancestors 'none'", h["content-security-policy"])
        self.assertNotIn("unsafe-inline'; script", h["content-security-policy"])
        for k in ("x-content-type-options", "x-frame-options", "referrer-policy", "permissions-policy",
                  "cross-origin-opener-policy"):
            self.assertIn(k, h)
        self.assertEqual(h["server"], "positronic")
        self.assertNotIn(b"<script>", body)

    def test_get_new_is_not_allowed(self):
        self.assertEqual(self.req("GET", "/new")[0], 405)

    def test_post_new_requires_same_origin(self):
        origin = "http://127.0.0.1:%d" % self.port
        st, h, _ = self.req("POST", "/new", {"Origin": origin})
        self.assertEqual(st, 303)
        self.assertIn("HttpOnly", h.get("set-cookie", ""))
        self.assertEqual(self.req("POST", "/new", {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.req("POST", "/new")[0], 403)

    def test_bad_host_rejected(self):
        self.assertEqual(self.req("GET", "/", {"Host": "evil.example"})[0], 421)

    def test_bad_content_length(self):
        o = "Origin: http://127.0.0.1:%d\r\n" % self.port
        base = "POST /send HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n" % self.port + o + "Connection: close\r\n"
        self.assertIn(" 400 ", self.raw(base + "Content-Length: -5\r\n\r\n"))
        self.assertIn(" 400 ", self.raw(base + "Content-Length: abc\r\n\r\n"))
        self.assertIn(" 413 ", self.raw(base + "Content-Length: 999999999\r\n\r\n"))


class TestScrubbing(unittest.TestCase):
    def test_secret_formats(self):
        import failure_replay as fr
        import dream_cycle as dc
        fake_aws = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
        fake_slack_prefix = "xox" + "b-" + "123456789012"
        fake_slack = fake_slack_prefix + "-abcdefghijklmnop"
        samples = ['{"password": "hunter2secret"}', "Authorization: Bearer abcdef123456",
                   "X-Core-Token: tok_abcdef123456", "X-API-Key: key_abcdef123456",
                   "https://user:pa55word@example.com/", fake_aws,
                   "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123",
                   fake_slack]
        needles = ["hunter2secret", "abcdef123456", "tok_abcdef123456", "key_abcdef123456", "pa55word",
                   fake_aws, "eyJzdWIiOiIxMjM0NTY3ODkwIn0", fake_slack_prefix]
        for mod in (fr, dc):
            for s in samples:
                out = mod.scrub(s)
                for n in needles:
                    self.assertNotIn(n, out, "%s leaked in %r -> %r" % (mod.__name__, s, out))

    def test_loop_events_scrubbed(self):
        import failure_replay as fr
        obj = fr.scrub_obj({"loop_events": [{"detail": "token=abcdef123456"}]})
        self.assertNotIn("abcdef123456", json.dumps(obj))


class TestCoreToken(unittest.TestCase):
    def test_import_does_not_need_token_file(self):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(REPO / "src"))
        for mod in ("positronic.core_server", "positronic.ui_server"):
            r = subprocess.run([sys.executable, "-c", "import %s" % mod], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_token_generated_private(self):
        path = os.path.join(_TMP, "tok", ".core-token")
        with mock.patch.dict(os.environ, {"AGENT_CORE_TOKEN_FILE": path, "AGENT_CORE_TOKEN": ""}):
            tok = H.load_core_token(create=True)
            self.assertTrue(tok)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(H.load_core_token(create=False), tok)


class TestExampleWebUI(unittest.TestCase):
    def test_uses_kit_send_message_and_answer(self):
        src = (REPO / "examples" / "minimal-webui" / "webui.py").read_text()
        self.assertIn("kit.send_message(", src)
        self.assertIn('"answer"', src)
        self.assertNotIn("kit.turn(", src)


def _load_webui_module():
    path = REPO / "examples" / "minimal-webui" / "webui.py"
    spec = importlib.util.spec_from_file_location("example_webui", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeKit:
    def health(self):
        return {"model": "test"}

    def new_session(self, end_sid=None):
        return {"id": "s1"}

    def send_message(self, sid, text, images=()):
        return {"sid": sid, "answer": "ok"}


class TestHostAllowlistAndReports(unittest.TestCase):
    def _serve(self, handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_port

    def _get(self, port, path, host=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.putrequest("GET", path, skip_host=True)
        c.putheader("Host", host if host is not None else "127.0.0.1:%d" % port)
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, hdrs, body

    def test_example_webui_rejects_foreign_host(self):
        mod = _load_webui_module()
        port = self._serve(mod.make_handler(_FakeKit()))
        self.assertEqual(self._get(port, "/")[0], 200)
        self.assertEqual(self._get(port, "/", host="evil.example")[0], 421)
        self.assertEqual(self._get(port, "/", host="evil.example:%d" % port)[0], 421)
        self.assertEqual(self._get(port, "/", host="localhost:%d" % port)[0], 200)

    def test_ui_server_guard_rejects_foreign_host_for_any_module(self):
        from positronic import ui_server
        mod = _load_webui_module()
        port = self._serve(ui_server.with_host_guard(mod.make_handler(_FakeKit()), "127.0.0.1"))
        self.assertEqual(self._get(port, "/")[0], 200)
        st, hdrs, _ = self._get(port, "/", host="evil.example")
        self.assertEqual(st, 421)
        self.assertIn("x-frame-options", hdrs)

    def test_reports_view_rejects_symlink_escape(self):
        reports = Path(H.REPORTS)
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "ok.txt").write_text("fine")
        outside = Path(_TMP) / "outside-secret.txt"
        outside.write_text("SECRET")
        link = reports / "leak.txt"
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(outside)
        self.assertEqual(H.read_report_file("ok.txt"), b"fine")
        self.assertIsNone(H.read_report_file("leak.txt"))
        port = self._serve(H.Web)
        self.assertEqual(self._get(port, "/reports/view?f=leak.txt")[0], 404)
        self.assertEqual(self._get(port, "/reports/view?f=ok.txt")[0], 200)

    def test_session_and_index_permissions(self):
        sess = H.Session("cli")
        self.assertEqual(os.stat(sess.path).st_mode & 0o777, 0o600)
        H.db().close()
        self.assertEqual(os.stat(H.INDEX).st_mode & 0o077, 0)

    def test_memory_index_skips_symlinks(self):
        from positronic import memory_index as mi
        d = Path(_TMP) / "mi"
        d.mkdir(exist_ok=True)
        outside = Path(_TMP) / "outside-note.md"
        outside.write_text("# outside\nsecret-marker")
        link = d / "link.md"
        if not link.is_symlink():
            link.symlink_to(outside)
        self.assertIsNone(mi._read_bounded(link))
        real = d / "real.md"
        real.write_text("# real\nhello")
        self.assertEqual(mi._read_bounded(real), b"# real\nhello")

    def test_distilled_skill_scrubbed_and_private(self):
        sys.path.insert(0, str(REPO / "dream"))
        import distill_skill as ds
        md = ("---\nname: t\ndescription: test skill\nversion: 1.0\nupdated: 2026-12-21\n---\n\n"
              "# T\n\n## When to use\nAlways, when testing the skill writer carefully.\n\n"
              "## Procedure\n1. Use token=abcdef1234567890 carefully and verify.\n\n## Pitfalls\nNone known yet.\n")
        d = Path(_TMP) / "skills"
        res = ds.safe_write_skill("test-skill", md, skills_dir=d)
        target = Path(res["target"])
        self.assertNotIn("abcdef1234567890", target.read_text())
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)


if __name__ == "__main__":
    unittest.main()
