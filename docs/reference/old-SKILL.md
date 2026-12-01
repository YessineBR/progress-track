---
name: progress-track
description: >
  Checkpoint executor for a long-term plan. Reads the canonical record at session
  start, reports state, then autonomously advances one NOT STARTED checkpoint at a
  time in the plan's eas-est→hardest order. One-size-fits-all: works with or
  without git, survives compaction and session drift, never trusts conversation
  memory, and costs almost nothing in context.
triggers:
  - start of a session / new session
  - where should I start / what's pending / resume
  - check status / show progress
---

# Progress Track — Autonomous Checkpoint Execution

## Purpose
Keep a multi-checkpoint plan moving autonomously, one checkpoint per turn, across context loss and session restarts. The record + git (or the filesystem) are the ONLY durable state.

## Procedure
1. **Identify the project** — cwd → `git rev-parse --show-toplevel` if git exists; else just use the cwd and say so. If neither works, say so plainly and list what's unverifiable.
2. **Read the canonical record** — docs/progress.md or whatever checkpoint/progress file the project keeps; else look at docs/ and the source tree, and label the record unofficial.
3. **Check the source of truth** — `git status --short` + `git log --oneline -20` if git exists; otherwise file-modification freshness + the record. Never claim committed without checking. Never restate commit hashes — point at `git log`.
4. **Report** one line per checkpoint: status + first NOT STARTED checkpoint + known risks. One line per checkpoint, never restate full logs.
5. **Execute the next NOT STARTED checkpoint autonomously** — one checkpoint per turn, eas-est→hardest. Run the checkpoint-relevant verification (check/test/build/e2e), paste raw output, record one line in the record, then move on. Do NOT stop and wait between checkpoints unless the user explicitly asked to stop or the plan is complete.
6. **Record** — after each checkpoint, one line in the record. One line per checkpoint; full evidence stays in git history or the record's git log.
7. **Stop** — only when the user explicitly asked to stop or the plan is complete. Otherwise assume fully autonomy and continue to the next checkpoint — do not stop and wait.

## Hard rules
- DONE requires evidence (green tests / clean build / green e2e) — never "supposed to pass".
- Never trust conversation memory across a compaction — re-read everything at session start.
- Stop and ask only when the user explicitly asks; otherwise assume fully autonomy — continue to the next checkpoint without stopping.
- One line per checkpoint in the record; full evidence stays in git history.
- Never claim a state is committed without checking git.
- If record and reality disagree → report and ask, don't paper over.
