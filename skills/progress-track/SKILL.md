---
name: progress-track
description: >
  Self-contained checkpoint engine that lets an agent resume multi-step work
  across crashes, session restarts, and context compaction. Git-optional,
  domain-agnostic (coding, design, video editing, copywriting, research),
  self-contained (pure-stdlib engine, no external tools, no network). Use at
  session start, or when the user says resume, status, progress, init, migrate,
  checkpoint, or "where should I start". Never trusts conversation memory.
license: MIT
---

# Progress Track

## Purpose

Keep a multi-checkpoint plan moving autonomously — one checkpoint per turn —
across crashes, session restarts, and context compaction. The canonical record
(`<workspace>/.agent/cp.json`) plus the manifest (`mf.json`) and the evidence log
(`ev.log`) are the ONLY durable state. Conversation memory is never trusted;
every session starts by re-reading the record.

## Engine location & invocation

The engine is bundled next to this file as `checkpoint.py`. After install it
lives at `.agents/skills/progress-track/checkpoint.py` (project) or
`~/.agents/skills/progress-track/checkpoint.py` (global). If that path differs —
symlinks, agent-specific layouts, `--rename` installs — locate `checkpoint.py`
next to this SKILL.md and run it from anywhere with a `--workspace` flag.

Run it with the system Python (or whatever Python 3 the harness has) from the
project root:

    python .agents/skills/progress-track/checkpoint.py load --workspace .
    python .agents/skills/progress-track/checkpoint.py brief --workspace .
    python .agents/skills/progress-track/checkpoint.py check --step c1  --workspace .
    python .agents/skills/progress-track/checkpoint.py approve --step c1 --by <user>  --workspace .
    python .agents/skills/progress-track/checkpoint.py finish --workspace .

Other subcommands: `verify --deep`, `status`, `save --if-rev N`, `next`,
`block`/`unblock`, `track`/`untrack`, `doctor`, `restore`, `diff`, `evidence`,
`begin`/`reconcile`, `--version`. Runtime state lives in `<workspace>/.agent/` —
never in the skill folder. State files: `cp.json` (current state, compact),
`mf.json` (file manifest: size/mtime/hash + mode), `ev.log` (append-only
evidence log), `history/` (last 10 snapshots), `backup/` (migration/corruption
backups), `.gitignore` (git-ignores everything), `env.json` (runtime receipts).

The engine is pure stdlib and deterministic: no git required, no LLM calls, no
external tools. Git is used only as an optional extra evidence source and is
never required. Do NOT restate commit hashes in the record; point at `git log`
when git exists.

Non-negotiable first action of every session:

    python .agents/skills/progress-track/checkpoint.py load --workspace .

Refuse to act on stale state. If load fails or is missing, report it and run
`init`. The engine degrades gracefully but never silently skips the load.

## Init & migration procedure

Idempotent; never blocks when a safe default exists.

1. **Run `init` with no args** → detection report. It is idempotent and returns
   `already_initialized: true` (with the loaded state) if `cp.json` exists.
2. **Already initialized** → report one line per checkpoint and RESUME. Do NOT
   re-init.
3. **PATH A — old progress record exists**:
   a. Read it fully.
   b. Extract every checkpoint (id/desc, status, evidence, ordering).
   c. Map to the new schema. For old DONE entries, locate or reconstruct
      evidence; if unverifiable, keep `done` but add a warning or mark
      `done_unverified`. NEVER silently upgrade or paper over.
   d. Infer a `v` spec for each remaining checkpoint from the domain; if
      ambiguous AND the user is present, ask ONE concise question; else choose
      the safest default and record the assumption in `sp`.
   e. `init(goal, plan, policy, migrate_from=<old path>)`.
   f. Report: N migrated, M verified, K unverifiable, next NOT STARTED. Keep
      the old record intact.
4. **PATH B — no record but git exists**: derive a candidate plan from
   `git log` + docs + TODO/FIXME; label it UNOFFICIAL; present it if the user
   is present, else proceed per policy.auto. Never claim committed without
   checking git.
5. **PATH C — nothing exists**: bootstrap from filesystem + task description.
   If the user is present, ask at most 3 minimal questions (goal? checkpoints
   or derive? how to verify each?). If absent, derive the plan, mark it
   UNOFFICIAL, capture the baseline manifest, and proceed. Never block.
