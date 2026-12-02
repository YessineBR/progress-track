# Migration (legacy, init-time path)

One of the three paths — A, B or C — depending on what exists. See the
"Init & migration procedure" in `skills/progress-track/SKILL.md` for the full
protocol; this document covers what the engine does and what gets backed up.

**Preferred path:** the dedicated `migrate` command (`checkpoint.py migrate --from <file>`).
See `docs/MIGRATION.md` for the detailed guide — this page is kept for
backward compatibility with workflows that used `init --migrate-from`.

## PATH A — a record already exists

Example old records: `docs/progress.md`, `PROGRESS.md`, `TODO.md`,
`CHECKPOINTS.md`, or `docs/*.md` with checkpoint/progress tables.

```bash
# 1. detect (no args; the engine never re-inits without --force)
python .agents/skills/progress-track/checkpoint.py init --workspace .

# 2. read the old record fully and map every checkpoint:
#    - id/desc, status, evidence, ordering
#    - old DONE entries: locate/reconstruct evidence; if unverifiable,
#      keep `done` + add a warning or mark `done_unverified`. Never silently
#      upgrade.
#    - for the remaining checkpoints, infer a `v` spec from the domain
#      (test / artifact / approval); if ambiguous AND you're talking to the
#      user, ask ONE question; otherwise choose the safest default and record
#      the assumption in the scratchpad (`sp`).

# 3. migrate
python .agents/skills/progress-track/checkpoint.py init \
  --goal "<goal>" --plan-file plan.json \
  --migrate-from docs/progress.md --workspace .

# 4. report: N migrated, M verified, K unverifiable, next NOT STARTED
#    (old record stays intact)
```

`migrate_from` copies the old record into `.agent/backup/<name>.<timestamp>` and
keeps the original in place. The original is never edited, deleted, or renamed.

The engine also auto-migrates old `v:1` state files to `v:2` on first load —
the original is copied to `.agent/backup/cp-v1-<timestamp>.json` and the plan
keeps its order (new `rank` defaults to plan order, `effort: 3`, `deps: []`,
and `attempts: 0`). Completed entries are preserved byte-for-byte except for
the added `src: "agent"` default. `rev` starts at 1 after migration.

## PATH B — no record, but git exists

```bash
# derive a candidate plan from git log + docs + TODO/FIXME
# label the plan UNOFFICIAL; present it if the user is present
python .agents/skills/progress-track/checkpoint.py init --workspace .
python .agents/skills/progress-track/checkpoint.py save --input plan.json --workspace .
```

Never claim committed without checking git — run `git log` / `git status`.

## PATH C — nothing exists

```bash
# bootstrap from the filesystem + task description
python .agents/skills/progress-track/checkpoint.py init --workspace .
python .agents/skills/progress-track/checkpoint.py init --goal "<goal>" --plan-file plan.json --workspace .
```

If the user is present, ask at most 3 minimal questions (goal? checkpoints or
derive? how to verify each?). If absent, derive, mark UNOFFICIAL, and proceed.
Never block.

## What gets backed up

- `.agent/backup/` — copies of migrate-from records and corrupted `cp.json`
- `.agent/history/` — the last 10 atomic snapshots (last wins, oldest pruned)
- `.agent/mf.json` + `.agent/cp.json` — current state; both are written
  atomically (tmp + replace) and never corrupt on crash mid-write
- `.agent/ev.log` — append-only, line-referenced evidence log

## What is never touched

- The old record itself (only read, never modified)
- The skill folder (`.agents/skills/progress-track/`) — runtime state lives in
  the project workspace, never in the engine
