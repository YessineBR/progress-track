# Architecture

Modular package, pure stdlib, no network, no third-party dependencies:
`skills/progress-track/progress_track/` (the engine) with `checkpoint.py` as its
thin CLI entry point. The engine is the source of truth for long-term plan
state and travels inside the skill bundle.

## State layout (per project workspace)

```
<workspace>/
  .agent/
    cp.json      # current checkpoint state (compact, atomic write) — v2 schema
    mf.json      # file manifest: path -> { s: size, m: mtime, h: full sha256,
                 #                         mns: mtime_ns, mode: full|sampled|legacy }
    ev.log       # append-only evidence log, line-referenced (ev:N refs)
    history/     # last 10 atomic snapshots (oldest pruned) — stores cp + mf + rev/schema/ev_seq/ev_hash/timestamp
    backup/      # migration / corruption / current-state backups (incl. v1 -> v2)
    env.json     # runtime receipts (resolved interpreter + engine path, platform, ts)
    lock/        # mkdir-based advisory lock (owner id, pid, command, started_at, heartbeat_at)
    .gitignore   # contains "*" — everything git-ignored
```

`.agent/` is git-ignored; real projects keep their state out of the repo.

## The four operations

- **init** — detect → report → write template or write cp.json (goal+plan) →
  capture baseline manifest → write first `ev.log` entry → snapshot history.
  Idempotent: a second `init` with no flags returns `already_initialized: true`.
- **brief** — compact ~120-token snapshot for the next turn (goal, current step,
  counts, next, blocked, wip, manifest warnings). Does NOT carry plan detail.
- **load** — read + validate cp.json, validate the manifest (size+mtime first,
  re-hash only when they differ), never silently fix. Corrupted `cp.json` →
  fresh template + preserved backup. Never raises. O(1), <4000 chars by default;
  `--full` lifts the cap. `ev:N`-style refs are attached to completed entries.
- **save** — merge goal/plan/current_step/scratchpad/summary, append NEW
  completions (never duplicates), enforce the anti-hallucination gate, append
  evidence to `ev.log`, run quality gates at plan completion, atomic-write
  cp.json + mf.json, snapshot history. `--if-rev N` is a CAS guard; mismatch
  returns `{"ok":false,"err":"conflict"}`. O(changed_files).
- **verify** — self-contained file ground-truth: existence, size, mtime, full
  sha256 (down to sampled for big files; `--deep` forces full), and
  matches-manifest, for each path (or all tracked). Optional git HEAD
  (never required). Deterministic, no LLM, no external tools.
- **check** — runs a single step's `v` spec: `test` (exit code), `artifact`
  (exists/contains/width/height/duration/wordcount/size/hash_equals/newer_than
  plus new `min_width>=` style checks), `approval` (pending). Writes
  `src:engine` evidence and returns the `ev:N` ref.
- **approve** — records a `src:user` evidence attestation for an approval step
  (only the agent/user can attest; agent never self-approves).
- **begin / reconcile / finish** — wip lifecycle: begin records `wip`,
  reconcile re-asserts intent without losing the step, finish marks the step
  `done` and clears `wip` (runs quality gates at plan completion).
- **next** — returns the next eligible pending step (deps met), ordered by
  rank then effort (1=highest).
- **block / unblock** — mark/clear a step blocked with a reason.
- **track / untrack** — explicitly track paths (shape the manifest's scoped
  mode; untracked paths still get walked on the first manifest write).
- **doctor** — validate + (optionally) repair: plan validation, manifest drift,
  wip sanity, stale lock detection, hash-chain verification, git warning. `--repair`
  normalizes statuses and rewrites cp.json. `--force-stale-lock` explicitly breaks an
  ambiguous lock (missing/corrupt lock.json). `--all` broadens the audit to the full
  workspace walk (not scoped). Prunes nothing on read.
- **restore** — roll `cp.json` forward to a snapshot's record: `--to <id>` exact id,
  `--at <timestamp>` fuzzy (requires `--confirm`), or no args = latest snapshot.
  Backs up the current state, never touches workspace files, prefers the paired mf
  from the snapshot and falls back to a scoped rebuild with a warning, creates a
  NEW forward rev (`max(current_rev, snapshot_rev) + 1`), preserves the evidence log
  append-only, validates evidence refs and runs doctor-style validation after restore.
  `--if-rev N` CAS guard.
