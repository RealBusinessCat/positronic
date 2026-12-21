# Authoring & Distilling Procedural Skills

In **Positronic**, a *skill* is a short, reusable how-to playbook stored as Markdown under `<AGENT_DATA_DIR>/skills/<slug>/SKILL.md`.

While append-only memory stores *what happened*, skills store *how to do a recurring task reliably*.

---

## Directory Structure

```text
data/skills/
└── git-clean-commit/
    └── SKILL.md
```

- Each skill lives in its own folder whose name is a lowercase slug matching `^[a-z0-9][a-z0-9-]{0,63}$`.
- Positronic scans `skills/*/SKILL.md` automatically, parses the YAML frontmatter, and injects a compact **Skills Index** (slug + one-line description) into the system prompt.
- When the agent needs the full steps, it calls `read_skill(slug)` on demand—keeping the base prompt small.

---

## Format of `SKILL.md`

```markdown
---
name: git-clean-commit
description: Safely inspect, verify, and commit small changes in a local git repo.
version: 1.0
updated: 2026-12-21
tags: [git, hygiene]
---

# Clean Git Commit Playbook

## When to use
Use this skill after finishing a code or documentation change.

## Procedure
1. Run `git status --short` and `git diff --stat`.
2. Run syntax and unit tests before staging.
3. Stage only intended files and write a clear imperative commit message.

## Pitfalls
- If tests fail, fix the issue before committing.
```

Required frontmatter fields: `name`, `description`, `version`, `updated`. Required sections: `## When to use`, `## Procedure`, `## Pitfalls`. See [`skills/example-skill/SKILL.md`](../skills/example-skill/SKILL.md), [`skills/small-verifiable-steps/SKILL.md`](../skills/small-verifiable-steps/SKILL.md) and [`skills/memory-recall-first/SKILL.md`](../skills/memory-recall-first/SKILL.md) for complete working examples.

The nightly dream cycle (Pass 4) can propose updates to skills and to the active-rules sheet. Proposals are validated before they are written, and previous rules are backed up. See [`dream/README.md`](../dream/README.md).

---

## Guidelines for Great Skills

1. **Keep it focused:** One skill should cover one repeatable workflow (under ~100 lines is ideal).
2. **Write a crisp `description`:** The agent chooses whether to load a skill based on its one-line description in the index.
3. **Include verification steps:** Tell the agent *how to confirm* the workflow succeeded.
4. **Never embed secrets or host-specific credentials:** Skills are plain Markdown loaded directly into prompts.
5. **Promote repeated lessons:** When the nightly dream cycle notices the same troubleshooting pattern across multiple days, distill it into a versioned skill so the agent solves it on the first try next time.
