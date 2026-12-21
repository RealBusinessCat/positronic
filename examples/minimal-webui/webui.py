# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Minimal example pluggable web UI for Positronic (served by positronic.ui_server).

Start the Core API first:
    PYTHONPATH=src python3 -m positronic.core_server

Then launch this UI with the privilege-dropped runner:
    PYTHONPATH=src python3 -m positronic.ui_server --ui-dir ./examples/minimal-webui --bind 127.0.0.1 --port 8095

Security notes:
  * Scripts and styles are separate files (/app.js, /app.css), so a strict
    Content-Security-Policy (script-src 'self') works without inline code.
  * State-changing POST requests must come from the same origin (Origin header).
  * Request bodies are size-limited and Content-Length is validated.
  * Errors returned to the browser are generic; details go to the server log.
"""

import html
import json
import os
import sys
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler

MAX_BODY = 64 * 1024

SECURITY_HEADERS = (
    ("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
     "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)

PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Positronic Chat</title>
  <link rel="stylesheet" href="/app.css">
  <script src="/app.js" defer></script>
</head>
<body>
  <h1>Positronic</h1>
  <div class="meta">Minimal example UI &middot; Model: __MODEL__</div>
  <div id="log">Ready. Send a message below to start a session.</div>
  <form id="chat-form">
    <input id="msg" type="text" placeholder="Ask Positronic anything..." autocomplete="off" required>
    <button type="submit">Send</button>
  </form>
</body>
</html>
"""

PAGE_CSS = """body { font-family: system-ui, sans-serif; max-width: 780px; margin: 2rem auto; padding: 0 1rem; color: #1f2937; }
h1 { font-size: 1.4rem; margin-bottom: 0.25rem; }
.meta { color: #6b7280; font-size: 0.9rem; margin-bottom: 1.25rem; }
#log { border: 1px solid #e5e7eb; border-radius: 8px; padding: 1rem; min-height: 260px; background: #f9fafb; white-space: pre-wrap; }
form { display: flex; gap: 0.5rem; margin-top: 0.75rem; }
input[type=text] { flex: 1; padding: 0.6rem 0.75rem; border: 1px solid #d1d5db; border-radius: 6px; font-size: 1rem; }
button { padding: 0.6rem 1.1rem; border: 0; border-radius: 6px; background: #2563eb; color: #fff; font-weight: 600;  }
"""

PAGE_JS = r"""const form = document.getElementById("chat-form");
const msg = document.getElementById("msg");
const log = document.getElementById("log");
let sid = null;

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = msg.value.trim();
  if (!text) return;
  msg.value = "";
  log.textContent += "\n\nYou: " + text + "\nAssistant: ...";
  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({session_id: sid, text})
    });
    const data = await res.json();
    if (data.session_id) sid = data.session_id;
    log.textContent = log.textContent.replace(/Assistant: \.\.\.$/, "Assistant: " + (data.answer || data.error || "(empty)"));
  } catch (err) {
    log.textContent = log.textContent.replace(/Assistant: \.\.\.$/, "Assistant: (request failed)");
  }
});
"""


def allowed_hosts():
    """Host names this UI answers to: loopback, the bind address, and AGENT_WEB_ALLOWED_HOSTS."""
    hosts = {"127.0.0.1", "localhost", "[::1]"}
    bind = os.environ.get("AGENT_WEB_BIND", "").strip().lower()
    if bind:
        hosts.add(bind if ":" not in bind or bind.startswith("[") else "[%s]" % bind)
    for h in os.environ.get("AGENT_WEB_ALLOWED_HOSTS", "").split(","):
        if h.strip():
            hosts.add(h.strip().lower())
    return hosts


def host_allowed(host_header):
    """DNS-rebinding defence: the Host header must name this server."""
    h = (host_header or "").strip().lower()
    if not h:
        return False
    if h.startswith("["):
        name = h.split("]", 1)[0] + "]"
    else:
        name = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    return name in allowed_hosts()


def _same_origin(handler):
    host = (handler.headers.get("Host") or "").strip().lower()
    sfs = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sfs and sfs not in ("same-origin", "none"):
        return False
    origin = handler.headers.get("Origin") or handler.headers.get("Referer")
    if not origin:
        return False
    try:
        o = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    return o.scheme in ("http", "https") and bool(o.netloc) and o.netloc.lower() == host


def make_handler(kit):
    """Factory called by positronic.ui_server with a Kit client bound to the Core API."""

    class MinimalHandler(BaseHTTPRequestHandler):
        server_version = "positronic"
        sys_version = ""
        timeout = 30

        def version_string(self):
            return "positronic"

        def send(self, code, body, ctype):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in SECURITY_HEADERS:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, code, obj):
            self.send(code, json.dumps(obj), "application/json; charset=utf-8")

        def do_GET(self):
            if not host_allowed(self.headers.get("Host")):
                return self.send(421, "misdirected request", "text/plain; charset=utf-8")
            path = urllib.parse.urlsplit(self.path).path
            try:
                if path in ("/", "/index.html"):
                    try:
                        model = html.escape(str(kit.health().get("model", "unknown")))
                    except Exception:
                        model = "unavailable"
                    return self.send(200, PAGE_HTML.replace("__MODEL__", model), "text/html; charset=utf-8")
                if path == "/app.js":
                    return self.send(200, PAGE_JS, "application/javascript; charset=utf-8")
                if path == "/app.css":
                    return self.send(200, PAGE_CSS, "text/css; charset=utf-8")
                return self.send(404, "not found", "text/plain; charset=utf-8")
            except Exception:
                traceback.print_exc(file=sys.stderr)
                return self.send(500, "internal error", "text/plain; charset=utf-8")

        def do_POST(self):
            if not host_allowed(self.headers.get("Host")):
                return self.send(421, "misdirected request", "text/plain; charset=utf-8")
            path = urllib.parse.urlsplit(self.path).path
            if path != "/api/chat":
                return self.send(404, "not found", "text/plain; charset=utf-8")
            if not _same_origin(self):
                return self.send_json(403, {"error": "cross-site request refused"})
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len.isdigit():
                return self.send_json(400, {"error": "invalid Content-Length"})
            n = int(raw_len)
            if n > MAX_BODY:
                return self.send_json(413, {"error": "request body too large"})
            try:
                payload = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("body must be an object")
            except Exception:
                return self.send_json(400, {"error": "invalid JSON body"})
            text = str(payload.get("text") or "").strip()
            if not text:
                return self.send_json(400, {"error": "text is required"})
            sid = payload.get("session_id")
            try:
                if not sid or not isinstance(sid, str):
                    sid = kit.new_session().get("id")
                # Blocking call to the Core API; the Core answers with {"sid", "answer"}.
                result = kit.send_message(sid, text) or {}
                if result.get("error"):
                    return self.send_json(502, {"session_id": result.get("sid", sid), "error": "the agent could not answer"})
                return self.send_json(200, {"session_id": result.get("sid", sid), "answer": result.get("answer", "")})
            except Exception:
                traceback.print_exc(file=sys.stderr)
                return self.send_json(502, {"error": "core API unavailable"})

        def log_message(self, fmt, *args):
            sys.stderr.write("%s\n" % (fmt % args))

    return MinimalHandler
