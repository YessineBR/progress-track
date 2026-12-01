# Activation

A skill is a claim about **when** it should be used. None of these mechanisms are
guarantees — the engine cannot make an agent load itself. Activation must be wired,
by the user or the team, in the harness the agent actually runs in. Three levels:

## Level 1 — Description match (probabilistic)

The skill's `description:` block (in `SKILL.md`) is what a harness surfaces to the
agent. The agent is told to use the skill and may read `SKILL.md` only if the
description fires. This is the default, works everywhere, and **cannot** be depended
on: the agent may skip it, the harness may not surface it, and a single description
line cannot survive a compactification of context or a prompt that does not name the
skill.

A skill cannot force itself to be read. It cannot even force the agent to run
`load`. Treat this as the floor, not the contract.

## Level 2 — Always-on rule (strong, survives compaction)

The marker block (the `<!-- progress-track:start -->` … `<!-- progress-track:end -->`
pair) in the harness's always-on file — `AGENTS.md` (opencode), `CLAUDE.md` (Claude
Code), `.cursorrules` (Cursor) — loads every session. It rides the ambient
instruction path (not the transcript), so it survives compaction and context-loss.
It is not a guarantee either — a harness that does not read those files cannot
deliver it — but it is the strongest option that needs no integration beyond a
file.

Install with `checkpoint.py install-rules`. Marker block comments are ignored by
the harness; the content is what the agent sees.

## Level 3 — Harness hook (deterministic, requires integration)

A hook in the harness itself — e.g. an `execute.before` tool hook in an OpenCode
plugin, or a Claude Code hook — runs deterministically per event, by the harness,
on every session. A gate that refuses mutating tools until `load`/`brief` ran this
session is the strongest option. It requires a plugin or hook config in the
harness, and the harness runs it as configured — never a skill cannot fire it by
itself.

The example at `examples/opencode-plugin/` gates mutating tools until `load`/`brief`
has run this session. See the install instructions there.

## Install helper

`checkpoint.py install-rules` appends and preserves the marker block, never
duplicates it, backs up the target file, and only touches that one file:

```
python checkpoint.py install-rules [--harness opencode|claude|cursor] [--global] [--workspace DIR]
```

- Project scope (default): `AGENTS.md` / `CLAUDE.md` / `.cursorrules` in the workspace.
- `--global`: `~/.config/opencode/AGENTS.md` / `~/.claude/CLAUDE.md` / `~/.cursor/rules/progress-track.mdc`.

The block is appended idempotently — if a marker pair already exists, the file is
left untouched (`action: already_present`). A `<file>.bak` backup is written before
any modification. The harness writes are **outside `.agent/`** — that is the one
intentional exception to the `.agent/`-only write rule. Nothing under `.agent/` is
touched, so this command is safe to run before `init` and never conflicts with
engine state.

## Honest summary

- A `description:` is a hint, not a rule.
- An always-on rule is strong and survives compaction, but only reaches agents that
  load rules files.
- A hook is deterministic, but only as far as it is wired into the harness, and
  requires the harness to support it.
- **A skill cannot force itself to be read.** If you need a guarantee, wire the hook.
