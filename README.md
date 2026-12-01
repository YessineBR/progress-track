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

## How it works — load → work → verify → save

```
load → execute one NOT STARTED checkpoint (easiest→hardest)
      → run that checkpoint's "v" verification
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

Done requires evidence. Unverified DONE is rejected (downgraded to `in_progress`
with a warning). Unresolvable record/reality mismatch is reported and asked,
never papered over. Stop only on user instruction, plan completion,
unresolvable mismatch, or verification failure.

## What's in the box

- `skills/progress-track/SKILL.md` — the skill (spec-compliant, full protocol)
- `skills/progress-track/checkpoint.py` — the engine (init / load / save / verify / status)
- `tests/` — 27 tests, stdlib unittest, no deps
- `examples/` — one example per domain + a harness integration gate
- `MIGRATION.md` — from old `docs/progress.md` to the new engine
- `docs/ARCHITECTURE.md` — the state engine and why it survives compaction

## Repo layout

```
skills/progress-track/   # installable skill bundle (SKILL.md + checkpoint.py)
tests/                   # stdlib unittest suite (no deps)
examples/                # one example per domain + harness_integration.py
docs/                   # architecture + provenance
.github/workflows/      # CI: runs the test suite on push/PR
```

## License

MIT — see [LICENSE](LICENSE).
