---
name: small-verifiable-steps
description: Break a large task into small steps, and check each step before moving on to the next one.
version: 1.0
updated: 2026-12-21
tags: [planning, verification, workflow]
---

# Small, Verifiable Steps

## When to use

Use this skill when a task has several parts, when an earlier attempt failed, or when you are not sure the result will be correct.

## Procedure

1. **Write down the goal:** In one or two sentences, say what "done" looks like and how you will check it.
2. **Split the work:** List the smallest steps that each produce something you can inspect (a file, a command output, a test result).
3. **Do one step at a time:** Finish and check a step before starting the next one. Keep each tool call small.
4. **Verify with evidence:** Use a command, a test, or a file read to confirm the step worked. Do not assume it worked.
5. **Record progress:** If the job is long, save a short checkpoint (goal, steps done, next step) so the work can be resumed.

## Pitfalls

- If the same action fails twice with the same result, stop repeating it. Change the approach or ask for help.
- If a check fails, go back to the last step that passed instead of piling fixes on top of a broken state.
