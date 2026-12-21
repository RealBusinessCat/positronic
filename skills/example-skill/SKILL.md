---
name: git-clean-commit
description: Safely inspect, verify, and commit small changes in a local git repository without leaving stray debug files behind.
version: 1.0
updated: 2026-12-21
tags: [git, hygiene, workflow]
---

# Clean Git Commit Playbook

## When to use

Use this skill whenever you finish a code or documentation change and need to make a clean, reviewable commit.

## Procedure

1. **Inspect status first:** Run `git status --short` and `git diff --stat` to make sure only intentional files are modified.
2. **Check for accidental artifacts:** Confirm no temporary logs, `.env` files, SQLite databases, or compiled caches are staged.
3. **Run fast verification:** Run syntax checks (`python3 -m py_compile`) and the unit test suite (`python3 -m unittest discover -s tests -v`) before committing.
4. **Stage selectively:** Prefer `git add <file1> <file2>` over blind `git add -A` so unrelated edits never sneak into the commit.
5. **Write a clear commit message:** Summarize *what* changed and *why* in the imperative mood (e.g., `Add retry backoff to local LLM client`).

## Pitfalls

- If tests fail after staging, fix the issue first—never bypass verification.
- If you accidentally staged an unrelated file, run `git restore --staged <file>`.