- **history** — read-only listing of snapshots (`history list`): name, ts, rev,
  schema, ev_seq, ev_hash, has_mf, plan_count. `--limit N`.
- **diff** — compare current state vs a snapshot (defaults: earliest snapshot):
  status/completed diffs.
- **evidence** — read evidence lines (with `--seq`, `--step`, `--src`, `--limit`).
- **status** — one line per checkpoint (plain text, not JSON).

## Anti-hallucination gate

A plan item with status `done` needs corresponding `src:engine` evidence
(test/artifact check or a passing test/command) or `src:user` evidence (for
approval steps). Agent-only evidence downgrades to `done_unverified` and is
named in the warnings; `strict_evidence` refuses the save instead. Never kept
`done` silently.

## Manifest

- `s` size, `m` mtime (epoch seconds), `mns` mtime (ns), `h` full 64-hex
  SHA-256 (or truncated 16 for legacy entries, flagged `mode: legacy`), plus
  `mode` (`full` / `sampled` / `legacy`).
- Unchanged files reuse the stored hash; only changed/added files are re-hashed.
- Files above `policy.big_file_mb` (default 32 MB) are sampled (size + first
  1 MB + last 1 MB), then flagged `mode: sampled`; `verify --deep` forces full.
- Missing files keep their entry with the original values so the warning
  (`Missing: x`) persists across saves — never silently dropped.
- Scoped manifest by default: union of `v.paths` + `wip.paths` + `tracked`.
  No silent fallback to full walk — if scoped has no declared paths, the manifest
  is empty and the caller is warned. `manifest: "all"` walks every file.
- Deleted-and-recreated files are detected by size+mtime, not by whether a hash
  was stored.

## Locks & CAS

All mutating commands (`init`, `save`, `begin`, `check`, `finish`, `approve`,
`block`/`unblock`, `track`/`untrack`, `reconcile`, `doctor --repair`, `restore`) run
under a portable lock (`.agent/lock/`). Concurrent writers either proceed or see a
`lock held by active session` error; no process-kill is ever used. Lock TTL defaults
to `max(900, exec_timeout + 120)` — long `check`s/quality gates can hold the lock
safely — and is always at least `exec_timeout + 120`. Stale locks are broken only
when clearly stale; ambiguous locks (missing/corrupt lock.json) are left to
`doctor --force-stale-lock`. Every mutating command supports `--if-rev N` for CAS
(conflict on stale `N`).

## Why it survives compaction

The record is the only state. A conversation can be compacted to nothing; a
fresh session can re-read `.agent/` and continue from the exact state — the state
is a single compact file plus a few small side files, loaded in O(1) with a
fresh `load()`. No state lives in the transcript, in history or in the skill
folder. Crash mid-write never corrupts: state writes go through `.tmp` +
`os.replace`, and history is snapshotted the same way.

## CLI contract

```
python checkpoint.py init    [--goal G] [--plan-file F] [--policy-file F] [--migrate-from PATH]
                            [--force] [--allow-exec] [--workspace DIR]
python checkpoint.py brief   [--workspace DIR]
python checkpoint.py load    [--full] [--workspace DIR]
python checkpoint.py save    --input F|- [--if-rev N] [--allow-exec] [--confirm-migrated] [--workspace DIR]
python checkpoint.py verify  [--paths P [P ...]] [--deep] [--all] [--workspace DIR]
python checkpoint.py status  [--workspace DIR]
python checkpoint.py check   --step ID [--allow-exec] [--confirm-migrated] [--workspace DIR]
python checkpoint.py approve --step ID --by NAME [--note "..."] [--if-rev N] [--workspace DIR]
python checkpoint.py begin   [--step ID] [--intent "..."] [--paths P ...] [--if-rev N] [--workspace DIR]
python checkpoint.py reconcile [--step ID] [--intent "..."] [--workspace DIR]
python checkpoint.py finish  [--step ID] [--notes "..."] [--allow-exec] [--confirm-migrated] [--if-rev N] [--touched-paths P ...] [--workspace DIR]
python checkpoint.py next    [--workspace DIR]
python checkpoint.py block   --step ID --reason "..." [--if-rev N] [--workspace DIR]
python checkpoint.py unblock --step ID [--if-rev N] [--workspace DIR]
python checkpoint.py track   --paths P ... [--if-rev N] [--workspace DIR]
python checkpoint.py untrack --paths P ... [--if-rev N] [--workspace DIR]
python checkpoint.py doctor  [--repair] [--force-stale-lock] [--all] [--workspace DIR]
python checkpoint.py restore [--to IDENTIFIER|TIMESTAMP] [--at TIMESTAMP] [--confirm] [--if-rev N] [--workspace DIR]
python checkpoint.py history list [--limit N] [--workspace DIR]
python checkpoint.py diff    [--from A] [--to B] [--workspace DIR]
python checkpoint.py evidence [--seq N] [--step ID] [--src SRC] [--limit N] [--workspace DIR]
python checkpoint.py install-rules [--harness opencode|claude|cursor] [--global] [--workspace DIR]
python checkpoint.py --version
```

