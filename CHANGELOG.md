# Changelog

## [1.2.3] — `plan` command + schema-key compatibility

### Added
- `checkpoint.py plan --input <file>` — sets the current plan from a JSON plan file, preserving completed steps that still exist in the new plan; requires existing state (`init` first); records `plan_origin` (`user` / `llm`)
- Tests for the `plan` command (existence, both key styles, completion preservation, no-state refusal, init key compat)

### Changed
- All plan-loading paths (`init --plan-file`, `plan --input`, `save`) accept both `steps` and `plan` keys — `steps` for backward compatibility
- `plan_origin` is now tracked in `cp.json` (new top-level field; `user` when the plan is explicitly provided, `llm` otherwise)
- Engine version 1.2.2 → 1.2.3

### Notes
- No external behavior change in existing commands; all 143 tests pass


## [1.2.2] — modular package structure + audit fixes

### Changed
- `skills/progress-track/checkpoint.py` is now a thin launcher; all engine logic lives in the `progress_track/` package
- `checkpoint.py` split into: `engine.py` (CheckpointPlugin class), `migration.py` (format parsers), `migration_commands.py` (migrate command + backup helpers), `manifest.py` (hashing, tracking, ignore rules, directories), `evidence.py` (ev.log, sequence refs, redaction, hash chain, output caps), `metrics.py` (dimension/duration/text metrics), `schema.py` (schema definitions, v1→v2 migration, validation), `lock.py` (os.mkdir lock, heartbeat, stale detection, CAS helpers), `cli.py` (argparse + dispatch + JSON output), `io.py` (atomic writes, workspace discovery, JSON read/write), `constants.py` (policies, field names, version strings)
- Launcher imports `progress_track.cli` (thin entry point) and re-exports `CheckpointPlugin` for the `examples/` import path; `progress_track/__init__.py` exports `CheckpointPlugin` and `__version__` (= `ENGINE_VERSION`)

### Fixed
- `next_seq` computes `max(seq) + 1` over parsed lines instead of counting lines — no longer collides on gaps in `ev.log`
- history snapshot filenames are unique on same-millisecond saves (`_000001.json` uniquifier suffix)
- `install-rules` no longer overwrites the pre-install `.bak` on already-present runs; backup is written only when an append/creation is actually going to happen
- `checkpoint.py` re-exports `CheckpointPlugin` so the documented example (`examples/harness_integration.py`) imports cleanly

### Removed
- dead imports (`re`, `GENESIS`, `VALID_SPEC_TYPES`) and the dead `session_lock` local in doctor's force-stale-lock path

### Notes
- No external behavior change: CLI contract, JSON output format, `.agent/` layout and schema all identical; all tests pass


## [1.2.1] — directory-aware manifest system

### Added
- Directory paths are tracked with `type:"directory"`, `exists:true`, `mtime_ns`, and `hash:null` — no synthetic hash
- Verification of directories is existence-based; `verify` results include `type`
- Directory mtime (stored as ns-precision value) is the change indicator; mixed file/directory manifests supported
- `doctor --repair` rebuilds the manifest to reflect current state (upgrades old manifests to include `type`)
- Directory tests (`tests/test_manifest.py`)

### Changed
- Manifest entries no longer use `s`/`m`/`h` as primary keys; entries carry `type` / `exists` / `mtime_ns` / `size` / `hash` / `mode` (old manifests are normalized on load, defaulting to `type:"file"` — backward compatible)
- Directories are no longer reported as `Missing`/`Unreadable` (existence via `is_dir()` now)
- `verify` for directories includes `type:"directory"` and compares existence (mtime_ns for change detection)
- Engine version 1.2.0 → 1.2.1

### Removed
- Synthetic `dir:<size>:<epoch>` hash for directories (now `hash:null`)

## [1.2.0] — universal checkpoint skill with pre-built adapters and migration

### Added
- `checkpoint.py migrate` — the universal migration command (preferred over `init --migrate-from`):
  - `--detect` — scans the workspace (root + docs/ + content-based) and returns `{candidates: [{path, format, confidence, preview}]}` — never writes
  - `--from <file>` — parses any existing record (markdown checklists, markdown tables, JSON plans, plain-text markers, unknown best-effort) and writes the migrated state to `.agent/cp.json` (or `--to <file>`)
  - `--from <file> --dry-run` — preview (goal, steps, warnings) with no writes
  - `--from <file> --force` — overwrite an existing state (prior state is backed up first); without force, migrate refuses and reports the existing state
  - `--list-backups` — lists migration backups with `{original, migrated_at, backup_path}`
  - `--restore <backup>` — restores the original file content from a backup
  - `--stdin` — custom formats via structured JSON on stdin (mutually exclusive with `--from`)
