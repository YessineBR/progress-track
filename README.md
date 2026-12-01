# progress-track

A self-contained, domain-agnostic checkpoint skill that lets an agent resume
multi-step work across crashes, session restarts, and context compaction.
Git-optional, no network, no third-party deps — a pure-Python-stdlib engine
travels inside the skill folder and needs nothing installed after you install
the skill.

## Install

```bash
npx skills add <owner>/progress-track
# or with a picked skill from a multi-skill repo:
npx skills add <owner>/progress-track --skill progress-track -g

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

## What's in the box

- `skills/progress-track/SKILL.md` — the skill (spec-compliant, full protocol)
- `skills/progress-track/checkpoint.py` — the engine (init / brief / load / save / verify / status / check / approve / begin / reconcile / finish / next / block / unblock / track / untrack / doctor / restore / diff / history / evidence / install-rules)
- `skills/progress-track/adapters/` — per-harness always-on rule snippets (AGENTS.md / CLAUDE.md / cursorrules)
- `tests/` — stdlib unittest suite (activation + hardening included), no deps
- `examples/` — one example per domain + a harness integration gate + an OpenCode plugin example
- `docs/ACTIVATION.md` — the three activation levels and the claim that activation must be wired
- `docs/ARCHITECTURE.md` — the state engine and why it survives compaction
- `MIGRATION.md` — from old `docs/progress.md` to the new engine

## Repo layout

```
skills/progress-track/   # installable skill bundle (SKILL.md + checkpoint.py + adapters/)
tests/                   # stdlib unittest suite (no deps)
examples/                # one example per domain + harness_integration.py + opencode-plugin/
docs/                   # architecture + activation + provenance
.github/workflows/      # CI: runs the test suite on push/PR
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

## License

MIT — see [LICENSE](LICENSE).
