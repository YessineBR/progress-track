# Video example

Goal: edit an intro.

```bash
python .agents/skills/progress-track/checkpoint.py init --plan-file examples/video/sample_plan.json --workspace .
python .agents/skills/progress-track/checkpoint.py verify --paths intro.mp4 --workspace .
```

The engine verifies `intro.mp4` exists and its content matches the manifest.
`duration>=10` is the agent's job (e.g. via `ffprobe`); the engine never runs it.
The final checkpoint is an approval gate — `{"type":"approval","by":"user"}` —
so do not mark anything done until the user confirms.
