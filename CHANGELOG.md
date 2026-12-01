# Changelog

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
