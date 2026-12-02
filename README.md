# progress-track

Owner: [@YessineBR](https://github.com/YessineBR/progress-track)

A self-contained, domain-agnostic checkpoint skill that lets an agent resume
multi-step work across crashes, session restarts, and context compaction.
Git-optional, no network, no third-party deps — a pure-Python-stdlib engine
travels inside the skill folder and needs nothing installed after you install
the skill.

## Install

```bash
npx skills add YessineBR/progress-track
# or with a picked skill from a multi-skill repo:
npx skills add YessineBR/progress-track --skill progress-track -g

# manual fallback: copy skills/progress-track/ into .agents/skills/progress-track/
```

## Activation — necessary, not sufficient

Installing the skill is necessary for agents to be *given* the skill; it is not
what makes them *use* it. A `description:` is probabilistic — the harness may
surface it, the model may skip it. For reliable activation, wire one of:

1. **Description match** — the skill's own `description:` block. Free, probabilistic.
2. **Always-on rule** — an `AGENTS.md` / `CLAUDE.md` / `.cursorrules` marker block,
   installed with the bundled helper (below). Survives compaction; only reaches
   agents that load rules files.
3. **Harness hook** — an OpenCode/Claude Code/Cursor hook gating mutating tools
   until `load` ran. Deterministic, requires wiring.

A skill cannot force itself to be read. If you need a guarantee, wire a hook
(`examples/opencode-plugin/` for OpenCode). See `docs/ACTIVATION.md`.

```bash
# install the always-on marker block (default harness: opencode)
python .agents/skills/progress-track/checkpoint.py install-rules --harness opencode
# or globally, for every project on this machine:
python .agents/skills/progress-track/checkpoint.py install-rules --harness claude --global
```

`install-rules` appends the block idempotently, backs up the file first, never
duplicates, and only touches the target file — the one intentional exception to
the `.agent/`-only write rule.

## How it works — brief → execute one → check/verify → save

```
brief → execute one NOT STARTED checkpoint (easiest→hardest)
      → run that checkpoint's "v" verification (check / verify)
      → save with evidence
      → repeat or stop
```

At session start, run the engine's `load` first — every session, before any
other action. State lives in `<project>/.agent/` (compact `cp.json`,
`mf.json` file manifest, append-only `ev.log`, `history/`, `backup/`). Your
transcript is never trusted; the record is the only durable state.

```bash
python .agents/skills/progress-track/checkpoint.py load --workspace .
python .agents/skills/progress-track/checkpoint.py status --workspace .
python .agents/skills/progress-track/checkpoint.py verify --paths logo.png
python .agents/skills/progress-track/checkpoint.py save --input /tmp/cp-save.json
```

Done requires evidence. Unverified DONE is rejected (downgraded to `done_unverified`
with a warning); only `src:engine` or `src:user` evidence keeps a step `done`. Unresolvable record/reality mismatch is reported and asked,
never papered over. Stop only on user instruction, plan completion,
unresolvable mismatch, or verification failure.

## Provenance & gates

Every evidence line is `src:engine` (check/verify ran it), `src:agent`
(agent-asserted), or `src:user` (approve). Only the first two survive as
`done` — agent-only evidence downgrades to `done_unverified`. `save --if-rev N`
is a CAS guard; `restore --to TIMESTAMP` rolls back to a snapshot; `doctor`
validates + optionally repairs state.

## Migration — built in, no configuration needed

Already have a `TODO.md`, `PROGRESS.md`, `PLAN.md`, or any markdown/JSON progress
file? The skill migrates it — no user configuration, no manual setup.

```bash
# 1. detect candidates (never writes)
python .agents/skills/progress-track/checkpoint.py migrate --detect --workspace .

# 2. preview what would be migrated
python .agents/skills/progress-track/checkpoint.py migrate --from TODO.md --dry-run --workspace .

# 3. migrate — backs up the original, never deletes or renames it
python .agents/skills/progress-track/checkpoint.py migrate --from TODO.md --workspace .
```

Supported sources: markdown checklists (`- [x]`), markdown tables (step + status +
evidence + deps + rank/effort), JSON plans (`{goal, steps: [{id, desc, status,
evidence, rank, effort, deps, v}]}`), plain-text markers (`DONE: …` / `IN PROGRESS: …`
/ `TODO: …`), and anything else via best-effort parsing (one checkpoint per line).
**Custom formats**: `migrate --stdin < structured.json`.

```bash
# list backups / restore the original file from a backup
python .agents/skills/progress-track/checkpoint.py migrate --list-backups --workspace .
python .agents/skills/progress-track/checkpoint.py migrate --restore TODO.md.<timestamp> --workspace .
```

Migration warnings — no goal found (falls back to the filename), done with no
evidence (marked `done_unverified`), unknown dependencies, unknown format
(best-effort), default verification spec — are reported, never silently upgraded.
The original file is never edited. See `docs/MIGRATION.md` for the full guide
and troubleshooting.

## What's in the box

- `skills/progress-track/SKILL.md` — the skill (spec-compliant, full protocol)
- `skills/progress-track/checkpoint.py` — the CLI entry point (thin launcher). The engine lives in `progress_track/` (init / brief / load / save / verify / status / check / approve / begin / reconcile / finish / next / block / unblock / track / untrack / doctor / restore / diff / history / evidence / install-rules / migrate)
- `skills/progress-track/adapters/` — pre-built adapters (opencode / claude-code / cursor / generic) + per-harness always-on rule snippets (AGENTS.md / CLAUDE.md / cursorrules)
- `tests/` — stdlib unittest suite (activation + hardening + migration), no deps
- `examples/` — one example per domain + migration examples (markdown checklist / table / JSON plan) + a harness integration gate + an OpenCode plugin example
- `docs/ACTIVATION.md` — the three activation levels and the claim that activation must be wired
- `docs/ARCHITECTURE.md` — the state engine and why it survives compaction
- `docs/MIGRATION.md` — the detailed migration guide (formats, examples, troubleshooting, custom format via `--stdin`)
- `MIGRATION.md` (root) — the legacy init-time migration path (PATH A/B/C); kept for backward compatibility

## Repo layout

```
skills/progress-track/   # installable skill bundle (SKILL.md + checkpoint.py + adapters/)
tests/                   # stdlib unittest suite (no deps)
examples/                # one example per domain + examples/migration/ + harness_integration.py + opencode-plugin/
docs/                    # architecture + activation + migration (detailed guide)
MIGRATION.md             # legacy init-time migration path (superseded by docs/MIGRATION.md)
.github/workflows/        # CI: runs the test suite on push/PR
```

## Known limits (honest)

- **Scoped manifest is opt-in.** Declared paths come from `v.paths`, `wip.paths`, and
  `tracked`. Untracked files are NOT walked by default — `verify --all` or `manifest:"all"`
  is required for a full walk. Leaving scoped empty means the manifest is empty.
- **`done_unverified` is not clean DONE.** Migrated old DONE entries and steps
  completed without evidence become `done_unverified`; deps require clean `done`
  by default. Plan completion is NOT clean until every step is clean `done`.
- **`restore` covers the record only.** Workspace files are never touched; the
  manifest is restored or rebuilt, the evidence log is never pruned. Backup lives
  in `.agent/backup/`.
- **History is bounded to 10 snapshots.** Older history is unrecoverable.
- **Redaction is pattern-based.** It does not catch every secret format, only the
  documented patterns.
- **Hash chain (hash_chain=true) is integrity, not a signature.** It detects
  accidental corruption and tampering — not wholesale adversarial edits outside
  the ev.log file.
- **Exec safety is conservative.** `test` specs and quality gates run only with
  `--allow-exec` AND policy `allow_exec`. The engine never invokes a tool without
  explicit opt-in. Migrated steps additionally require `--confirm-migrated`.
- **Lock is advisory.** `mkdir`-based; on platforms where it misbehaves, concurrent
  readers may proceed; writes fail with `lock held by active session` rather than
  corrupt state. No process-killing; no OS-specific signals.
- **`npx skills add` from a local path is a smoke test, not a publication channel.**
  For a real distribution, publish to a registry or distribute the skill folder.
- **Migration is best-effort on unknown formats.** One checkpoint per line; no
  verification spec is invented beyond the default `exists`. Deps that reference
  steps absent from the source are dropped with a warning, not recreated as ghosts.
- **`--to <file>` is a file, not a workspace.** The manifest and the rest of the
  runtime state still live in `.agent/`; `--to` only moves `cp.json` itself.
- **Backup and restore do not delete the original.** Restoring re-materializes
  the file content in its original location; the copy in `.agent/backup/` stays.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 YessineBR.
