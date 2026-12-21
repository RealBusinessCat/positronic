#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 RealBusinessCat
"""Localhost-only Core API server for Positronic.

Why this exists:
    Separating the Core API (bound to 127.0.0.1) from the web UI runner lets
    you run the chat interface as an unprivileged OS user—or even let the agent
    safely iterate on its own web UI—without ever exposing direct filesystem,
    memory, or model-server credentials to the frontend process.

Environment variables:
    AGENT_CORE_BIND  Interface to bind (default: 127.0.0.1)
    AGENT_CORE_PORT  TCP port to listen on (default: 8098)
    AGENT_CORE_TOKEN / AGENT_CORE_TOKEN_FILE  shared token or token file
"""
import base64, hmac, json, os, re, secrets, sys, threading, time, traceback, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from positronic import harness as H

CORE_BIND = os.environ.get("AGENT_CORE_BIND", "127.0.0.1")
CORE_PORT = int(os.environ.get("AGENT_CORE_PORT", "8098"))
TOKEN = None  # loaded lazily by get_token(); never read at import time


def get_token():
    global TOKEN
    if TOKEN is None:
        TOKEN = H.load_core_token(create=True)
    return TOKEN
SID_RE = re.compile(r"^[A-Za-z0-9\-]{1,80}$")
JOB_ID_RE = re.compile(r"^[a-f0-9]{1,64}$")
TRAVERSAL_RE = re.compile(r"(?:\.\.|%2f|%5c|%00|\\)", re.IGNORECASE)
JOBS = {}
JOBS_LOCK = threading.Lock()
MAX_BODY = H.CFG["image_max_bytes"] * 2 + 1024 * 1024


class BodyTooLarge(Exception):
    pass


class BadRequest(Exception):
    pass


def session_summary(s, busy=False):
    meta = H.session_metadata(s, busy=busy)
    meta["images"] = list(s.images)
    return meta


def render_history(s):
    """Same rendering rules as the original chat page, as structured data for any UI."""
    out = []
    for m in s.history:
        role = m.get("role")
        c = m.get("content")
        if isinstance(c, list):
            c = " ".join(p.get("text", "") for p in c if p.get("type") == "text")
        if role == "assistant":
            _, c = H.split_think(c, None)
            if m.get("tool_calls"):
                out.append({"role": "tool_call", "text": "tool call: " + ", ".join("%s(%s)" % (t["function"]["name"], t["function"].get("arguments")) for t in m["tool_calls"])})
            if not c:
                continue
        if role == "tool":
            out.append({"role": "tool_result", "text": "tool result: " + H.clip(c or "", 1500)})
            continue
        if role == "harness_note":
            continue
        if role == "user" and isinstance(c, str) and c.startswith("[Image(s) requested with view_image"):
            mm = re.search(r": (.*)\]$", c)
            out.append({"role": "viewed", "images": (mm.group(1).split(", ") if mm else [])})
            continue
        imgs = [p for p in s.images if p in (c or "")] if role == "user" else []
        out.append({"role": "user" if role == "user" else "assistant", "text": c or "", "images": imgs})
    return out


def last_turn_stats(sid):
    """Token usage and speed of the most recent model responses of this session, from the step log."""
    stats = {"prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0, "steps": 0, "prompt_per_second": None, "predicted_per_second": None}
    try:
        with open(H.STEPLOG, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4 * 1024 * 1024))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return stats
    recs = []
    for l in lines:
        try:
            r = json.loads(l)
        except Exception:
            continue
        if r.get("session") == sid:
            recs.append(r)
    start = 0
    for i, r in enumerate(recs):
        if r.get("kind") == "prompt":
            start = i
    for r in recs[start:]:
        if r.get("kind") != "model_response":
            continue
        u = r.get("usage") or {}
        t = r.get("timings") or {}
        stats["prompt_tokens"] = u.get("prompt_tokens", stats["prompt_tokens"])
        stats["completion_tokens"] += int(u.get("completion_tokens") or 0)
        stats["seconds"] += float(r.get("seconds") or 0)
        stats["steps"] += 1
        if t.get("prompt_per_second") is not None:
            stats["prompt_per_second"] = t.get("prompt_per_second")
        if t.get("predicted_per_second") is not None:
            stats["predicted_per_second"] = t.get("predicted_per_second")
    stats["seconds"] = round(stats["seconds"], 2)
    if stats["predicted_per_second"] is None and stats["seconds"] > 0:
        stats["predicted_per_second"] = round(stats["completion_tokens"] / stats["seconds"], 2)
    return stats


