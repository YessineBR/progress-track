# progress-track

Owner: [@YessineBR](https://github.com/YessineBR/progress-track)

## The problem I was solving

I'm running AI agents locally — opencode, Claude Code, Cursor, whatever. They're good at coding, but they forget things. Context windows fill up, sessions restart, and suddenly the agent is asking "what were we doing?" or claiming it finished something when it didn't.

I needed a way for agents to track progress reliably, survive context compaction, and prove they actually did the work instead of just saying they did.

## What this is

progress-track is a checkpoint skill for AI agents. It's a state engine that lives in your project (`.agent/` directory) and tracks:

- What the plan is
- What's been done (with evidence)
- What's in progress
- What's next

The agent calls it like a CLI tool. It's deterministic. It doesn't hallucinate. If the agent says "done," there's proof.

It's pure-stdlib, no network, no dependencies. Git-optional. The whole thing travels inside the skill folder.

## What it's not

- It's **not a planner**. The agent still has to come up with the plan.
- It's **not for teams**. One agent, one project. That's it.
- It's **not production-grade**. I built it for myself and it works for me.
- It's **not a UI**. Bring your own editor — this is a CLI with JSON output.

## How it works

1. Agent runs `checkpoint.py init` to set up state
2. Agent runs `checkpoint.py plan --input <file>` if the plan needs re-scoping
3. Agent runs `checkpoint.py begin --step <id>` before doing work
4. Agent does the work
5. Agent runs `checkpoint.py check --step <id>` to verify
6. Agent runs `checkpoint.py finish --step <id>` to mark done
7. Repeat

The engine enforces that "done" requires evidence. No evidence, no done. `done_unverified` is not clean DONE — it's a downgrade you keep honest. No evidence, no done. Simple as that.

One checkpoint per turn. Stop only on user instruction, plan completion, an unresolvable mismatch, or a verification failure.

## Installation

```bash
npx skills add YessineBR/progress-track --skill progress-track
```

Or copy manually:

```bash
cp -r skills/progress-track ~/.agents/skills/progress-track
```

Then make activation real — a description is probabilistic, only a marker block or a hook survives compaction:

```bash
# always-on rule (survives compaction)
python .agents/skills/progress-track/checkpoint.py install-rules --harness opencode
# …or claude, or cursor
```

For a deterministic gate, wire a harness hook instead (`examples/opencode-plugin/`).

## Usage

Read `SKILL.md`. It tells the agent what to do. The agent reads it, follows the protocol, and the engine enforces the rules.

A typical loop looks like:

```bash
python .agents/skills/progress-track/checkpoint.py brief --workspace .
python .agents/skills/progress-track/checkpoint.py load --workspace .
python .agents/skills/progress-track/checkpoint.py begin --step t1 --workspace .
python .agents/skills/progress-track/checkpoint.py check --step t1 --workspace .
python .agents/skills/progress-track/checkpoint.py finish --step t1 --workspace .
python .agents/skills/progress-track/checkpoint.py status --workspace .
```

Want to re-scope the plan? `checkpoint.py plan --input <file>` sets the plan, preserves completed steps that still exist, and requires existing state. Both `"plan"` and `"steps"` keys are accepted.

## Migration

Got an old `TODO.md` or `PROGRESS.md`? The engine can migrate it:

```bash
python .agents/skills/progress-track/checkpoint.py migrate --detect
python .agents/skills/progress-track/checkpoint.py migrate --from TODO.md
```

It backs up the original, parses the format (markdown checklists, tables, JSON plans, plain-text markers), and creates a checkpoint plan. The original file is never touched.

## Who this is for

Developers running local AI agents who need reliable state tracking. If you're using opencode, Claude Code, Cursor, or any harness that can run shell commands, this works.

It's not for everyone. If you don't run agents locally, you don't need this. If you're on a team with multiple agents, this isn't built for that (yet). If you want a pretty UI, this isn't that kind of tool.

## Development

143 tests pass and the suite is honest about what it covers — stdlib unittest, no deps, no network. It's been dogfooded on itself: installed, used, tested, fixed. It works.

I guided the design, tested it, broke it, fixed it. The agent wrote most of the code. I wrote the spec and made the decisions.

## Contributing

Use it. Test it. Break it. If you find bugs, open an issue. If you have ideas, open a PR.

I'm genuinely open to contributions and ideas. I build what I need, but I'm happy to collaborate if something resonates with others too.

## Attribution

I built this with AI assistance — mostly GLM-5.3 Flash and others. I'm the guide and the tester. The design decisions, the spec, the testing, the iteration — that was real work.

If this genuinely helps you, I'd appreciate attribution. Not because I wrote every line, but because someone had to decide what to build and how to build it.

If you can improve it, please do. Fork it, modify it, make it better. Just don't pretend you built it from scratch.

## License

MIT. Use it at your own risk — I'm not responsible if it breaks something.

## Final note

This is a tool I built for myself. It solves a real problem I had. If it solves a problem you have, great. If not, that's fine too.

The AI agent ecosystem is moving fast. Tools like this will either become obsolete in six months or become foundational. I don't know which yet. But I needed it now, so I built it now.

Use it if it helps. Improve it if you can. Just be honest about what it is.

That's it. Thanks for reading.
