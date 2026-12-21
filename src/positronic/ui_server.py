#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Privilege-dropped web UI runner for pluggable frontend modules.

Why this exists:
    Rather than baking a single rigid frontend into the core runtime, this runner
    loads a user-editable webui.py module (passing it a safe Kit client bound to
    the localhost Core API). When started as root by systemd, it drops privileges
    to an unprivileged OS user before importing webui.py.

Usage:
    python3 -m positronic.ui_server --ui-dir ./examples/minimal-webui --bind 127.0.0.1 --port 8095
"""
import base64, http.client, json, os, pwd, re as _re, sys, time, traceback, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CORE = (os.environ.get("AGENT_CORE_BIND", "127.0.0.1"), int(os.environ.get("AGENT_CORE_PORT", "8098")))
_TOKEN = None


def get_token():
    """Core API token, loaded lazily (AGENT_CORE_TOKEN or the token file); never read at import time."""
    global _TOKEN
    if _TOKEN is None:
        from positronic import harness as _H
        _TOKEN = _H.load_core_token(create=False)
    return _TOKEN


UI_SECURITY_HEADERS = (
    ("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
     "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)


def allowed_hosts(bind=""):
    """Host names the UI runner answers to: loopback, the bind address, and AGENT_WEB_ALLOWED_HOSTS."""
    hosts = {"127.0.0.1", "localhost", "[::1]"}
    b = (bind or "").strip().lower()
    if b and b not in ("0.0.0.0", "::"):
        hosts.add(b if ":" not in b or b.startswith("[") else "[%s]" % b)
    for h in os.environ.get("AGENT_WEB_ALLOWED_HOSTS", "").split(","):
        if h.strip():
            hosts.add(h.strip().lower())
    return hosts


def host_allowed(host_header, allowed):
    """DNS-rebinding defence: the Host header must name this server."""
    h = (host_header or "").strip().lower()
    if not h:
        return False
    if h.startswith("["):
        name = h.split("]", 1)[0] + "]"
    else:
        name = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    return name in allowed


def with_host_guard(base, bind):
    """Wrap any pluggable UI handler so requests with an unexpected Host header get 421."""
    allowed = allowed_hosts(bind)

    class HostGuarded(base):
        def parse_request(self):
            ok = super().parse_request()
            if not ok:
                return False
            if not host_allowed(self.headers.get("Host"), allowed):
                body = b"misdirected request\n"
                self.send_response(421)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in UI_SECURITY_HEADERS:
                    self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                self.close_connection = True
                return False
            return True

    HostGuarded.__name__ = "HostGuarded_" + base.__name__
    return HostGuarded


class CoreError(Exception):
    pass


class Kit:
    def __init__(self, ui_dir, preview, port):
        self.ui_dir = ui_dir
        self.preview = preview
        self.port = port
        self.cookie_name = "agent_preview_sid" if preview else "agent_sid"
        self.static_dir = os.path.join(ui_dir, "static")
        self.templates_dir = os.path.join(ui_dir, "templates")

    # ---- files from the UI folder
    def read_template(self, name):
        return self._read(self.templates_dir, name).decode("utf-8")

    def _read(self, root, name):
        p = os.path.realpath(os.path.join(root, name))
        if not p.startswith(os.path.realpath(root) + "/"):
            raise PermissionError("outside UI folder")
        with open(p, "rb") as f:
            return f.read()

    _TYPES = {".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".html": "text/html; charset=utf-8",
              ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
              ".webp": "image/webp", ".ico": "image/x-icon", ".woff2": "font/woff2", ".woff": "font/woff", ".txt": "text/plain; charset=utf-8",
              ".json": "application/json", ".map": "application/json"}

    def serve_static(self, handler, rel):
        try:
            b = self._read(self.static_dir, rel)
        except Exception:
            return handler.send(404, "not found", "text/plain")
        ct = self._TYPES.get(os.path.splitext(rel)[1].lower(), "application/octet-stream")
        return handler.send(200, b, ct)

    # ---- core API
    def core(self, method, path, payload=None, timeout=1000):
        c = http.client.HTTPConnection(CORE[0], CORE[1], timeout=timeout)
        body = json.dumps(payload).encode() if payload is not None else None
        c.request(method, path, body=body, headers={"X-Core-Token": get_token(), "Content-Type": "application/json"})
        r = c.getresponse()
        data = r.read()
        ct = r.getheader("Content-Type", "")
        c.close()
        return r.status, ct, data

    def core_json(self, method, path, payload=None, timeout=1000):
        st, ct, data = self.core(method, path, payload, timeout)
        try:
            d = json.loads(data.decode("utf-8"))
        except Exception:
            d = {"error": "bad core response", "raw": data[:300].decode("utf-8", "replace")}
        d["_status"] = st
        return d

    def health(self):
        return self.core_json("GET", "/core/health", timeout=10)

    def get_session(self, sid):
        if not sid:
            return None
        d = self.core_json("GET", "/core/session?sid=" + urllib.parse.quote(sid), timeout=30)
        return None if d.get("_status") != 200 else d

    def new_session(self, end_sid=None):
        return self.core_json("POST", "/core/session/new", {"end_sid": end_sid}, timeout=1000)

    def send_message(self, sid, text, images=()):
        """Blocking: returns when Assistant has answered. images = [(name, bytes)]."""
        return self.core_json("POST", "/core/send", {"sid": sid, "text": text, "images": [{"name": n, "b64": base64.b64encode(b).decode()} for n, b in images]})

    def send_async(self, sid, text, images=()):
        """Returns at once with {"job", "sid"}; poll job(id) until state is done or error."""
        return self.core_json("POST", "/core/send_async", {"sid": sid, "text": text, "images": [{"name": n, "b64": base64.b64encode(b).decode()} for n, b in images]}, timeout=60)

    def job(self, jid):
        return self.core_json("GET", "/core/job?id=" + urllib.parse.quote(jid), timeout=30)

    def end_session(self, sid):
        return self.core_json("POST", "/core/end", {"sid": sid})

    def memories(self):
        return self.core_json("GET", "/core/memories", timeout=30).get("memories", [])

    def memory(self, doc_id):
        d = self.core_json("GET", "/core/memory?id=" + urllib.parse.quote(doc_id), timeout=30)
        return None if d.get("_status") != 200 else d

    def reports(self):
        return self.core_json("GET", "/core/reports", timeout=30).get("reports", [])

    def report(self, name):
        st, ct, data = self.core("GET", "/core/report?f=" + urllib.parse.quote(name), timeout=30)
        return data if st == 200 else None

    def image(self, p):
        st, ct, data = self.core("GET", "/core/image?p=" + urllib.parse.quote(p), timeout=30)
        return (data, ct) if st == 200 else (None, None)

    # ---- sessions list, cancel, skills, SSE streaming hooks: sessions list, cancel, skills, SSE streaming (thin wrappers over the Core API)
    _SID_RE = _re.compile(r"^[A-Za-z0-9\-]{1,80}$")
    _JOB_RE = _re.compile(r"^[a-f0-9]{1,64}$")
    _SLUG_RE = _re.compile(r"^[a-z0-9][a-z0-9\-]{0,63}$")
    _CHANNEL_RE = _re.compile(r"^[a-z0-9\-]{1,24}$")
    _TRAVERSAL_RE = _re.compile(r"(?:\.\.|%2f|%5c|%00|\\|/)", _re.IGNORECASE)

    def list_sessions(self, limit=50, offset=0, channel=None, include_ended=True):
        """GET /core/sessions. Returns {"sessions": [{"id","channel","title","first_prompt","created","updated",
        "message_count","turn_count","images_count","ended","active","busy"}], "total", "limit", "offset", "_status"},
        newest first. limit is clamped to 1..500, offset to >= 0. Bad channel -> {"error", "_status": 400}."""
        try:
            limit = max(1, min(int(limit), 500))
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            return {"error": "invalid limit or offset", "_status": 400}
        q = {"limit": str(limit), "offset": str(offset), "include_ended": "1" if include_ended else "0"}
        if channel:
            if not isinstance(channel, str) or not self._CHANNEL_RE.match(channel):
                return {"error": "invalid channel", "_status": 400}
            q["channel"] = channel
        return self.core_json("GET", "/core/sessions?" + urllib.parse.urlencode(q), timeout=30)

    def cancel_job(self, job=None, sid=None):
        """POST /core/cancel by job id (preferred) or by sid (cancels that session's running job).
        Returns {"ok": True, "cancelled": [job ids], "already_finished": [job ids], "sid", "_status": 200};
        _status 404 if no matching job, 400 if job/sid missing or invalid."""
        payload = {}
        if job:
            if not isinstance(job, str) or not self._JOB_RE.match(job):
                return {"error": "invalid job id", "_status": 400}
            payload["job"] = job
        elif sid:
            if not isinstance(sid, str) or not self._SID_RE.match(sid):
                return {"error": "invalid session id", "_status": 400}
            payload["sid"] = sid
        else:
            return {"error": "job or sid is required", "_status": 400}
        return self.core_json("POST", "/core/cancel", payload, timeout=30)

    def list_skills(self):
        """GET /core/skills. Returns {"skills": [{"slug","name","description","version","tags","updated","size_bytes"}], "_status"}."""
        return self.core_json("GET", "/core/skills", timeout=30)

    def read_skill(self, slug):
        """GET /core/skills/<slug>. Returns {"slug","name","description","version","tags","updated","size_bytes",
        "truncated","content" (full SKILL.md text),"body" (without frontmatter), "_status": 200}, or None if unknown/invalid."""
        if not isinstance(slug, str) or self._TRAVERSAL_RE.search(slug) or not self._SLUG_RE.match(slug):
            return None
        d = self.core_json("GET", "/core/skills/" + urllib.parse.quote(slug, safe=""), timeout=30)
        return None if d.get("_status") != 200 else d

    def stream_send(self, sid, text, images=None):
        """POST /core/send_stream. Opens the upstream SSE connection and returns a CoreStream (iterable of raw SSE
        byte chunks, with .status and .content_type). The upstream socket is always closed when iteration ends,
        when the CoreStream is close()d, or when it is garbage-collected (e.g. the browser disconnected), and the
        core cancels the model turn when its client goes away. images = [(name, bytes)] like send_async().
        If the core refuses (400/409/etc.) .status is that code and the chunks are the JSON error body."""
        if sid and (not isinstance(sid, str) or not self._SID_RE.match(sid)):
            return CoreStream.error(400, {"error": "invalid session id"})
        try:
            imgs = [{"name": n, "b64": base64.b64encode(b).decode()} for n, b in (images or ())]
        except Exception:
            return CoreStream.error(400, {"error": "invalid images"})
        payload = json.dumps({"sid": sid or "", "text": text or "", "images": imgs}).encode()
        c = http.client.HTTPConnection(CORE[0], CORE[1], timeout=1000)
        try:
            c.request("POST", "/core/send_stream", body=payload,
                      headers={"X-Core-Token": get_token(), "Content-Type": "application/json", "Accept": "text/event-stream"})
            r = c.getresponse()
        except Exception:
            c.close()
            return CoreStream.error(502, {"error": "core unavailable"})
        return CoreStream(c, r)

    @staticmethod
    def parse_multipart(body, ctype):
        import re
        m = re.search(r'boundary="?([^";]+)"?', ctype)
        if not m:
            return {}, {}
        boundary = b"--" + m.group(1).encode()
        fields, files = {}, {}
        for part in body.split(boundary):
            if b"\r\n\r\n" not in part:
                continue
            head, data = part.split(b"\r\n\r\n", 1)
            if data.endswith(b"\r\n"):
                data = data[:-2]
            head = head.decode("utf-8", "replace")
            nm = re.search(r'name="([^"]+)"', head)
            if not nm:
                continue
            fn = re.search(r'filename="([^"]*)"', head)
            if fn is not None:
                if fn.group(1):
                    files[nm.group(1)] = (fn.group(1), data)
            else:
                fields[nm.group(1)] = data.decode("utf-8", "replace")
        return fields, files


class CoreStream:
    """Iterator over raw SSE bytes from the Core API. Always closes the upstream connection (see Kit.stream_send)."""

    def __init__(self, conn, resp):
        self._conn = conn
        self._resp = resp
        self.status = resp.status
        self.content_type = resp.getheader("Content-Type", "") or ""
        self.is_sse = self.content_type.startswith("text/event-stream")

    @classmethod
    def error(cls, status, obj):
        s = cls.__new__(cls)
        s._conn = None
        s._resp = None
        s.status = status
        s.content_type = "application/json"
        s.is_sse = False
        s._body = json.dumps(obj).encode()
        return s

    def __iter__(self):
        try:
            if self._resp is None:
                body = getattr(self, "_body", b"")
                if body:
                    yield body
                return
            while True:
                try:
                    chunk = self._resp.read1(65536)
                except (OSError, http.client.HTTPException):
                    break
                if not chunk:
                    break
                yield chunk
        finally:
            self.close()

    def close(self):
        for obj in (self._resp, self._conn):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self._resp = None
        self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False

    def __del__(self):
        self.close()


BANNER = (b"<div id='agent-preview-banner' style='position:sticky;top:0;z-index:9999;background:#b8860b;color:#fff;"
          b"font:bold 13px system-ui,sans-serif;text-align:center;padding:4px'>PREVIEW: Assistant's development copy of the chat UI. "
          b"The live page is unchanged.</div>")


def drop_privileges(username=None):
    """Drop root privileges to an unprivileged OS user before loading webui.py.

    When started as a regular non-root user (e.g., local development), this is
    a safe no-op unless POSITRONIC_UI_USER / AGENT_UI_USER is explicitly set.
    """
    target = username or os.environ.get("POSITRONIC_UI_USER") or os.environ.get("AGENT_UI_USER", "").strip()
    if os.geteuid() == 0:
        target = target or "nobody"
        pw = pwd.getpwnam(target)
        os.initgroups(target, pw.pw_gid)
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)
    if os.geteuid() == 0:
        raise SystemExit("refusing to run the UI as root")


def main():
    import argparse, importlib.util
    ap = argparse.ArgumentParser()
    ap.add_argument("--ui-dir", required=True)
    ap.add_argument("--bind", default=os.environ.get("AGENT_WEB_BIND", "127.0.0.1"))
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--user", default=None, help="OS user to drop privileges to when started as root")
    a = ap.parse_args()
    drop_privileges(a.user)
    kit = Kit(a.ui_dir, a.preview, a.port)
    err = None
    handler_cls = None
    try:
        spec = importlib.util.spec_from_file_location("agent_webui", os.path.join(a.ui_dir, "webui.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        handler_cls = mod.make_handler(kit)
    except Exception:
        err = traceback.format_exc()
        sys.stderr.write(err)

    class Fallback(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (time.strftime("%FT%T"), fmt % args))

        def do_GET(self):
            body = b"UI failed to load. See the server log for details.\n"
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in UI_SECURITY_HEADERS:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        do_POST = do_GET

    base = handler_cls or Fallback
    if not hasattr(base, "timeout") or base.timeout is None:
        base.timeout = 30  # socket timeout for slow clients
    base.server_version = "positronic"
    base.sys_version = ""

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            traceback.print_exc()

    if a.preview:
        # mark every HTML page as PREVIEW, whatever the UI module does
        orig_end = base.end_headers

        class Marked(base):
            def end_headers(self):
                try:
                    self.send_header("X-Assistant-UI", "PREVIEW")
                except Exception:
                    pass
                return orig_end(self)

            if hasattr(base, "send"):
                _orig_send = base.send

                def send(self, code, body, ctype="text/html; charset=utf-8"):
                    if isinstance(body, str):
                        body = body.encode()
                    if "text/html" in ctype and b"agent-preview-banner" not in body:
                        low = body.lower()
                        i = low.find(b"<body")
                        if i >= 0:
                            j = body.find(b">", i)
                            body = body[: j + 1] + BANNER + body[j + 1:]
                        else:
                            body = BANNER + body
                    return self._orig_send(code, body, ctype)
        cls = Marked
    else:
        cls = base
    cls = with_host_guard(cls, a.bind)
    httpd = Server((a.bind, a.port), cls)
    print(time.strftime("%FT%T"), "agent ui on %s:%s dir=%s preview=%s loaded=%s" % (a.bind, a.port, a.ui_dir, a.preview, handler_cls is not None), flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
