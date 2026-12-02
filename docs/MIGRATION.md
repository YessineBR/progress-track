# Migration guide

Migration turns any existing progress tracking record into the
progress-track engine's `v:2` state (`cp.json` + `mf.json` + `ev.log` +
backups). It is the answer to *"migrate my progress tracking"*, *"import my
TODO.md"*, *"convert my plan to progress-track"*, *"migrate from my old
system"*, and *"use progress-track with my existing plan"*.

The engine refuses to re-init over an existing state without `--force`, and it
never deletes or renames the original record — the original is only read.

## Two paths

| Path | Command | When |
|------|---------|------|
| **A** | `checkpoint.py migrate --from <file>` | Recommended — direct migration command, has `--dry-run`, `--list-backups`, `--restore`, `--stdin` |
| **B** | `checkpoint.py init --migrate-from <file>` | Backward compatible — init-time migration, no dry-run or restore |

`migrate --from <file>` is the preferred path. `init --migrate-from <file>`
remains for backward compatibility with existing workflows.

## Quick start

```bash
# 1. find candidates
python .agents/skills/progress-track/checkpoint.py migrate --detect --workspace .

# 2. dry-run what would be migrated
python .agents/skills/progress-track/checkpoint.py migrate --from TODO.md --dry-run --workspace .

# 3. actually migrate (after the user confirms)
python .agents/skills/progress-track/checkpoint.py migrate --from TODO.md --workspace .
```

`migrate --detect` returns `{count, candidates: [{path, format, confidence,
preview}]}` — the LLM/user picks which to migrate. `--dry-run` never writes
anything; it shows the same plan the real migration would create.

## Commands

```
checkpoint.py migrate --detect                     # scan workspace → candidates
checkpoint.py migrate --from <file>                # migrate <file>
checkpoint.py migrate --from <file> --dry-run      # preview (no writes)
checkpoint.py migrate --from <file> --to <file>     # write migrated state to <file>
checkpoint.py migrate --from <file> --force         # overwrite existing state
checkpoint.py migrate --list-backups               # list migration backups
checkpoint.py migrate --restore <backup>           # restore original file from backup
checkpoint.py migrate --stdin < structured.json     # migrate custom-format via stdin
checkpoint.py migrate                              # same as --detect
```

### `--detect`

Scans the workspace (root and `docs/`, markdown/text/JSON, plus the known
files: `TODO.md`, `TODO.txt`, `PROGRESS.md`, `PROGRESS.txt`, `PLAN.md`,
`PLAN.txt`, `CHECKPOINTS.md`, `CHECKPOINTS.txt`, `docs/progress.md`,
`docs/plan.md`). Returns candidates sorted by confidence, with a 200-char
preview. `.agent/`, `.git/`, `node_modules/` and similar are excluded.

### `--from <file>`

Parses the file and writes the migrated state. Options:

- `--to <file>` — target `cp.json` path (default: `.agent/cp.json`)
- `--dry-run` — show what would be migrated without writing
- `--force` — overwrite an existing state (the prior state is backed up to
  `.agent/backup/` first)

Returns `{ok, goal, migrated_steps, warnings, next_action, backup}`.

### `--list-backups`

Lists migration backups. Returns `{ok, count, backups: [{original, migrated_at,
backup_path}]}`.

### `--restore <backup>`

Restores the original file content from a backup (no args = closest mirror of
`cp.json` restore — never touches the workspace). Returns
`{ok, restored_path}`. The backup can be a name (e.g. `TODO.md.1765315800`) or a
path.

### `--stdin`

Reads structured JSON from stdin — the preferred path for custom formats:

```bash
python .agents/skills/progress-track/checkpoint.py migrate --stdin --workspace . < structured.json
```

Structured input:

```json
{
  "goal": "Custom format goal",
  "steps": [
    {"id": "s1", "desc": "Do the thing", "status": "done", "evidence": "verified in CI"},
    {"id": "s2", "desc": "Ship it", "status": "pending"}
  ]
}
```