- Pre-built adapters: `adapters/opencode/` (plugin.ts + hooks.json + README.md),
  `adapters/claude-code/` (hooks.json + README.md), `adapters/cursor/` (rules.json
  + README.md), `adapters/generic/` (README.md + example.sh)
- Migration examples: `examples/migration/todo.md`, `progress.md`, `plan.json`
- Migration tests (`tests/test_migration.py`): detect, checklist, table (done+evidence),
  JSON plan, plain-text markers, unknown best-effort, no-goal fallback, stdin,
  already-initialized refusal, force+backup, list-backups, restore, dry-run
- `docs/MIGRATION.md` — detailed migration guide (formats, examples, warnings,
  troubleshooting, custom format via `--stdin`)
- Completed entries (`c`) are written with `src:agent` for done steps with evidence

### Changed
- `exists` artifact check now accepts directories (path existence, not just files) — `check` works on directory paths
- Manifest hashing handles directories (no more spurious `Unreadable: <dir>` warnings)
- `_migrate_parse` no longer treats a JSON object without plan keys as a best-effort step (it reports "no steps found")
- `docs/MIGRATION.md` is the new detailed guide; root `MIGRATION.md` is now the legacy init-time path (PATH A/B/C), kept for backward compatibility
- Engine version 1.1.2 → 1.2.0

### Removed
- (none)

## [1.1.2] — activation scaffolding

### Added
- `adapters/` ships inside the skill folder: `AGENTS.md.snippet`, `CLAUDE.md.snippet`,
  `cursorrules.snippet` — always-on activation rules (~10 lines each) carrying one
  marker block (`<!-- progress-track:start/end -->`).
- `checkpoint.py install-rules [--harness opencode|claude|cursor] [--global]` — appends
  the marker block to the harness's always-on file (`AGENTS.md` / `CLAUDE.md` /
  `.cursorrules`, project scope; `~/.config/opencode/AGENTS.md` / `~/.claude/CLAUDE.md` /
  `~/.cursor/rules/progress-track.mdc`, `--global`). Backs up the file first, never
  duplicates a block, and touches only the target file — the one intentional exception
  to the .agent/-only write rule.
- `docs/ACTIVATION.md` — the three activation levels (description match, always-on rule,
  harness hook) stated honestly, plus the claim that a skill cannot force itself to be
  read: activation must be wired.
- `examples/opencode-plugin/` — a real OpenCode plugin (server part) that gates
  mutating tools until `load`/`brief` ran this session, with install instructions.
- Activation tests (`tests/test_activation.py`): idempotent, backs up, never
  duplicates, only touches the target file.

### Changed
- `ENGINE_VERSION` 1.1.1 → 1.1.2.

## [1.1.1] — release-candidate reliability hardening

### Added
- `.agent/lock/` metadata: owner id, pid, command, started_at, heartbeat_at
  (heartbeat refreshes across long `check`s and quality gates).
- `--if-rev N` CAS on begin/finish/approve/block/unblock/track/untrack/restore
  (returns `{"ok":false,"err":"conflict","current_rev":...,"your_rev":...}`).
- Lock TTL defaults to `max(900, exec_timeout + 120)` — long-running ops can hold
  the lock. Ambiguous locks are left alone (never broken merely because a short
  TTL expired); `doctor --force-stale-lock` explicitly breaks ambiguous ones.
- `history list` command: name, ts, rev, schema, ev_seq, ev_hash, has_mf, plan_count.
- Real hash chain when `policy.hash_chain=true`: entries store `chain: {prev, hash}`
  (full 64-hex); `hash = sha256(prev + canonical_entry_bytes)`. `doctor` verifies
  the chain by recomputation; payload/seq/src/prev-link tampering fails doctor.
- `done_unverified` is not clean DONE: `next()` deps require clean `done` by
  default (opt-in via `policy.allow_unverified_deps`); plan completion requires
  all steps clean `done`, otherwise reports `complete_unverified`.
- Counts split in `brief`: done / done_unverified / pending / blocked / in_progress.
- `restore`: exact snapshot id/file via `--to`, fuzzy time selection via
  `--at` + `--confirm`; backups current state first; restores cp and mf together
  when a paired mf exists; rebuilds scoped manifest with a warning when mf is
  missing; new forward rev (`max(current_rev, snapshot_rev) + 1`); never touches
  workspace files; validates evidence refs + doctor-style validation after restore.
- `verify --all` for an explicit workspace walk (scoped default, no silent fallback).
- Manifest `scoped` policy: declared-only by default, empty set warns.
- Clean plan completion requires gates not-engine-run (or unrun gates) to report
  `complete_unverified` — not a clean claim.
- Engine path caching: `env.json` records the resolved interpreter + engine path +
  skills layout.
- CI: Windows + macOS runners (3.10–3.13 on Linux kept).

