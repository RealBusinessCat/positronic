# Positronic Architecture

This guide walks through how **Positronic** works under the hood—and *why* each design choice was made for self-hosted local LLMs.

---

## 1. Two-Process Privilege Separation

Positronic splits its runtime into two clean layers:

1. **Core API (`positronic.core_server`)** — Binds exclusively to `127.0.0.1:8098` by default. It owns session persistence, SQLite FTS5 memory, sandboxed tool execution, and communication with your local LLM server.
2. **Web UI Runner (`positronic.ui_server`)** — Loads a pluggable `webui.py` module and exposes only a curated `Kit` client (health, sessions, streaming turns, cancel, read-only memory). If launched by `systemd` as root, it drops privileges to an unprivileged OS user before importing `webui.py`.

**Why?** Even if you let an agent edit and hot-reload its own chat UI, the UI process never holds direct write access to memory, configs, or the model server.

---

## 2. The Request Loop & Exact Context Budgeting

Every user turn follows a predictable, auditable lifecycle in `positronic.harness.Session`:

1. **System prompt assembly (`build_system_prompt`):** Combines `IDENTITY.md`, `ONBOARDING.md`, workspace tool descriptions, the compact rolling *Current State* note, the skills index, recent memory entries, and FTS5-retrieved memories relevant to the user's message.
2. **Exact token measurement (`count_prompt_tokens`):** Queries the local server's `/tokenize` endpoint (supported by `llama-server`) to measure the *real* prompt token count rather than guessing with `chars / 4`. If `/tokenize` is unavailable, it falls back cleanly to a conservative estimator.
3. **Context window auto-detection (`context_tokens`):** Queries `/props` or `/slots` when available so changing `-c` on your model server automatically adjusts Positronic's budget without editing config files.
4. **Cooperative cancellation (`CancelControl`):** Every in-flight HTTP stream registers an abort hook. Calling `/core/cancel` or closing the client stream tears down the socket immediately so single-slot (`-np 1`) local servers free up right away.

---

## 3. Tool Schema Validation & Constrained Grammar Repair

Local models are much better at tool use when the harness catches small syntax slips deterministically:

1. **Strict pre-execution validation (`validate_tool_call`):** Before any tool runs, Positronic verifies that the tool name exists, required fields are present, types match, and unknown keys are rejected.
2. **Constrained repair (`constrained_tool_call`):** If a local model emits slightly malformed JSON or wrong field types, Positronic issues a short follow-up request with a JSON Schema constraint (`response_format`) to repair just that tool call—avoiding a wasted turn or confusing error cascade.
3. **OS-level sandboxing (`run_as_tool_user` + `bwrap`):** Shell commands execute inside `bubblewrap` with:
   - Read-only mount of `AGENT_DATA_DIR`
   - Writable mount of `AGENT_WORK_DIR` only
   - `--unshare-net` (no network access inside the shell sandbox)
   - Hard wall-clock timeout and process-group termination
   - Destructive file-removal commands (`rm`, `rmdir`, `unlink`, `shred`, `truncate`) refused by default to preserve auditability.

---

## 4. Append-Only Memory & SQLite FTS5 Search

Positronic treats memory as an **immutable log**:

- **Seed files (`data/memory/seed/`):** Foundational reference documents you place in the workspace.
- **Session & note entries (`data/memory/entries/`):** Numbered Markdown files appended during or at the end of sessions. Existing files are never silently rewritten or deleted.
- **SQLite FTS5 index (`data/memory/index.sqlite`):** Synchronized on demand (`index_sync`) using parameterized SQL queries, giving fast BM25 keyword search across thousands of entries without needing a vector database or embedding model.
- **Extended index (`positronic.memory_index`):** Adds dream outputs, skills, the active-rules sheet, and optional lesson notes (`POSITRONIC_EXTRA_NOTES_DIR`) to the same index. Mutable sources are re-indexed only when their SHA-256 changes; seed and entry rows are insert-only. The harness imports this module from the installed package only and never executes code stored in the data directory.
- **Active rules (`data/memory/active-rules.md`):** A short sheet of standing rules (see `examples/active-rules.example.md`) that the harness adds to the system prompt. The dream cycle's distillation pass keeps it current.
- **Rolling Current-State Note:** At session end, a short structured summary (`<= 6000` chars) is saved as a new versioned snapshot so the agent immediately remembers open tasks and recent user decisions in the next chat.