`--stdin` and `--from` are mutually exclusive.

## Supported formats

### 1. Markdown checklists

```markdown
# Project Plan
## Goal
Refactor auth

- [x] Setup project
- [ ] Implement login
- [ ] Write tests
```

Steps from `- [x]`/`- [ ]` lines. Statuses: `done` (with no evidence →
`done_unverified`) / `pending`. Unknown non-checklist lines are ignored.

### 2. Markdown tables

```markdown
| Step | Status | Evidence |
|------|--------|----------|
| Setup | done | files created |
| Implementation | in_progress | src/auth.py modified |
| Testing | pending |  |
```

Columns looked up: `step`/`task`/`description`/`item`/`name`/`checkpoint`;
`status`/`state`/`phase`; `evidence`/`notes`/`note`/`results`/`details`;
`deps`/`dependencies`/`depends`; `rank`/`order`; `effort`/`size`. A separator
row (`---`) is skipped. Unknown columns are ignored.

### 3. JSON plans

```json
{
  "goal": "Refactor auth",
  "steps": [
    {"id": "1", "desc": "Setup", "status": "done"},
    {"id": "2", "desc": "Implement", "status": "pending"}
  ]
}
```

`steps`/`plan`/`checkpoints`/`items`/`checklist` keys are all accepted (also a
top-level list of steps). Per-step fields:

- `id` — string/number (ignored system-wide if missing → generated as `s1`, `s2`, …)
- `desc`/`description`/`title`/`name`/`d` — required (missing = skipped)
- `status`/`s` — see status table below; `done` without evidence → `done_unverified`
- `evidence`/`notes`/`note`/`details` — recorded as completed-entry evidence
- `rank` — integer rank (default: plan order)
- `effort` — 1–5 (default: 3)
- `deps`/`dependencies` — dep step ids (unknown ids are dropped with a warning)
- `v`/`verification`/`check` — a verification spec (dict, or a string treated as a test command)

### 4. Plain text with markers

```
DONE: Setup project
IN PROGRESS: Write tests
TODO: Deploy
```

Markers recognized: `done`/`complete`/`completed`/`finished`, `in progress`/
`wip`/`active`, `pending`/`todo`/`not started`/`queued`/`deferred`, `blocked`,
`on hold`. Unknown markers are ignored.

### 5. Unknown formats (best effort)

Anything else — one checkpoint per non-empty line, all marked `pending`.
A warning is emitted: `"Unknown format, used best-effort parsing"`.

### Status table

| Source value | Migrated to |
|--------------|-------------|
| `done`, `complete`, `completed`, `finished` | `done` (→ `done_unverified` if no evidence) |
| `in progress`, `in-progress`, `in_progress`, `wip`, `active` | `in_progress` |
| `pending`, `todo`, `not started`, `not_started`, `queued`, `deferred` | `pending` |
| `blocked`, `on hold`, `on_hold` | `blocked` |
| `done_unverified` | `done_unverified` |
| anything else | `pending` + warning |

## Normalization

What the engine does after parsing:

- Assigns ids: source ids are kept (duplicates renamed to `<id>-<n>`); missing
  ids get `s1`, `s2`, …
- Statuses normalized per the table above; `done` with no evidence →
  `done_unverified`
- Verification specs: source `v`/`verification`/`check` if valid, else default
  `{type: "artifact", checks: ["exists"]}` (one warning)
- `rank`: source rank if valid int; else plan order
- `effort`: source effort if 1–5; else 3 (invalid → 3 + warning)
- `deps`: source deps, filtered to ids that exist (unknown dropped + warning)
  ; if nothing is inferable → `[]` (one batch warning)
- `origin: "migrated"` on every step (exec-safety requires `--confirm-migrated`)
- Goal: source goal; else **filename** (basename without extension) + warning
- `attempts: 0`, `migrated: true`, `rev: 1`, no wip, no blockers, fresh state

