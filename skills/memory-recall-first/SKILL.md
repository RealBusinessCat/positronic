---
name: memory-recall-first
description: Search memory before answering questions about earlier work, preferences, or past decisions.
version: 1.0
updated: 2026-12-21
tags: [memory, recall, accuracy]
---

# Memory Recall First

## When to use

Use this skill when someone asks about something from an earlier conversation, a saved preference, or a past decision.

## Procedure

1. **Pick good keywords:** Choose two to four distinctive words from the question (names of files, topics, or tasks).
2. **Search memory:** Call `memory_search` with those keywords and read the most relevant results with `read_file` if the snippet is not enough.
3. **Answer from the record:** Base the answer on what the memory entries actually say, and mention which entry you used.
4. **Say when nothing was found:** If memory has no relevant entry, say so plainly instead of guessing.

## Pitfalls

- If the first search finds nothing, try synonyms or a broader single keyword.
- If results conflict, prefer the newest entry and mention that older entries differ.
