# Configuration Reference

Positronic can be configured through a JSON file (`config.json`), environment variables, or both. **Environment variables always take precedence over `config.json`**, and if no `config.json` exists yet, Positronic starts cleanly with safe localhost defaults.

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `AGENT_CONFIG` | `./config.json` | Path to JSON configuration file (optional). |
| `LLM_BASE_URL` | `http://127.0.0.1:8080/v1` | OpenAI-compatible inference base URL (`dream_cycle.py` accepts host root without `/v1` as well). |
| `AGENT_MODEL` | `auto` | Explicit model name, or `auto` to query `GET /v1/models`. |
| `AGENT_CONTEXT_TOKENS` | *(auto)* | Override detected context window size (tokens). |
| `POSITRONIC_DATA_DIR` | *(unset)* | Alias for `AGENT_DATA_DIR` (used only when `AGENT_DATA_DIR` is not set). |
| `AGENT_DATA_DIR` | `./data` | Root directory for memory, sessions, logs, skills, reports, and dream outputs. |
| `AGENT_WORK_DIR` | `./work` | Writable scratch directory exposed to sandboxed tools. |
| `AGENT_NAME` | `Assistant` | Display name for the agent persona. |
| `AGENT_ID` | `agent-01` | Machine-readable agent identifier (used in logs and optional peer messaging). |
| `AGENT_TIMEZONE` | `UTC` | IANA timezone name (e.g., `UTC`, `Europe/Berlin`, `Asia/Tokyo`). |
| `AGENT_CORE_BIND` | `127.0.0.1` | Bind address for `positronic.core_server`. Keep loopback-only in production. |
| `AGENT_CORE_PORT` | `8098` | TCP port for `positronic.core_server`. |
| `AGENT_WEB_BIND` | `127.0.0.1` | Bind address for `positronic.ui_server` and built-in web UI. |
| `AGENT_WEB_PORT` | `8095` | TCP port for the web UI. |
| `AGENT_TOOL_USER` | `""` | Optional OS username for dropping privileges during sandboxed tool execution. |
| `POSITRONIC_UI_USER` | `nobody` | OS username to drop to when `positronic.ui_server` is launched as root. |
| `AGENT_LOOP_LOG` | `<data dir>/dream/loop-breaker.jsonl` | Path for loop-breaker JSONL event logs. |
| `DREAM_OUT_DIR` | `./data/dream` | Directory where nightly dream artifacts are written. |
| `DREAM_EXTRA_LOG_DIR` | `""` | Optional directory of additional application logs to include in the dream window. |
| `ACTIVITY_FEED_URL` | `http://127.0.0.1:8090` | Optional read-only JSON activity feed endpoint used by `dream/failure_replay.py`. |
| `AGENT_CORE_TOKEN` | *(unset)* | Shared secret for the `X-Core-Token` header between `ui_server` and `core_server`. If unset, the token file is used. |
| `AGENT_CORE_TOKEN_FILE` | `<data dir>/.core-token` | Token file. `core_server` creates it with mode `0600` on first start. |
| `AGENT_CONTACTS_DIR` | `<data dir>/contacts` | Optional peer-agent contact files (`<agent-id>.json` plus `<agent-id>.secret`). |
| `POSITRONIC_EXTRA_NOTES_DIR` | *(unset)* | Optional directory of extra `*.md` lesson notes indexed by `positronic.memory_index`. |

---

## `config.json` Fields

Start from [`config.example.json`](../config.example.json):

### Model & Context
- `api_base` (string): OpenAI-compatible `/v1` endpoint.
- `model` (string): `"auto"` or an explicit model ID.
- `context_tokens` (int, default `32768`): Fallback context window when server auto-detection is unavailable.
- `max_output_tokens` (int, default `6144`): Maximum tokens generated per completion call.
- `reserve_tokens` (int, default `1024`): Safety buffer kept free inside the context window.
- `temperature` (float, default `0.7`): Sampling temperature.
- `request_timeout_s` (int, default `900`): Per-request HTTP timeout (generous for CPU/hybrid local inference).
- `max_tool_steps` (int, default `16`): Maximum tool-call iterations per user turn.
- `max_continuations` (int, default `2`): Maximum automatic continuations if a reply stops mid-response.

### Memory & Retrieval
- `recent_entries` (int, default `6`): Number of most recent memory entries included in the system prompt.
- `relevant_entries` (int, default `6`): Number of SQLite FTS5 matches included for the current user message.
- `state_max_chars` (int, default `6000`): Character cap for the rolling current-state note.

### Tool Limits & Sandboxing
- `shell_timeout_s` (int, default `60`): Hard timeout for sandboxed shell commands.
- `tool_output_chars` (int, default `8000`): Truncation cap for stdout/stderr returned to the model.
- `file_read_chars` (int, default `20000`): Truncation cap for `read_file`.
- `file_write_max_bytes` (int, default `5242880`): 5 MiB cap for `write_file`.
- `image_max_bytes` (int, default `20971520`): 20 MiB cap for `view_image`.
- `http_get_enabled` (bool, default `true`): Enables SSRF-protected public `http_get`.
- `http_get_max_bytes` (int, default `2097152`): 2 MiB response cap for `http_get`.

### Optional Integrations (Disabled by Default)
- `audit_read_enabled` (bool, default `false`) + `audit_base_url` (string) + `audit_allowed_paths` (list of regexes, default `[]`): Read-only external audit feed. `audit_read` stays unavailable until it is enabled, a base URL is set, and at least one allowed path is listed.
- `bot_messaging_enabled` / `peer_messaging_enabled` (bool, default `false`): Asynchronous peer-agent messaging via configured contact files. While disabled, `list_contacts`, `message_bot`, `check_inbox` and `request_contact` are hidden from the model and refused if called.
- `peer_msg_allowed_host` (string, default `""`): The only HTTPS host that peer-agent webhooks may point to. Outbound peer messages are disabled while it is empty.
- `ui_manage_enabled` (bool, default `false`) + `ui_live_public_url` / `ui_preview_public_url`: Self-editable preview/live web UI workflow. While disabled, the UI tools (`ui_preview_restart`, `ui_publish`, `ui_preview_check`, `edit_file`, `ui_rollback`) are hidden and refused.
- `web_allowed_hosts` (list, default `[]`): Extra `Host` header names the built-in web UI accepts besides `127.0.0.1`, `localhost`, `[::1]` and `web_bind` (DNS-rebinding protection).
- `timezone` (string, default `UTC`): IANA timezone for timestamps. `AGENT_TIMEZONE` overrides it.
