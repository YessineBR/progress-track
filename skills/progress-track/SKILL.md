---
name: progress-track
description: >
  Self-contained checkpoint engine that lets an agent resume multi-step work
  across crashes, session restarts, and context compaction. Git-optional,
  domain-agnostic (coding, design, video editing, copywriting, research),
  self-contained (pure-stdlib engine, no external tools, no network). Use at
  session start, or when the user says resume, status, progress, init, migrate,
  migrate my progress tracking, convert my plan, or "where should I start".
  Never trusts conversation memory.
license: MIT
metadata:
  author: YessineBR
---

# Progress Track

## Purpose

Keep a multi-checkpoint plan moving autonomously — one checkpoint per turn — across crashes, session restarts, and context compaction. The canonical record
(`<workspace>/.agent/cp.json`) plus the manifest (`mf.json`) and the evidence log (`ev.log`)
are the ONLY durable state. Conversation memory is never trusted; every session starts by re-reading the record.

## Activation

A skill cannot force itself to be read. It must be **wired** into the harness:

- **Description match** — probabilistic, free, not load-bearing alone.
- **Always-on rule** — install the marker block inside `AGENTS.md` / `CLAUDE.md` / `.cursorrules` (`checkpoint.py install-rules [--harness opencode|claude|cursor] [--global]`). Strong, survives compaction.
- **Harness hook** — deterministic, requires integration (e.g. `examples/opencode-plugin/`).

See `docs/ACTIVATION.md`. Do not assume the skill is active from a description alone — first action every session is `load`/`brief`.

## Engine location & invocation

The engine is bundled next to this file as `checkpoint.py`. After install it lives at
`.agents/skills/progress-track/checkpoint.py` (project) or `~/.agents/skills/progress-track/checkpoint.py` (global).
If that path differs — symlinks, agent-specific layouts, `--rename` installs — locate `checkpoint.py` next to this SKILL.md and run it anywhere with a `--workspace` flag:

```bash
python .agents/skills/progress-track/checkpoint.py --version
python .agents/skills/progress-track/checkpoint.py load --workspace .
```

Runtime state lives in `<workspace>/.agent/`, never in the skill folder.

## Session loop

1. **Load first** — every session, before any other action. If load fails or is missing, report it and run `init`. Do not act on stale state.
2. **Brief after compaction** — use `brief` (~120 tokens) to resume after context loss; `load` fills in the details, `load --full` only when needed.
3. **Next** step: `next` returns the next eligible checkpoint (clean `done` required by default; `done_unverified` does **not** satisfy deps unless `policy.allow_unverified_deps` is true).
4. **Begin with paths when possible** — `begin --step <id> --paths <p>` for artifact steps; an artifact step with no paths gets the warning `unscoped_step`.
5. **Check, then finish** — `check --step <id>` verifies the `v` spec; `finish --step <id>` marks the step done. **Check/finish before DONE.**
6. **Evidence before DONE** — only `src:engine` (check/verify) or `src:user` (approve) evidence keeps a step `done`. Agent-only evidence downgrades to `done_unverified` (not clean DONE). Never silently kept.
7. **Approval** — `check` returns `passed: false` and waits; do not mark work done until the user responds.
8. **One checkpoint per turn**; stop only on `policy.stop_on`.

## Workflow order

```
load → brief → next → begin (paths) → check → finish → save
```

Never skip the gate. A step marked `done` with only agent evidence is downgraded to `done_unverified`.

## Migration protocol

When the user asks to migrate from any existing progress tracking system —
- "migrate my progress tracking"
- "import my TODO.md"
- "convert my plan to progress-track"
- "migrate from my old system"
- "use progress-track with my existing plan"

the protocol is:

1. Run: `checkpoint.py migrate --detect`
2. Present candidates to the user — for each candidate the engine returns
   `{path, format, confidence, preview}`:
   > "Found 3 potential progress tracking files:
   >  - TODO.md (markdown checklist, confidence 0.9)
   >  - docs/progress.md (markdown table, confidence 0.9)
   >  - plan.json (JSON plan, confidence 0.95)
   >  Which should I migrate?"
3. The user selects which to migrate.
4. Run: `checkpoint.py migrate --from <file> --dry-run`
5. Show the user what would be migrated — goal, steps, and warnings — then wait for confirmation.
6. Run: `checkpoint.py migrate --from <file>`
7. Report results and warnings (`migrated_steps`, `warnings`, `backup`) and continue with the normal protocol.

Supported source formats — markdown checklists (`- [x] …`), markdown tables
(step + status + evidence columns), JSON plans (`{goal, steps: [{id, desc, status, …}]}`),
plain-text markers (`DONE: …` / `IN PROGRESS: …` / `TODO: …`), and anything else
via best-effort parsing (one checkpoint per line, marked `pending`).

Custom formats: parse the file yourself, emit structured JSON, and hand it to
the engine — `checkpoint.py migrate --stdin < structured.json`.

**Backward compatible.** `init --migrate-from <file>` remains the older,
init-time path; `migrate --from <file>` is the dedicated migration command and
is preferred when the user asks to migrate. `--dry-run` never writes; it shows
goal, steps, and warnings. `--force` overwrites an existing state (the prior
state is backed up to `.agent/backup/` first); otherwise migrate refuses and
reports the existing state.