The original file is never edited or deleted. `.agent/backup/<filename>.<timestamp>`
holds a byte-identical copy.

## Warnings

What migrate can report (as a list of strings):

| Warning | Meaning |
|---------|---------|
| `No goal found, using filename as goal` | No goal in the source; basename is used |
| `No verification spec for: … — added default (artifact: exists)` | No `v` spec for some steps |
| `Step(s) … has unknown status '…', set to pending` | Status not in the source vocabulary |
| `Could not infer dependencies, set deps=[]` | No dependency info in the source |
| `Step '…' has unknown dependencies …, set to []` | Deps reference steps not in the source |
| `Step '…' is done with no evidence, marked done_unverified` | Done steps have no evidence (not a hard failure) |
| `Duplicate step id — renamed to '…'` | Two steps shared an id |
| `Step '…' has invalid effort, set to 3` | Effort out of 1–5 |
| `Unknown format, used best-effort parsing` | Fallback parsing kicked in |
| `no declared paths; nothing tracked` | Standard manifest warning (no declared paths) |

## Backups & restore

Every migration copies the source to `.agent/backup/<filename>.<timestamp>` and
writes a manifest (`.agent/backup/migrations.json`) recording
`{backup, original, migrated_at}` per entry. `--list-backups` reads the
manifest plus any orphan backups and returns the same shape; `--restore <backup>`
copies the backup content back to the recorded original path. For stdin
backups (original = `<stdin>`) the content is restored to `<workspace>/stdin.md`.

State written by migrate is atomic (`tmp` + replace). `rev` starts at 1. The
restored state is not packed with `history/` snapshots — history snapshots are
written on migration, like any state creation.

## In `ev.log`

Every migration appends one line, namespace `migration`:

```
[seq][ts] migration migration migration {"from":"<file>","steps":N,"warnings":M}
```

Append-only, redacted on write, monotonically increasing `seq`.
`evidence --step migration` reads these.

## Troubleshooting

- **`already_initialized` refusal.** Existing `.agent/cp.json` + no `--force` →
  refused with the existing state reported. Pass `--force` to overwrite
  (the old state is backed up to `.agent/backup/cp-overwrite-<ts>.json`).
- **`source not found`** — the `--from` path is resolved relative to the
  workspace; absolute paths work too.
- **`no steps found in source`** — the file parsed but had no checkable steps
  (e.g. a file of prose). Not a fatal error; nothing is written.
- **`unknown backup`** — the `--restore` name/path does not exist under
  `.agent/backup/` (or the given path).
- **Lock held** — `migrate` refuses to write under an active lock
  (`lock held by active session`). Use `doctor --force-stale-lock` to break a
  stale one, or wait for the TTL.
- **`no wip in progress`-style errors** — not applicable; migrate does not
  set/clear wip.
- **Dry-run doesn't show `backup`** — dry-run shows the plan; the real
  migration decides the backup name.

## Custom formats

Any format that is not markdown/table/JSON/plain-text: parse it yourself
(Python, shell, whatever), emit structured JSON, and hand it to the engine via
stdin. The engine normalizes it like any other source — ids, statuses,
evidence, rank, effort, deps — and never trusts your file.

```bash
cat my-format.json | checkpoint.py migrate --stdin --workspace .
```

(Small example: a YAML plan converted in-process, a web export without steps,
or a piped snapshot from a different tool.)

## Invariants

- Migration never edits, deletes, or renames the original record.
- Every migration records exactly one `ev.log` entry with `src:migration`.
- Migration does not touch `.agent/ev.log` history (append-only) or the
  `history/` directory beyond a snapshot.
- Migration is idempotent: re-running it without `--force` refuses with
  `already_initialized: true` and leaves the workspace alone.
- Exec-safety applies to migrated steps: `test` specs require
  `--confirm-migrated` (they are `origin: "migrated"`).
