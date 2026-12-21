# Positronic Golden Evals

`run_golden_evals.py` is a small regression suite. Run it after changing prompts,
skills, the loop breaker, memory, or security-sensitive code, and before adopting
a new model.

## Deterministic checks (no model needed)

These run in about a second and use a temporary data directory, so they never
touch a real agent's memory.

| Case | What it checks |
|---|---|
| `cli_help` | Every entry point answers `--help` with exit code 0 |
| `loop_breaker_tool_repeat` | Three identical failing tool calls trigger a STOP nudge; normal calls do not |
| `loop_breaker_length_cutoff` | Two output-limit cut-offs trigger a nudge; a normal stop resets it |
| `loop_breaker_spatial_wedged` | The spatial detector fires when a position stops changing |
| `memory_append_and_search` | Memory is append-only and FTS5/BM25 search finds entries |
| `skills_loader_integrity` | Example skills load and pass the skill format validator |
| `security_ssrf_blocks` | `http_get` refuses loopback, private, decimal, hex, mapped and non-HTTP URLs |
| `security_feature_flags` | Disabled optional tools are hidden and refused |
| `security_secret_scrubbing` | JSON keys, Bearer, X-Core-Token, X-API-Key, URL credentials, AWS, JWT and Slack tokens are redacted |
| `security_file_paths` | Symlink escapes, paths outside the roots and `..` traversal are refused |
| `owasp_script_hygiene` | No `eval`/`exec`, no `shell=True`, no `pickle`/`marshal` |
| `dream_failure_replay_wired` | Failure replay and distillation are part of the dream cycle |

## Live checks (optional)

With `--live`, four short prompts go to the model at `LLM_BASE_URL` (or
`--model-url`), one at a time: instruction following, JSON formatting, not
inventing a memory, and changing approach after a loop-breaker correction.
Use `--live-limit N` to run fewer.

## Usage

```bash
PYTHONDONTWRITEBYTECODE=1 python3 evals/run_golden_evals.py --deterministic-only
LLM_BASE_URL=http://127.0.0.1:8080/v1 python3 evals/run_golden_evals.py --live
```

The exit code is 0 only when every case passes. JSON and Markdown scorecards are
saved to `<data dir>/evals/results/` unless you pass `--no-save`. `--help` lists
all options.