def _validate_sid(sid):
    if not isinstance(sid, str) or not SID_RE.match(sid):
        return False
    root = os.path.realpath(H.SESSDIR)
    p = os.path.realpath(os.path.join(root, sid + ".json"))
    return p.startswith(root + os.sep)


def load_session(sid):
    if not _validate_sid(sid):
        return None
    p = os.path.realpath(os.path.join(H.SESSDIR, sid + ".json"))
    if not os.path.isfile(p):
        return None
    return H.Session("web", sid=sid)


def _busy_sids():
    with JOBS_LOCK:
        return {j["sid"] for j in JOBS.values() if j["state"] in ("running", "cancelling")}


def _prune_old_jobs_locked():
    now = time.time()
    for k in [k for k, j in JOBS.items() if j.get("finished") and now - j["finished"] > 3600]:
        JOBS.pop(k, None)


def _public_job(j):
    return {k: v for k, v in j.items() if not k.startswith("_")}


def _register_job(sid, mode="async"):
    with JOBS_LOCK:
        if any(j["sid"] == sid and j["state"] in ("running", "cancelling") for j in JOBS.values()):
            return None, None
        _prune_old_jobs_locked()
        jid = secrets.token_hex(8)
        ctrl = H.CancelControl()
        JOBS[jid] = {
            "id": jid,
            "sid": sid,
            "mode": mode,
            "state": "running",
            "started": time.time(),
            "_cancel": ctrl,
        }
        return jid, ctrl


def _finish_job(job_id, **fields):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is not None:
            job.update(fields)
            job["finished"] = time.time()


def run_turn_job(job_id, s, text, blobs, ctrl):
    # All JOBS mutations happen under JOBS_LOCK; the slow model call runs outside it.
    try:
        ans = s.turn(text, image_blobs=blobs, cancel=ctrl)
        _finish_job(job_id, state="done", answer=ans, stats=last_turn_stats(s.id))
    except H.TurnCancelled:
        _finish_job(job_id, state="cancelled", cancelled=True, stats=last_turn_stats(s.id))
    except Exception as e:
        H.steplog(s.id, "error", error="%s: %s" % (type(e).__name__, e))
        _finish_job(job_id, state="error", error="turn failed: %s" % type(e).__name__)


def _parse_images(items):
    blobs = []
    if not items:
        return blobs
    if not isinstance(items, list) or len(items) > 10:
        raise BadRequest("invalid images list")
    for i in items:
        if not isinstance(i, dict):
            raise BadRequest("invalid image item")
        name = str(i.get("name") or "image")[:120]
        try:
            raw = base64.b64decode(i.get("b64") or "", validate=True)
        except Exception:
            raise BadRequest("invalid base64 image")
        if len(raw) > H.CFG["image_max_bytes"]:
            raise BodyTooLarge("image too large")
        blobs.append((name, raw))
    return blobs


