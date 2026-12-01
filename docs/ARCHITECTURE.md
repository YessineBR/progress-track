# Architecture

One file, pure stdlib, no network, no third-party dependencies:
`skills/progress-track/checkpoint.py`. It is the source of truth for long-term
plan state and travels inside the skill bundle.

## State layout (per project workspace)

```
<workspace>/
  .agent/
    cp.json      # current checkpoint state (compact, atomic write)
    mf.json      # file manifest: path -> { s: size, m: mtime, h: hash16 }
    ev.log       # append-only evidence log, line-referenced
    history/     # last 10 atomic snapshots (oldest pruned)
    backup/      # migration / corruption backups
```

`.agent/` is git-ignored; real projects keep their state out of the repo.

## The four operations

- **init** — detect → report → write template or write cp.json (goal+plan) →
  capture baseline manifest → write first `ev.log` entry → snapshot history.
  Idempotent: a second `init` with no flags returns `already_initialized: true`.
- **load** — read + validate cp.json, validate the manifest (size+mtime first,
  re-hash only when they differ), never silently fix. Corrupted `cp.json` →
  fresh template + preserved backup. Never raises. O(1), <500 tokens.
- **save** — merge goal/plan/current_step/scratchpad/summary, append NEW
  completions (never duplicates), validate the anti-hallucination gate, append
  evidence to `ev.log`, atomic-write cp.json + mf.json, snapshot history.
  O(changed_files).
- **verify** — self-contained file ground-truth: existence, size, mtime, hash16
  and matches-manifest, for each path (or all tracked). Optional git HEAD
  (never required). Deterministic, no LLM, no external tools.

## Anti-hallucination gate

A plan item with status `done` and no corresponding evidence is downgraded to
`in_progress` and named in the warnings. Never kept `done` silently.

## Manifest

- `s` size, `m` mtime (epoch seconds), `h` SHA-256 truncated to 16 hex chars.
- Unchanged files reuse the stored hash; only changed/added files are re-hashed.
- Missing files keep their entry with the original values so the warning
  (`Missing: x`) persists across saves — never silently dropped.
- Deleted-and-recreated files are detected by size+mtime, not by whether a hash
  was stored.

## Why it survives compaction

The record is the only state. A conversation can be compacted to nothing; a
fresh session can re-read `.agent/` and continue from the exact state — the state
is a single compact file plus a few small side files, loaded in O(1) with a
fresh `load()`. No state lives in the transcript, in history or in the skill
folder. Crash mid-write never corrupts: state writes go through `.tmp` +
`os.replace`, and history is snapshotted the same way.

## CLI contract

```
python checkpoint.py init   [--goal G] [--plan-file F] [--policy-file F]
                           [--migrate-from PATH] [--force] [--workspace DIR]
python checkpoint.py load   [--workspace DIR]
python checkpoint.py save   --input F|-   [--workspace DIR]
python checkpoint.py verify [--paths P [P ...]] [--workspace DIR]
python checkpoint.py status [--workspace DIR]
```

All commands print compact JSON to stdout except `status` (one line per
checkpoint). Exit 0 on success; nonzero on rejection or error. `init` and
`save` accept JSON via `--input`/`--plan-file` or stdin (`-`). Runtime state
lives in `<workspace>/.agent/`, never in the skill folder.

## Hard rules the engine enforces

1. Evidence before DONE (the gate).
2. Crash-safe atomic state (tmp + replace, crash never corrupts).
3. O(1) load, O(changed_files) save, O(paths) verify.
4. No fixed git requirement; git output is optional extra evidence.
5. Re-read everything at the start of every session — never trust conversation
   memory.

## Evidence log format

```
[1701234560] c1 test {"cmd":"pytest tests/auth","exit":0,"output":"14 passed"}
[1701234567] c2 artifact {"path":"logo.png","size":245678,"hash":"a1b2c3d4e5f6g7h8"}
```

Line-numbered, append-only. `c` entries in `cp.json` carry
`l: "ev.log:A-B"` (or `ev.log:N`) covering that step's lines.

## Git (optional)

When git is present and the workspace is inside a work tree:
- `init` and `verify` may include the current HEAD as extra evidence
- `load` reports whether git is *available*, never claims it without checking
The engine never requires git.
