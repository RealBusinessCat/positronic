# Positronic

**A lightweight, auditable, local-first agent harness for self-hosted OpenAI-compatible LLMs.**

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Dependencies](https://img.shields.io/badge/runtime_dependencies-0_(stdlib_only)-brightgreen.svg)](requirements.txt)

Positronic gives local models (like `llama-server`, `vLLM`, or `Ollama`) the durable memory, safe tools, context discipline, and overnight self-reflection they need to be genuinely useful—without pulling in hundreds of third-party packages or hiding magic behind opaque abstractions.

Everything in Positronic runs on the **Python 3.11+ standard library** (plus optional Linux `bubblewrap` for OS-level shell sandboxing). You can read the entire runtime in an afternoon.

---

## Why Positronic?

Running an agent on a local model has very different constraints than calling a frontier cloud API:

- **Context windows are finite and precious.** Positronic measures exact prompt tokens via your server's `/tokenize` endpoint (with a clean fallback estimator) and trims history deliberately instead of crashing with context-overflow errors.
- **Local models occasionally emit slightly broken tool JSON.** Every tool call is validated against its JSON Schema *before* execution, and malformed calls are automatically repaired using constrained grammar decoding.
- **Memory should never silently vanish.** Positronic's memory store is strictly **append-only** (human-readable Markdown files indexed in SQLite FTS5), paired with a compact rolling *current-state* note loaded at the start of every session.
- **Repetition loops waste local GPU/CPU time.** A deterministic **Loop Breaker** catches repeated failing tool calls, duplicate output paragraphs, and spatial deadlocks, injecting a concise recovery nudge before a turn spirals.
- **Overnight reflection makes tomorrow better.** The **Nightly Dream Cycle** reviews the day's memories, transcripts, git history, and worst-turn **Failure Replay** digest to produce a distilled memory summary, a blunt self-critique, and a journal entry.

---

## Architecture at a Glance

```mermaid
flowchart LR
    User["User (CLI or Web UI)"] --> UI["ui_server.py<br/>(Unprivileged Frontend)"]
    UI -->|127.0.0.1:8098| Core["core_server.py<br/>(Localhost Core API)"]
    Core --> Harness["harness.py<br/>(Budgeting, Schema Repair,<br/>Loop Breaker, Tools)"]
    Harness --> LLM["Local LLM Server<br/>(llama-server / vLLM / Ollama)"]
    Harness --> Mem["Append-Only Memory<br/>(Markdown + SQLite FTS5)"]
    Harness --> Sandbox["Sandboxed Tools<br/>(bubblewrap Shell, Files, HTTP GET)"]
    Harness --> Skills["Procedural Skills<br/>(skills/*/SKILL.md)"]
    Dream["dream_cycle.py<br/>(Nightly Timer)"] --> Mem
    Dream --> Replay["failure_replay.py<br/>(Worst 3-5 Turns)"]
    Dream --> LLM
```

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for a friendly deep dive into every subsystem.

---

## 5-Minute Quickstart

### Prerequisites
- **Python 3.11+**
- A local OpenAI-compatible LLM server running on `http://127.0.0.1:8080/v1` (for example, `llama-server`, `Ollama`, or `vLLM`)
- *(Optional, Linux)* `bubblewrap` (`sudo apt install bubblewrap`) for OS-level shell sandboxing

### 1. Clone and configure

```bash
git clone https://github.com/RealBusinessCat/positronic.git
cd positronic
cp config.example.json config.json
cp .env.example .env
```

*(Optional)* Edit `config.json` or `.env` to point `LLM_BASE_URL` at your model server if it isn't on `http://127.0.0.1:8080/v1`.

### 2. Start chatting from the CLI

```bash
PYTHONPATH=src python3 -m positronic.harness chat
```

Or send a single one-shot prompt:

```bash
PYTHONPATH=src python3 -m positronic.harness ask "Summarize the files in my workspace."
```

### 3. Run the Core API + Minimal Web UI

In terminal 1, start the localhost-only Core API:

```bash
PYTHONPATH=src python3 -m positronic.core_server
```

In terminal 2, launch the pluggable Web UI runner:

```bash
PYTHONPATH=src python3 -m positronic.ui_server \
  --ui-dir ./examples/minimal-webui \
  --bind 127.0.0.1 \
  --port 8095
```

Open `http://127.0.0.1:8095/` in your browser!

On first start the Core API creates a random shared token in `<data dir>/.core-token` (mode `0600`). The UI runner reads the same file, so there is nothing to copy by hand. Data and work folders are created automatically.

### 4. Run the Nightly Dream Cycle manually (dry-run or live)

```bash
python3 dream/dream_cycle.py --dry-run
python3 dream/dream_cycle.py --max-seconds 1800
```

### 5. Run the test suite

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -m unittest discover -s tests -v

# Deterministic golden evals (no model needed)
PYTHONDONTWRITEBYTECODE=1 python3 evals/run_golden_evals.py --deterministic-only
```

---

## Key Configuration Options

Environment variables override `config.json` values so you can keep secrets and host-specific settings out of version control.

| Environment Variable | `config.json` Key | Default | Purpose |
|---|---|---|---|
| `AGENT_CONFIG` | — | `./config.json` | Path to JSON config file (optional; safe defaults apply if absent) |
| `LLM_BASE_URL` | `api_base` | `http://127.0.0.1:8080/v1` | OpenAI-compatible inference server endpoint |
| `AGENT_MODEL` | `model` | `auto` | Model ID, or `auto` to query `GET /v1/models` |
| `AGENT_DATA_DIR` | `data_dir` | `./data` | Persistent memory, sessions, logs, skills, and dream outputs |
| `AGENT_WORK_DIR` | `work_dir` | `./work` | Writable workspace directory for sandboxed tools |
| `AGENT_NAME` | `agent_name` | `Assistant` | Display name used in prompts and dream reflections |
| `AGENT_TIMEZONE` | `timezone` | `UTC` | IANA timezone name for timestamps and dream windows |
| `AGENT_CORE_BIND` | — | `127.0.0.1` | Core API bind address (keep loopback-only!) |
| `AGENT_CORE_PORT` | — | `8098` | Core API TCP port |
| `AGENT_WEB_BIND` | `web_bind` | `127.0.0.1` | Web UI bind address |
| `AGENT_WEB_PORT` | `web_port` | `8095` | Web UI TCP port |

For the complete reference, see [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

---

## Repository Layout

```text
positronic/
├── src/positronic/         # Core runtime package (zero third-party runtime deps)
│   ├── harness.py          # Agent loop, FTS5 memory, sandboxed tools, schema repair
│   ├── core_server.py      # Localhost-only HTTP Core API
│   ├── ui_server.py        # Privilege-dropped pluggable Web UI runner
│   ├── loop_breaker.py     # Deterministic stuck & repetition loop detectors
│   └── memory_index.py     # FTS5/BM25 index across memory, dream, skills, rules
├── dream/                  # Nightly offline reflection & failure replay
│   ├── dream_cycle.py      # Five-pass cycle (memory, critique, failure replay, distill, journal)
│   ├── failure_replay.py   # Worst-turn extractor for targeted self-improvement
│   └── distill_skill.py    # Skill validation and safe skill writing (Pass 4)
├── evals/                  # Golden regression evals (deterministic + optional --live)
├── skills/                 # Example procedural skills (SKILL.md with frontmatter)
├── examples/minimal-webui/ # Minimal working web UI module for ui_server.py
├── examples/active-rules.example.md  # Example active-rules sheet
├── systemd/                # Hardened Linux systemd service & timer templates
├── docs/                   # Architecture, configuration, and skills guides
└── tests/                  # Unit tests (Python stdlib unittest)
```

---

## FAQ & Troubleshooting

**Do I need to install `pip` packages to run Positronic?**  
No! Positronic is intentionally 100% Python 3.11+ standard library at runtime.

**What if my local server runs with `-np 1` (single concurrent slot)?**  
Positronic was built with single-slot (`-np 1`) local servers in mind. The nightly dream cycle uses a PID-aware `flock` lockfile and strict wall-clock budgets, and the Core API tracks in-flight turns with clean cancellation (`/core/cancel`) so a disconnected browser tab doesn't leave your GPU stuck generating into the void.

**I get `bubblewrap (bwrap) not found` when using the shell tool.**  
Install `bubblewrap` via your package manager (`sudo apt install bubblewrap` on Debian/Ubuntu, `sudo dnf install bubblewrap` on Fedora). Positronic refuses to run unsandboxed shell commands silently.

**How do I customize the agent's persona?**  
Create `./data/memory/IDENTITY.md` and `./data/memory/ONBOARDING.md`. Positronic loads them automatically into the system prompt on every turn.

---

## Contributing & Security

- **Contributing:** We welcome issues, docs improvements, and pull requests! Read [`CONTRIBUTING.md`](CONTRIBUTING.md) to get started.
- **Security:** See [`SECURITY.md`](SECURITY.md) for our threat model, OWASP security posture, and how to report vulnerabilities.
- **License:** Licensed under the [Apache License 2.0](LICENSE). See [`NOTICE`](NOTICE).