---

## 5. Deterministic Loop Breaking

`positronic.loop_breaker` provides two zero-dependency detectors:

- **`HarnessLoopDetector`:** Tracks normalized `(tool_name, args)` hashes, consecutive tool errors, and repeated output paragraphs (`detect_repeated_paragraphs`). When a threshold trips, it emits a concise intervention prompt telling the model to stop, list two distinct alternatives, and switch strategy.
- **`SpatialStuckDetector`:** Tracks 2D `(x, y)` progress and repeated action failures for spatial, robotics, or game-playing agents.

All triggers are logged as compact JSONL records (`loop-breaker.jsonl`) so the nightly failure replay can learn from them.

---

## 6. Nightly Dream Cycle & Failure Replay

`dream/dream_cycle.py` runs offline (typically via `positronic-dream.timer` at 03:00):

1. **PID-aware `flock` lock:** Guarantees two dream runs never overlap on a serial `-np 1` model server.
2. **Gather & scrub:** Collects the last 24 hours of memories, session transcripts, git logs, and optional failure-replay digests (`dream/failure_replay.py`), stripping common API keys/tokens with regex scrubbing before sending anything to the model.
3. **Five sequential passes:**
   - **Memory distillation:** Durable facts and open threads worth remembering.
   - **Self-critique:** Honest review of mistakes, retries, and preventive rules.
   - **Failure replay:** Preventive rules drawn from the worst recent turns and loop-breaker triggers (`dream/failure_replay.py`).
   - **Skill distillation:** A refreshed active-rules sheet and optionally one improved skill, validated and applied atomically (`dream/distill_skill.py`; `--no-apply` records proposals only).
   - **Journal:** Reflective narrative and questions for the user.
4. **Atomic writes:** Every output is written to a temp file and swapped into place via `os.replace`, then recorded in `dream-index.jsonl`.

---

## 7. Learning Upgrades

- **Procedural skill distillation:** Repeated lessons are promoted into versioned `skills/<slug>/SKILL.md` playbooks.
- **Curated active-rules sheet:** A compact rules list distilled from append-only memory, so rules do not compete with raw history for context.
- **Golden eval suite:** `evals/run_golden_evals.py` runs fast deterministic regression checks (CLI hygiene, loop breaker, memory, skills, security, OWASP static hygiene) and optional `--live` model checks.

---

## 8. Security Defaults

- **SSRF protection for `http_get`:** The host is resolved with `getaddrinfo`, and every resolved address must be globally routable (`ipaddress.is_global`; loopback, private, CGNAT, link-local, reserved, multicast and IPv4-mapped addresses are refused). Numeric disguises such as decimal or hex hosts are refused. The connection is pinned to the validated address, and redirects are reported, not followed.
- **Feature flags:** Peer messaging, UI management and audit reading are off by default. Disabled tools are hidden from the model and refused by both validation and execution.
- **Web UI hardening:** OWASP secure headers with a strict CSP (`script-src 'self'`, scripts served from `/app.js`), `HttpOnly` `SameSite=Strict` cookies, `Host` allow-listing, same-origin checks on every POST (CSRF), `POST /new` instead of `GET /new`, strict `Content-Length` validation (400/413), socket timeouts, a generic `Server` header, and generic error pages.
- **Tool subprocesses:** Run with a minimal environment (no inherited tokens), bounded output capture, and path checks using `realpath` + `commonpath`, `O_NOFOLLOW`, and exclusive temp files.
- **Core token:** Loaded lazily from `AGENT_CORE_TOKEN` or the token file, which is created with mode `0600`.