6. **PATH D — `cp.json` exists**: validate, report, resume (normal
   compaction/restart path).
7. **After any path**: baseline manifest is captured, the first `ev.log` entry
   is written, and a history snapshot is taken. Report READY + first NOT
   STARTED checkpoint.

Non-interactive rule: when `policy.auto` is true and a safe default exists, never
stop to wait; record assumptions in `sp` and unverifiable claims in warnings.

## Session loop

1. **Load FIRST** — before any other action.
2. Read state; understand goal/plan/current step/warnings.
3. **Unresolvable record/reality mismatch → report and ask** (per
   `policy.stop_on`).
4. **WIP loop** (one step at a time): `begin` (records `wip`) → `check` (runs
   the `v` spec; `test` rides `--allow-exec` + policy; `approval` returns
   `passed:false` and waits) → `finish`. A crashed agent mid-step loses only
   the wip, never the record; `reconcile` re-asserts intent without losing
   the step. Finish marks `done` and clears `wip`.
5. Execute the next NOT STARTED checkpoint, easiest→hardest, ONE per turn.
6. Save with evidence — **DONE is rejected without it**. A step marked `done`
   with only agent evidence is downgraded to `done_unverified` + warning; an
   approval step needs a `src:user` attestation (approve command) to stay `done`.
   Never silently kept.
7. Continue per `policy.auto`; stop only on `policy.stop_on`.

One line per checkpoint in the record; full evidence stays in `ev.log` (and in
git history when git exists).

## Hard rules

- **Evidence before DONE.** Only `src:engine` (check/verify) or `src:user`
  (approve) evidence keeps a step `done`; agent-only evidence downgrades to
  `done_unverified`. Never "supposed to pass".
- **Never trust conversation memory** across a compaction — re-read everything at
  session start. The record is the state, not the transcript.
- **One line per checkpoint in the record.** Full evidence stays in `ev.log`
  and git history.
- **Never claim committed without checking git** — run `git log` /
  `git status`, not a memory of past commits.
- **Record/reality mismatch → report and ask**, don't paper over.
- **Atomic, crash-safe.** State writes are atomic (tmp + replace); a crash
  mid-write never corrupts the record.
- **Minimal context (<500 tokens).** Load is the only thing you need to resume;
  restate nothing that `status` or `load` already reports.
- **Exec safety.** `test` specs run only with `--allow-exec` + policy
  `allow_exec`; defaults to not permitted. `approve` never self-approves.
- **State conflicts.** `save --if-rev N` refuses to write on a stale `N`.
- **Big reads don't bloat context.** Use `brief` (~120 tokens) or `load`
  (~400) by default; `load --full` only when you need everything.
- **Domain-agnostic.** The engine never depends on project tools; the `v` spec
  describes the check, the agent performs it.
- **Git-optional.** Works with or without git; git is extra evidence, never a
  requirement.
- **Self-contained.** No network, no third-party deps, no external tools, no
  LLM calls in the engine.

## Domain examples

Each `v` spec below is what the agent must verify before marking done.

- **coding** — `{"type":"test","cmd":"pytest tests/auth","expect":"exit 0"}` —
  evidence: `{"step_id":"c1","type":"test","data":{"cmd":"pytest tests/auth","exit":0,"output":"14 passed"}}`
- **design** — `{"type":"artifact","paths":["logo.png"],"checks":["exists","min_width>=1024"]}` —
  evidence: `{"step_id":"c2","type":"artifact","data":{"path":"logo.png","size":245678,"hash":"a1b2c3d4e5f6g7h8"}}`
- **video** — `{"type":"artifact","paths":["intro.mp4"],"checks":["exists","duration>=10"]}` —
  evidence: `{"step_id":"c3","type":"artifact","data":{"path":"intro.mp4","size":1234567}}`
- **writing** — `{"type":"artifact","paths":["copy.md"],"checks":["exists","wordcount>=300"]}` —
  evidence: `{"step_id":"c4","type":"artifact","data":{"path":"copy.md","size":9876}}`

Approval gates: `{"type":"approval","by":"user"}` — evidence is the user's
response; do not mark any other work done until it arrives.

## Stop conditions

Stop and report only when `policy.stop_on` applies: `user_stop`,
`plan_complete`, `unresolvable_mismatch`, or `verification_failure`. Otherwise
assume full autonomy and move to the next checkpoint — never wait between
checkpoints.