class Core(BaseHTTPRequestHandler):
    server_version = "positronic"
    sys_version = ""
    timeout = 60

    def version_string(self):
        return "positronic"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (H.ts_iso(), fmt % args))

    def _security_headers(self, sse=False):
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if sse:
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
        else:
            self.send_header("Cache-Control", "no-store")

    def send(self, code, obj, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._security_headers(sse=False)
        self.end_headers()
        self.wfile.write(body)

    def _sse_write(self, event_name, payload):
        data = json.dumps(payload, ensure_ascii=False)
        chunk = ("event: %s\ndata: %s\n\n" % (event_name, data)).encode("utf-8")
        self.wfile.write(chunk)
        self.wfile.flush()

    def authed(self):
        return hmac.compare_digest(self.headers.get("X-Core-Token", "").encode(), get_token().encode())

    def body_json(self):
        cl = self.headers.get("Content-Length", "0") or "0"
        try:
            n = int(cl)
        except ValueError:
            raise BadRequest("invalid Content-Length")
        if n < 0:
            raise BadRequest("invalid Content-Length")
        if n > MAX_BODY:
            raise BodyTooLarge("body too large")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            raise BadRequest("invalid JSON body")
        if not isinstance(obj, dict):
            raise BadRequest("JSON body must be an object")
        return obj

    def _handle_cancel(self, jid=None, sid=None):
        if jid is not None and jid != "" and not JOB_ID_RE.match(str(jid)):
            return self.send(400, {"error": "invalid job id"})
        if sid is not None and sid != "" and not SID_RE.match(str(sid)):
            return self.send(400, {"error": "invalid session id"})
        if not jid and not sid:
            return self.send(400, {"error": "job or sid is required"})
        cancelled = []
        already_finished = []
        matched = False
        with JOBS_LOCK:
            targets = []
            if jid:
                j = JOBS.get(jid)
                if j:
                    targets.append(j)
            else:
                for j in JOBS.values():
                    if j.get("sid") == sid:
                        targets.append(j)
            for j in targets:
                matched = True
                if j["state"] in ("running", "cancelling"):
                    j["state"] = "cancelling"
                    cancelled.append((j["id"], j.get("_cancel")))
                else:
                    already_finished.append(j["id"])
        if not matched:
            return self.send(404, {"error": "no matching job"})
        cancelled_ids = []
        for cid, ctrl in cancelled:
            if ctrl is not None:
                ctrl.cancel()
            cancelled_ids.append(cid)
        return self.send(200, {
            "ok": True,
            "cancelled": cancelled_ids,
            "already_finished": already_finished,
            "sid": sid,
        })

    def _handle_send_stream(self, d):
        text = (d.get("text") or "").strip()
        blobs = _parse_images(d.get("images") or [])
        if not text and not blobs:
            return self.send(400, {"error": "empty message"})
        req_sid = d.get("sid") or ""
        if req_sid and not SID_RE.match(str(req_sid)):
            return self.send(400, {"error": "invalid session id"})
        s = load_session(req_sid) if req_sid else None
        if not s or s.ended:
            s = H.Session("web")
        jid, ctrl = _register_job(s.id, mode="stream")
        if not jid:
            return self.send(409, {"error": "this chat is still answering the previous message", "sid": s.id})

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self._security_headers(sse=True)
        self.end_headers()

        write_lock = threading.Lock()
        client_gone = threading.Event()

        def emit_sse(ev_name, payload):
            if client_gone.is_set():
                return
            with write_lock:
                try:
                    self._sse_write(ev_name, payload)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    client_gone.set()
                    ctrl.cancel()

        emit_sse("start", {"job": jid, "sid": s.id})

        def on_event(ev):
            ev_type = ev.get("type", "status")
            payload = dict(ev)
            payload.pop("type", None)
            payload["sid"] = s.id
            payload["job"] = jid
            emit_sse(ev_type, payload)

        try:
            ans = s.turn(text, image_blobs=blobs, stream=True, on_event=on_event, cancel=ctrl)
            stats = last_turn_stats(s.id)
            with JOBS_LOCK:
                JOBS[jid].update(state="done", answer=ans, stats=stats, finished=time.time())
            emit_sse("done", {"job": jid, "sid": s.id, "answer": ans, "stats": stats})
        except H.TurnCancelled:
            stats = last_turn_stats(s.id)
            with JOBS_LOCK:
                JOBS[jid].update(state="cancelled", cancelled=True, stats=stats, finished=time.time())
            emit_sse("cancelled", {"job": jid, "sid": s.id, "stats": stats})
        except Exception as e:
            H.steplog(s.id, "error", error="%s: %s" % (type(e).__name__, e))
            with JOBS_LOCK:
                JOBS[jid].update(state="error", error="turn failed: %s" % type(e).__name__, finished=time.time())
            traceback.print_exc()  # details stay in the server log
            emit_sse("error", {"job": jid, "sid": s.id, "error": "internal error"})

    def do_GET(self):
        if not self.authed():
            return self.send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/core/health":
                return self.send(200, {
                    "ok": True,
                    "api_base": H.CFG["api_base"],
                    "model": H.CFG["model"],
                    "features": ["sse_stream", "sessions", "cancel", "skills"],
                })
            if u.path == "/core/sessions":
                try:
                    limit = int(q.get("limit", ["100"])[0])
                    offset = int(q.get("offset", ["0"])[0])
                except ValueError:
                    return self.send(400, {"error": "invalid limit or offset"})
                channel = q.get("channel", [""])[0].strip() or None
                if channel and not re.match(r"^[a-z0-9\-]{1,24}$", channel):
                    return self.send(400, {"error": "invalid channel"})
                inc_raw = q.get("include_ended", ["1"])[0].strip().lower()
                include_ended = inc_raw not in ("0", "false", "no")
                items, total = H.list_sessions(limit=limit, offset=offset, channel=channel,
                                               include_ended=include_ended, busy_sids=_busy_sids())
                return self.send(200, {"sessions": items, "total": total, "limit": max(1, min(limit, 500)), "offset": max(0, offset)})
            if u.path == "/core/session":
                sid = q.get("sid", [""])[0]
                if not sid or TRAVERSAL_RE.search(sid) or not SID_RE.match(sid):
                    return self.send(400, {"error": "invalid session id"})
                s = load_session(sid)
                if not s:
                    return self.send(404, {"error": "no such session"})
                busy = s.id in _busy_sids()
                d = session_summary(s, busy=busy)
                d["history"] = render_history(s)
                d["busy"] = busy
                return self.send(200, d)
            if u.path == "/core/job":
                jid = q.get("id", [""])[0]
                if not jid or not JOB_ID_RE.match(jid):
                    return self.send(400, {"error": "invalid job id"})
                with JOBS_LOCK:
                    j = JOBS.get(jid)
                    d = _public_job(j) if j else None
                if not d:
                    return self.send(404, {"error": "no such job"})
                s = load_session(d["sid"])
                if s:
                    d["history"] = render_history(s)
                return self.send(200, d)
            if u.path == "/core/skills":
                return self.send(200, {"skills": H.list_skills()})
            if u.path == "/core/skill" or u.path.startswith("/core/skills/"):
                if u.path == "/core/skill":
                    slug = q.get("slug", [""])[0]
                else:
                    raw_part = self.path.split("?", 1)[0][len("/core/skills/"):]
                    if TRAVERSAL_RE.search(raw_part) or "/" in raw_part:
                        return self.send(400, {"error": "invalid skill slug"})
                    slug = urllib.parse.unquote(raw_part)
                if not slug or TRAVERSAL_RE.search(slug) or not H.SKILL_SLUG_RE.match(slug):
                    return self.send(400, {"error": "invalid skill slug"})
                try:
                    sk = H.read_skill(slug)
                except ValueError:
                    return self.send(400, {"error": "invalid skill slug"})
                return self.send(200, sk) if sk else self.send(404, {"error": "no such skill"})
            if u.path == "/core/memories":
                return self.send(200, {"memories": list_mem()})
            if u.path == "/core/memory":
                r = H.read_memory(q.get("id", [""])[0])
                return self.send(200, r) if r else self.send(404, {"error": "no such memory"})
            if u.path == "/core/reports":
                return self.send(200, {"reports": sorted(os.listdir(H.REPORTS))})
            if u.path == "/core/report":
                raw_f = q.get("f", [""])[0]
                if not raw_f or TRAVERSAL_RE.search(raw_f) or "/" in raw_f:
                    return self.send(400, b"invalid report name", "text/plain")
                root = os.path.realpath(H.REPORTS)
                p = os.path.realpath(os.path.join(root, raw_f))
                if not p.startswith(root + os.sep) or not os.path.isfile(p):
                    return self.send(404, b"no such report", "text/plain")
                return self.send(200, open(p, "rb").read(), "text/plain; charset=utf-8")
            if u.path == "/core/image":
                raw_p = q.get("p", [""])[0]
                if not raw_p or TRAVERSAL_RE.search(raw_p):
                    return self.send(400, b"invalid path", "text/plain")
                p = os.path.realpath(raw_p)
                if not p.startswith(os.path.realpath(H.INBOX) + os.sep) or not os.path.isfile(p):
                    return self.send(404, b"no", "text/plain")
                with open(p, "rb") as f:
                    b = f.read()
                return self.send(200, b, H.image_mime(p, b) or "application/octet-stream")
            return self.send(404, {"error": "not found"})
        except Exception:
            traceback.print_exc()
            return self.send(500, {"error": "internal server error"})

    def do_POST(self):
        if not self.authed():
            return self.send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        try:
            d = self.body_json()
            if u.path == "/core/session/new":
                old = load_session(d.get("end_sid") or "")
                ended = None
                if old and not old.ended:
                    ended = old.end("new chat started in web UI")
                n = H.Session("web")
                return self.send(200, {"id": n.id, "ended_previous": ended})
            if u.path in ("/core/send_stream", "/core/stream"):
                return self._handle_send_stream(d)
            if u.path in ("/core/send", "/core/send_async"):
                text = (d.get("text") or "").strip()
                blobs = _parse_images(d.get("images") or [])
                if not text and not blobs:
                    return self.send(400, {"error": "empty message"})
                req_sid = d.get("sid") or ""
                if req_sid and not SID_RE.match(str(req_sid)):
                    return self.send(400, {"error": "invalid session id"})
                s = load_session(req_sid) if req_sid else None
                if not s or s.ended:
                    s = H.Session("web")
                if u.path == "/core/send":
                    jid, ctrl = _register_job(s.id, mode="sync")
                    if not jid:
                        return self.send(409, {"error": "this chat is still answering the previous message", "sid": s.id})
                    try:
                        ans = s.turn(text, image_blobs=blobs, cancel=ctrl)
                        stats = last_turn_stats(s.id)
                        with JOBS_LOCK:
                            JOBS[jid].update(state="done", answer=ans, stats=stats, finished=time.time())
                        return self.send(200, {"sid": s.id, "answer": ans, "stats": stats})
                    except H.TurnCancelled:
                        with JOBS_LOCK:
                            JOBS[jid].update(state="cancelled", cancelled=True, finished=time.time())
                        return self.send(200, {"sid": s.id, "cancelled": True})
                    except Exception as e:
                        H.steplog(s.id, "error", error="%s: %s" % (type(e).__name__, e))
                        with JOBS_LOCK:
                            JOBS[jid].update(state="error", error="turn failed: %s" % type(e).__name__, finished=time.time())
                        return self.send(200, {"sid": s.id, "error": "turn failed: %s" % type(e).__name__})
                jid, ctrl = _register_job(s.id, mode="async")
                if not jid:
                    return self.send(409, {"error": "this chat is still answering the previous message", "sid": s.id})
                threading.Thread(target=run_turn_job, args=(jid, s, text, blobs, ctrl), daemon=True).start()
                return self.send(202, {"job": jid, "sid": s.id})
            if u.path == "/core/cancel":
                return self._handle_cancel(jid=d.get("job") or d.get("id"), sid=d.get("sid"))
            m_cancel = re.match(r"^/core/job/([^/]+)/cancel$", u.path)
            if m_cancel:
                raw_jid = m_cancel.group(1)
                if TRAVERSAL_RE.search(raw_jid):
                    return self.send(400, {"error": "invalid job id"})
                return self._handle_cancel(jid=urllib.parse.unquote(raw_jid))
            if u.path == "/core/end":
                req_sid = d.get("sid") or ""
                if req_sid and not SID_RE.match(str(req_sid)):
                    return self.send(400, {"error": "invalid session id"})
                s = load_session(req_sid) if req_sid else None
                name = s.end("ended in web UI") if s else None
                return self.send(200, {"memory_entry": name})
            return self.send(404, {"error": "not found"})
        except BodyTooLarge:
            return self.send(413, {"error": "request body too large"})
        except BadRequest as e:
            return self.send(400, {"error": str(e)})
        except Exception:
            traceback.print_exc()
            return self.send(500, {"error": "internal server error"})


def list_mem():
    return H.list_memories()


def sweeper():
    while True:
        time.sleep(300)
        try:
            for sid, name in H.end_stale_web_sessions():
                print(H.ts_iso(), "ended idle web session", sid, "->", name, flush=True)
        except Exception:
            traceback.print_exc()


class CoreServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


USAGE = """usage: python3 -m positronic.core_server [--help]

Localhost-only Core API for Positronic.
  AGENT_CORE_BIND        interface to bind (default 127.0.0.1)
  AGENT_CORE_PORT        TCP port (default 8098)
  AGENT_CORE_TOKEN       shared token (optional; otherwise read from the token file)
  AGENT_CORE_TOKEN_FILE  token file (default <data dir>/.core-token, created 0600)
"""


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    if argv:
        print("unknown argument: %s\n%s" % (argv[0], USAGE), file=sys.stderr)
        return 2
    get_token()
    H.index_sync()
    httpd = CoreServer((CORE_BIND, CORE_PORT), Core)
    H.steplog("-", "core_start", bind=CORE_BIND, port=CORE_PORT)
    threading.Thread(target=sweeper, daemon=True).start()
    print(H.ts_iso(), "agent core on %s:%s api_base=%s" % (CORE_BIND, CORE_PORT, H.CFG["api_base"]), flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
