import { Plugin } from "@opencode/plugin"

/**
 * progress-track — OpenCode plugin adapter (pre-built).
 *
 * Gates mutating tools until `checkpoint.py load` (or `brief`) has run this
 * session — the first-action rule — so the agent never works from a stale or
 * missing record. It does not execute the engine; it only arbitrates
 * "has the engine run this session?".
 *
 * Install (project-local, no global install):
 *   cp -r adapters/opencode/ .opencode/plugins/progress-track-gate/
 * or register it in opencode.json(c):
 *   { "plugins": ["./plugins/progress-track-gate"] }
 * Then restart/reload (/reload).
 *
 * The mutating-tool list is intentionally broad (it errs on the strict side);
 * reads are never gated. Tune the set in MUTATING_TOOLS to match your harness.
 */
const MUTATING_TOOLS = new Set([
  "shell",
  "bash",
  "execute",
  "apply_patch",
  "edit",
  "write",
  "http",
])

/** Marker that means "the engine already ran this session" — a load/brief invocation. */
const ENGINE_PATTERN = /checkpoint\.py\s+(load|brief)\b/

const loadedBySession = new Map<string, boolean>()

export default Plugin.define({
  id: "progress-track-gate",
  async setup(ctx) {
    await ctx.tool.hook("execute.before", (event) => {
      const tool = String(event?.tool ?? "")
      const input = JSON.stringify(event?.input ?? "")
      const sessionID = String(
        event?.sessionID ?? event?.session ?? event?.sessionId ?? "__default__",
      )

      // Detect a load/brief invocation by inspecting how the engine was called.
      if (
        (tool === "shell" || tool === "bash" || tool === "execute" || tool === "code") &&
        ENGINE_PATTERN.test(input)
      ) {
        loadedBySession.set(sessionID, true)
        return
      }

      if (MUTATING_TOOLS.has(tool) && !loadedBySession.get(sessionID)) {
        throw new Error(
          "progress-track: run `checkpoint.py load` (or `brief`) before any mutating tool — " +
            "never work from a stale or missing record",
        )
      }
    })
  },
})
