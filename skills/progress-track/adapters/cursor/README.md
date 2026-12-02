# Cursor adapter

Pre-built for the `progress-track` engine. Cursor reads `.cursor/rules/*.mdc`
files (with frontmatter); this folder ships the structured reference form of
the same always-on rules so the skill works without any Cursor-specific hook
or plugin.

## What it provides

- **Always-on protocol enforcement** — the always-on marker block, same rule
  set as opencode/claude-code: load first, one checkpoint per turn, check
  before finish, never claim DONE without evidence, no self-approval.
- **Migration orchestration** — `migrate --detect` → candidates → dry-run →
  `migrate --from <file>` → report warnings.

## How to use

1. Drop `rules.json` into `.cursor/rules/progress-track.mdc` as the
   always-on marker block — or install the marker block with
   `checkpoint.py install-rules --harness cursor` (writes the block to
   `.cursorrules` or, with `--global`, `~/.cursor/rules/progress-track.mdc`).
2. Restart Cursor (or `/reload`) to pick up the rules.

`rules.json` is the structured reference for those same rules. It is not
directly executable — Cursor or the agent reads the content and follows it.

## What it does NOT do

- It is not a hook. It does not gate tool execution — the always-on rule
  block is probabilistic, not a guarantee (same as the marker install).

## Troubleshooting

- Rules not applying? — Cursor does not auto-load `.json` files; the rule
  content is what the agent follows. For a deterministic hook use the
  opencode adapter (`adapters/opencode/plugin.ts`) or Claude Code hooks.
- "Rules are ignored"? — Cursor ignores files outside `.cursor/rules/`.
  Copy the content into a `.mdc` file there (with `alwaysApply: true` in the
  frontmatter) or use `install-rules`.
