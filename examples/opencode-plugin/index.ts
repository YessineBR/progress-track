import { Plugin } from "@opencode/plugin"

/**
 * harness-specific mutating tools an agent should not reach before
 * `load`/`brief` has run this session. Adjust to the tools you actually use.
 * List does not include read-only tools (read, glob, grep, ...) and is
 * intentionally broad — reads are always allowed.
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

/** marker line that means "the engine already ran this session". */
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