Hard rules:

- Migrations are `origin: "migrated"` — exec-safety requires `--confirm-migrated`.
- `--to <file>` writes the migrated state to `<file>` (default: `.agent/cp.json`).
- `--list-backups` lists backups; `--restore <backup>` restores the original
  file content from a backup.

## Approval honesty

- **Do not self-approve.** `approve` records a `src:user` attestation and only the agent recording the user's own response can attest.
- Agents must **obtain explicit user confirmation** before `approve` — never approve on your own behalf.
- Harness/user attestation is a **trust boundary**, not engine proof: the engine records who attested, not whether they were right.
- The engine does not know who the "user" is; harness-supplied attestation is evidence of intent, not verification.

## Verify semantics

- Default: scoped paths only (declared `v.paths` + `wip.paths` + `tracked`). Does not walk the workspace.
- `--all`: explicit workspace walk (size/hash for every non-ignored file) — no silent fallback.
- `--deep`: full SHA-256 for the selected set, never sampled — cheaper correct answer than hoping size/mtime still match.
- `--all --deep`: full hash of the workspace walk, not just tracked files.

## done_unverified is not clean DONE

- Steps are `done` only with `src:engine` or `src:user` evidence.
- `done_unverified` appears when a step is done without evidence; it does **not** count toward plan completion or satisfy deps by default.
- `policy.allow_unverified_deps` opts in to unverified deps.
- Completed entries without engine/user evidence, and migrated old DONE claims with no evidence, become `done_unverified`.
- Plan completion requires all steps clean `done`; anything else reports `complete_unverified`.

## Locks & CAS

- All mutating commands run under the portable lock. Evidence seqs stay monotonic.
- `--if-rev N` on begin/finish/approve/block/unblock/track/untrack/restore: refuse on stale `N` (`{"ok":false,"err":"conflict","current_rev":...,"your_rev":...}`).
- `save --if-rev N` — same contract. Never write on a stale read.
- Lock TTL is `max(900, exec_timeout + 120)`; stale locks older than the TTL are broken.

## State & backups

State files under `<workspace>/.agent/` (never in the skill folder):

```
cp.json       # current state (compact)
mf.json       # tracked manifest (scoped; type/exists/mtime_ns/size/hash + mode)
ev.log        # append-only evidence log (never deleted on restore)
history/      # last 10 snapshots (oldest pruned) — restore target
backup/       # corruption / migration / current-state backups
lock/         # mkdir-based lock (pid, started_at, heartbeat_at)
env.json      # runtime receipts
.gitignore    # contains "*"
```

`.agent/` is git-ignored. Evidence: `src:engine` / `src:agent` / `src:user`. Only engine and user keep a step `done`.

## Hard rules

- Never trust conversation memory — re-read everything at the start of every session.
- One line per checkpoint in the record; full evidence stays in `ev.log`.
- Never claim committed without checking git — run `git log` / `git status`, not a memory of past commits.
- Never claim workspace changes happened — verify against the filesystem or the manifest.
- Exec safety: `test` specs and quality gates run only with `--allow-exec` AND policy `allow_exec`. Default: not permitted. Migrated steps (`origin: "migrated"`) require `--confirm-migrated`.
- Never self-approve.
- One checkpoint per turn; do not stop between checkpoints.
- **NEVER skip load/brief at session start.**
- **NEVER skip begin before work.**
- **NEVER skip check before finish.**
- **NEVER claim DONE without check passing.**
- **ALWAYS re-run brief after compaction.**
- **ALWAYS backup before migration** — the engine does this; never delete the original.
- **ALWAYS show dry-run before actual migration.**
- **ALWAYS report migration warnings** — no goal found, no evidence, unknown format, unknown dependencies.
- When unsure, report the record and ask — do not paper over unresolvable mismatches.

## Verify queues

- `verify` — scoped only by default; `--all` for the full walk; `--deep` for full hash.
- `doctor` — validates state + manifest + plan + evidence chain; add `--all` for a broader audit.
- `evidence` — read evidence lines by `--seq` / `--step` / `--src`.

## Domain examples

`v` specs — what the agent must verify before marking done.

- **coding** — `{"type":"test","cmd":"pytest tests/auth","expect":"exit 0"}`
- **design** — `{"type":"artifact","paths":["logo.png"],"checks":["exists","min_width>=1024"]}`
- **video** — `{"type":"artifact","paths":["intro.mp4"],"checks":["exists","duration>=10"]}`
- **writing** — `{"type":"artifact","paths":["copy.md"],"checks":["exists","wordcount>=300"]}`
- **approval** — `{"type":"approval","by":"user"}` — evidence is the user's response.

## Stop conditions

Stop and report only when `policy.stop_on` applies: `user_stop`, `plan_complete`,
`unresolvable_mismatch`, `verification_failure`. Otherwise assume autonomy and move on —
never wait between checkpoints. `plan_complete` requires all steps clean `done` — anything
`done_unverified`, `blocked`, or `in_progress` is NOT complete.