All commands print compact JSON to stdout except `status` (one line per
checkpoint). Exit 0 on success; nonzero on rejection or error. `init` and
`save` accept JSON via `--input`/`--plan-file` or stdin (`-`). Runtime state
lives in `<workspace>/.agent/`, never in the skill folder.

`install-rules` is the one exception to the .agent/-only write rule: it appends
a marker block to the harness's always-on file (`AGENTS.md` / `CLAUDE.md` /
`.cursorrules`, or their global equivalents) and backs it up first. It touches
only the target file — nothing under `<workspace>/.agent/` is created or modified.
See `docs/ACTIVATION.md` for the three activation levels.

## Exec safety

`test` specs and quality gates run only when BOTH policy `allow_exec` is true
AND the CLI passes `--allow-exec`. No `shell=True`; cwd = workspace; timeout
default 300s. Migrated steps (`origin: "migrated"`) require `--confirm-migrated`
before running.

## Token tiers

`brief` is the default-turn context (~120 tokens: goal, cs, next, blocked,
counts, rev, wip, warnings). `load` adds active step + plan + last 3 completed
+ more-count (~400 tokens), capped at `policy.max_context_chars` (default 2000).
`--full` lifts the cap. Completed summaries are dropped oldest-first to keep
outputs inside the cap.

## Hard rules the engine enforces

1. Evidence before DONE (the gate).
2. Crash-safe atomic state (tmp + replace, crash never corrupts).
3. O(1) load, O(changed_files) save, O(paths) verify.
4. No fixed git requirement; git output is optional extra evidence.
5. Re-read everything at the start of every session — never trust conversation
   memory.
6. `rev` increments every successful save; `--if-rev` is CAS (conflict on
   mismatch).
7. `wip` survives a crash and is surfaced in `load`/`next`/`brief`; `finish`
   clears it.
8. Only `src:engine` or `src:user` evidence keeps a step `done`; agent-only
   evidence downgrades to `done_unverified`.

## Evidence log format

```
[1][1701234560] c1 test engine {"cmd":"pytest tests/auth","exit":0,"output":"14 passed"}
[2][1701234567] c2 artifact engine {"path":"logo.png","size":245678}
```

`[seq][ts] step type src {json}` — append-only, single-line JSON, redacted on
write (secrets like `sk-…`, `ghp_…`, `AKIA…`, bearer tokens, passwords, API
keys). When `policy.hash_chain` is true, every evidence line stores
`chain: {prev: full-64hex, hash: full-64hex}` — `hash = sha256(prev_hash +
canonical_entry_bytes)` (canonical = sorted JSON of `{seq, ts, step, type, src,
data}` excluding `chain`). `prev` is the previous line's stored `hash`, or
`GENESIS` (`sha256(b"GENESIS")`) for the first line. `doctor` verifies the chain by
recomputation; tampering with payload, seq, src, or the prev link fails doctor.
`c` entries in `cp.json` carry
`l: "ev:A-B"` (older `ev.log:A-B` also resolves) covering that step's lines.
`src` is `engine` / `agent` / `user`; only `engine` and `user` keep a step
`done` without downgrade.

## Git (optional)

When git is present and the workspace is inside a work tree:
- `init` and `verify` may include the current HEAD as extra evidence
- `load` reports whether git is *available*, never claims it without checking
The engine never requires git.
