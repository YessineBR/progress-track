# OpenCode adapter

Pre-built for the `progress-track` engine. OpenCode loads plugins from
`.opencode/plugins/` — copy this folder (or register it in `opencode.json(c)`)
and restart/`/reload`.

```bash
cp -r adapters/opencode/ .opencode/plugins/progress-track-gate/
# or in opencode.json(c):
# { "plugins": ["./plugins/progress-track-gate"] }
```

## What it provides

- **Session start (gate)** — mutating tools (`shell`, `bash`, `execute`,
  `apply_patch`, `edit`, `write`, `http`) are refused until the engine ran this
  session (`checkpoint.py load` or `brief`). Session-scoped, in-memory.
- **Pre-tool gating** — the gate is enforced per tool call; reads are always
  allowed.
- **Post-tool tracking** — detection of a load/brief invocation marks the
  session loaded; nothing else is tracked (the plugin does not write to
  `.agent/`).

It does NOT run the engine. The agent runs `checkpoint.py` via the shell.

## Files

- `plugin.ts` — the enforced gate (primary activation). Register this.
- `hooks.json` — the gate's configuration as documented "hook configuration"
  (what to gate, the engine pattern used to detect the load, notes). Read by
  the agent, not auto-loaded by OpenCode — OpenCode never runs `.json` files
  as plugins.

## Notes

- Read-only tools are never gated.
- The mutating-tool list is intentionally broad — tune in `plugin.ts` to
  match your harness. Adding tools makes the gate stricter, not weaker.
- If a session has no tools that carry an id (e.g. some harnesses), the gate
  falls back to a process-wide flag.

## Troubleshooting

- Gate refuses after load? — leave out `--allow-exec`, the gate is about
  `load`/`brief`, not exec; the engine does its own exec safety.
- `checkpoint.py` not found? — start the session with `load`/`brief` from the
  engine path next to this adapter (`.agents/skills/progress-track/checkpoint.py`).
- Plugin not loading? — verify with a mutating tool; the error message should
  name the gate, not "tool not found".
