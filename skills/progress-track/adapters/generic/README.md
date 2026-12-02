# Generic adapter

For any harness that can run shell commands and read files. No harness-specific
integration is required — the engine is a single `checkpoint.py` you can run
from anywhere with a `--workspace` flag.

## What it provides

- **Universal activation** — the marker block (`<!-- progress-track:start/end -->`)
  goes in the harness's always-on file (e.g. `AGENTS.md`, `CLAUDE.md`,
  `.cursorrules`, `.cursor/rules/progress-track.mdc`, your system prompt, or
  a single always-on file of your choice). It is a plain-text block — any
  harness that reads instructions follows it.
- **Stand-alone invocation** — `checkpoint.py` is a single file; invoke it
  with `python checkpoint.py <command> --workspace .`.

## Integration

```bash
# install the always-on marker block (any harness)
python .agents/skills/progress-track/checkpoint.py install-rules --harness opencode
# or pass the harness's own always-on file to --harness opencode|claude|cursor

# run the engine for the current workspace
python .agents/skills/progress-track/checkpoint.py load --workspace .
# (checkpoint.py is self-contained — run from the skill folder, cwd = project)
```

If the harness supports custom plugin/hook files, adapt the pattern from the
other adapters:

- **Plugin/hook-based** — port `adapters/opencode/plugin.ts` (throw on
  mutating tools until load/brief ran).
- **Rules-based** — install the marker block (`install-rules`) and rely on
  the always-on rule; one checkpoint per turn, check before finish.
- **Shell-based** — `example.sh` ships a minimal `load` invocation.

## Behavior contract

1. **First action**: `checkpoint.py load --workspace .` (or `brief`) — never
   work from conversation memory.
2. **Per checkpoint**: `next` → `begin --step <id>` → work → `check --step <id>`
   → `finish --step <id>`. Never mark done before check passes.
3. **After compaction**: re-run `brief`.
4. **Migration**: `migrate --detect` → candidates → `migrate --from <file>`
   (preferred) — `init --migrate-from <file>` remains for backward compat.

The engine is git-optional, domain-agnostic, and pure-stdlib. Runtime state
lives in `<workspace>/.agent/`; nothing lives in the skill folder.

## Known limits

- Cursor/Claude Code/opencode-specific mechanisms (hooks, plugins) are real
  integrations, but the generic adapter is a contract — it cannot enforce
  anything. Anything that the harness does not actually check is
  instructionally binding, not engine-enforced.
- A `description:` cannot force itself to be read; only the marker block or
  a harness hook confers reliability.

## What it does NOT do

- It does not run the agent — the agent runs the engine via the shell.
- It does not write outside `.agent/` — only `cp.json`, `mf.json`, `ev.log`,
  `history/`, `backup/`, `env.json` (and the one always-on file).
