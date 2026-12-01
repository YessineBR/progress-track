# opencode-plugin-progress-track-gate

A real OpenCode plugin that gates mutating tools until `load`/`brief` has run this
session. It is the third activation level — deterministic and harness-enforced —
for the `progress-track` engine.

This is a **local** plugin. Nothing is published; it does not need `npm install`.

## What it does

- On every tool execution, inspects the tool name and input.
- Recognizes an engine invocation (`checkpoint.py load` / `checkpoint.py brief`)
  and marks the session loaded.
- Refuses any mutating tool in the mutating list (`shell`, `bash`, `execute`,
  `apply_patch`, `edit`, `write`, `http`) until a load/brief has run this session.
- Reads are always allowed.

The list of mutating tools was chosen to match the engine's discipline, not to
cover every harness. Adjust it in `index.ts` to match your harness — adding
tools to the set makes the gate stricter, not looser.

## Install

Project-local, automated by the harness (no npm, no global install):

```bash
cp -r examples/opencode-plugin/ .opencode/plugins/progress-track-gate/
```

Then restart or reload the session (or `/reload`). OpenCode loads plugins under
`.opencode/plugins/` automatically.

Alternatively, register it in your project's `opencode.json(c)`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": ["./plugins/progress-track-gate"]
}
```

(With the path pointing at the plugin folder — see the OpenCode plugins doc for the
exact shapes, including `{"package": ..., "options": ...}`.)

Verify it loaded by triggering a mutating tool — it should refuse with a message
telling you to run `checkpoint.py load` (or `brief`) first. Running the engine
command marks the session loaded; mutating tools are then allowed.

## Notes

- Session-scoped: state is kept in-memory (`Map<sessionID, boolean>`), with a
  process-wide fallback for sessions that do not carry an id. It does not
  persist across sessions — by design, because the gate deliberately requires a
  fresh `load` every session.
- Reads are never gated.
- The engine state itself is never touched.

## Out of scope

- `checkpoint.py` execution inside the plugin (kept deliberately out of scope —
  the plugin does not run the engine; the agent does, via the shell).
- Engine state changes (`.agent/`). This plugin only arbitrates "has load/brief
  run?".