### Fixed / Changed
- All state-mutating commands run under the portable lock (init, save, begin, check,
  finish, approve, block, unblock, track, untrack, doctor --repair, restore,
  reconcile). No process-kill is ever used.
- Evidence seqs stay monotonic under concurrent appends (lock-serialized).
- Restore never rolls rev backward; restore preserves the append-only evidence log.
- Migration downgrades old DONE entries without engine/user evidence to
  `done_unverified`; rev preserved or safely initialized.
- `save`/`finish` accept `touched_paths` and add them to tracked scope.
- `begin` records `wip.paths` for artifact steps; missing paths warns
  `unscoped_step`.
- Lock TTL no longer defaults to a short 120s; exec_timeout+120 at minimum.
- Removed silent scoped→full-walk fallback (scoped empty → warn, track nothing).
- `doctor --all` for broader audit; not the default.
- Removed stale 16-hex hash-chain format; now full 64-hex.

## [1.1.0] — hardened checkpoint engine

### Added
- `brief` — compact ~120-token context output (goal, cs, next, blocked, counts,
  rev, wip, manifest warnings).
- `check` — runs one step's `v` spec; `test`/`artifact`/`approval`; returns
  `ev:N` ref.
- `approve --by NAME` — records `src:user` attestation for an approval step.
- `begin` / `reconcile` / `finish` — wip lifecycle: crash the agent mid-step and
  the wip survives the resume.
- `next` — returns the next eligible step (deps met, rank → effort).
- `block` / `unblock` — explicit blocker list surfaced in `status` and `brief`.
- `track` / `untrack` — explicitly track paths (scoped manifest).
- `doctor` — validates (and optionally repairs) state: plan validation,
  manifest drift, wip sanity, stale lock detection, git warning.
- `restore` — rolls `cp.json` back to a snapshot at or before a target time
  (CAS-safe).
- `diff` — compares current state against a snapshot (status + completed diffs).
- `evidence` — reads evidence lines with `--seq`, `--step`, `--src`, `--limit`.
- `--version` flag.
- Schema `v:2` with `rev` (monotonic int, increments on every successful save),
  `wip`, `blockers`, `tracked`, `migrated`, `origin` (on plan items).
- CAS guard: `save --if-rev N` refuses to write on a stale rev.
- Provenance on every evidence line: `src: engine | agent | user`. Only
  `engine`/`user` evidence keeps a step `done`.
- Token tiers: `brief` (~120 tokens), `load` (~400, capped at
  `policy.max_context_chars`, default 2000), `load --full`.
- Redaction on `ev.log` writes (secrets: `sk-…`, `ghp_…`, `AKIA…`, bearer
  tokens, passwords, API keys). Sensitive payloads are redacted on write.
- Hash chain: optional `policy.hash_chain` adds a `chain: { prev: 16-hex }`
  entry per evidence line.
- Quality gates: `policy.quality_gates` (e.g. `["ruff check .", "pytest -q"]`)
  run at plan completion when permitted; red gate forces failure.
- Plans: `rank` (int) and `effort` (1–5) ordering, `deps` (DAG, cycle-detected).
- Manifest: full 64-hex SHA-256 on disk; `mode: full | sampled | legacy`
  metadata; scoped default (v.paths + wip.paths + tracked) with `manifest:
  "all"` fallback; large-file sampling above `policy.big_file_mb`;
  `verify --deep` forces full hash.
- `.agent/.gitignore` (contains `*`) and `.agent/env.json` (runtime receipts).
- Exec safety: `test` specs and quality gates run only with `--allow-exec`
  AND policy `allow_exec`; migrated steps require `--confirm-migrated`.
- Workspace discovery: if `--workspace` is omitted, walk UP from cwd looking for
  `.agent/`; else fall back to cwd; resolved workspace reported in output.
- `--if-rev` CAS on save and rev on load.

### Fixed / Changed
- Old `ev.log:N` line refs now emit `ev:N` (legacy still resolvable in
  `_parse_line`).
- Old `done → in_progress` downgrade now emits `done_unverified`.
- `init`/`save` no longer bundle `state` in the result only when initialized
  fresh; empty `init` reports a detection report (old_records, git,
  next_action).
- Manifest entries keep original values on missing files (no silent drop);
  unchanged files reuse the stored hash.
- `load` no longer raises on a corrupt or missing `cp.json`; it returns the
  fresh state with `err` set.
- Corrupt `cp.json` is preserved in `backup/` (`cp-corrupt.<ts>.json`).
- Completed entries preserve every `e` and never duplicate (CAS-backed).

### Removed
- `_preserve_corrupted()` (module-level helper); now a method.
- `_workspace_files` no longer requires a full walk; scoped manifest is
  default (falls back to full walk when empty).

## [1.0.0] — initial hardening baseline
Initial release (current repo state before this pass).
