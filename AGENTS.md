<!-- progress-track:start -->
# progress-track — activation rule (always on)

- First action every session: run `load` (or `brief`) via the bundled engine next to this file — `checkpoint.py load --workspace .` — before any other work. If it reports no state, report that and run `init`.
- After compaction or restart: `brief` before doing anything else; never rely on conversation memory.
- Per checkpoint: `next` → `begin --step <id>` (with `--paths` where the step is an artifact) → `check --step <id>` → then `finish --step <id>`. Never mark a step done before the check has run.
- Never DONE without check: agent-only evidence is not clean DONE — it downgrades to `done_unverified`, which does not count toward dependencies or plan completion.
- Do not self-approve. `approve` records the user's response, never a self-attestation.
- One checkpoint per turn; stop only on user instruction, plan completion, unresolvable mismatch, or verification failure.
<!-- progress-track:end -->
