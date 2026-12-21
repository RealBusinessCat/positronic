# Positronic Nightly Dream Cycle

The `dream/` directory contains Positronic's offline reflection pipeline:

- **`dream_cycle.py`** — Runs five sequential reflection passes against your local LLM using the last 24 hours of memories, session transcripts, git commits, the active-rules sheet, and a failure-replay digest:
  1. **Memory distillation** — durable facts and open threads worth remembering.
  2. **Self-critique** — honest review of mistakes, retries, and preventive rules.
  3. **Failure replay** — turns the worst recent turns and loop-breaker triggers into concrete preventive rules.
  4. **Skill distillation** — proposes an updated active-rules sheet (10–25 numbered rules, at most 4,500 characters) and optionally one improved `SKILL.md`. Valid proposals are applied atomically; the previous rules are backed up to `rules-backups/`. Use `--no-apply` to record proposals without changing anything.
  5. **Journal** — reflective narrative and questions for the user.
- **`distill_skill.py`** — Validates skill Markdown (frontmatter `name`, `description`, `version`, `updated`; sections `## When to use`, `## Procedure`, `## Pitfalls`) and writes skills safely.
- **`failure_replay.py`** — Scores recent turns from an optional read-only activity feed and local `loop-breaker.jsonl` events to extract a compact digest of only the worst 3–5 turns.

## Quick Run

```bash
# Preview gathered sources without calling the model
python3 dream/dream_cycle.py --dry-run

# Run a full consolidation pass (respects a 1-hour wall-clock budget)
python3 dream/dream_cycle.py --max-seconds 3600

# Run it but do not apply Pass 4 rule/skill proposals
python3 dream/dream_cycle.py --no-apply

# Inspect the failure replay digest standalone
python3 dream/failure_replay.py --hours 24 --limit 5
```

## Safety Guarantees

- **Serial `-np 1` friendly:** Protected by a PID-aware `fcntl.flock` lockfile so overlapping runs exit cleanly instead of saturating your GPU/CPU.
- **Atomic outputs:** Writes to temp files and swaps via `os.replace`.
- **Secret scrubbing:** Strips common API keys, bearer tokens, and private key headers before sending text to the model.
- **Read-only on inputs:** Never modifies session logs, memory entries, or the activity feed database.
