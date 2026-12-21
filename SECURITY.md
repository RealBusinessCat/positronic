# Security Policy

**Positronic** is designed from the ground up for safe, auditable, local-first execution following **OWASP** secure coding principles.

---

## Threat Model & Security Posture

When an LLM has access to tools, memory, and web content, **all external content and model outputs must be treated as untrusted**. Positronic enforces defense-in-depth at every boundary:

| Layer | Control |
|---|---|
| **Zero third-party runtime deps** | Python 3.11+ stdlib only — eliminates PyPI supply-chain risk at runtime. |
| **Privilege separation** | `core_server.py` binds to `127.0.0.1` by default; `ui_server.py` drops root privileges before loading pluggable UI code. |
| **OS-level shell sandbox** | `shell` commands execute inside `bubblewrap` (`bwrap`) with `--unshare-net`, read-only data mounts, a single writable `work` root, hard timeouts, and destructive-delete blocking. |
| **Path traversal defense** | File tools canonicalize paths via `os.path.realpath` and enforce explicit allowlisted root prefixes. |
| **SSRF protection** | `http_get` blocks loopback (`127.0.0.0/8`, `::1`), RFC1918 private ranges, link-local addresses, and local DNS suffixes (`.local`, `.internal`, `.lan`), and caps response bytes. |
| **Injection prevention** | No `shell=True`, `eval`, or `exec`; all SQLite FTS5 queries use parameterized `?` placeholders; tool calls undergo strict JSON Schema validation prior to dispatch. |
| **Secret hygiene** | Config and credentials stay in local `.env` / `config.json` (gitignored). `dream_cycle.py` and `failure_replay.py` scrub common token/key patterns before prompting. |
| **Append-only audit trail** | Memory entries are never silently deleted or rewritten; tool steps and loop-breaker triggers are logged to JSONL. |

---

## Deployment Recommendations

- **Keep `core_server.py` on `127.0.0.1`.** Never bind the Core API directly to a public interface.
- **Put TLS and authentication in front of the Web UI** if you access it over a LAN or VPN (e.g., reverse proxy with OWASP Secure Headers).
- **Run under a dedicated unprivileged OS user** using the hardened systemd units in [`systemd/`](systemd/README.md).
- **Review skills before enabling them:** `SKILL.md` files are injected into prompts—treat third-party skills like executable code.

---

## Reporting a Vulnerability

If you discover a security vulnerability in Positronic, please **do not** open a public issue with exploit details.

Instead, report it privately via **GitHub Security Advisories** ("Report a vulnerability" on the repository's Security tab). Please include:
- A clear description of the issue and affected component
- Steps to reproduce or a minimal proof of concept
- Suggested remediation, if you have one

We aim to acknowledge reports promptly and coordinate a clean fix and disclosure.
