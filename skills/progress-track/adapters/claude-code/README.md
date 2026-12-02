# Claude Code adapter

Pre-built for the `progress-track` engine. Drop `hooks.json` into the
Claude Code settings (or merge it into an existing `settings.json`'s `hooks`
section) and restart `claude`.

```
.claude/settings.json          (project)
~/.claude/settings.json         (global, all projects)
```

## What it provides

- **SessionStart injection** — runs the engine's `brief` at every session
  start, so the agent re-reads the record before doing anything else. Never
  trusts conversation memory.
- **PreToolUse gating** — mutating tools (`Bash`, `Edit`, `Write`, `MultiEdit`,
  `ApplyPatch`) are refused when there is no `.agent/` state. The hook exits
  with code 2, which blocks the tool.
- **PostToolUse tracking** — a non-blocking reminder after mutating tools that
  one checkpoint per turn is the cadence; finish before moving on.

## How it works

Claude Code hooks are shell commands configured in `settings.json`. This file
is the complete hook configuration — it does not run the agent; it shapes
the agent's context and tool gate.

- `.agent/` is the engine's runtime state dir. Its presence is the only
  precondition the gate checks — it cannot observe whether the agent ran
  `load` in this session (no session state is recorded by hooks), so it errs
  on the strict side: presence is required, not lock-in.
- `SessionStart` runs `brief` (never `load --full`) — cheap.
- `PostToolUse` never refuses a tool.

## What it does NOT do

- It does not execute `checkpoint.py save`/`finish` — that is the agent's
  job. Hooks only arbitrate context and the tool gate.
- It does not persist state beyond `.agent/`.

## Troubleshooting

- Hook not firing? — hooks only run from project settings or global settings;
  verify with `claude` docs for the current hook names.
- `.agent/` exists but you want to start fresh? — `checkpoint.py init` needs
  `--force`; the gate does not know the difference and never offers to
  delete `.agent/`.
- Command refuses a `Bash` call for a read-only reason? — `Bash` is gated
  (it can write); if you want reads always allowed, drop `Bash` from
  `matcher`.
