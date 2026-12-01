# Writing example

Goal: write a launch post.

```bash
python .agents/skills/progress-track/checkpoint.py init --plan-file examples/writing/sample_plan.json --workspace .
python .agents/skills/progress-track/checkpoint.py verify --paths copy.md --workspace .
```

Evidence for c1 (word count):
```json
{"step_id": "c1", "type": "artifact", "data": {"path": "copy.md", "size": 9876, "words": 420}}
```

The engine verifies the file exists and matches the manifest. `wordcount>=300`
is the agent's job (e.g. via `wc -w`); the engine never runs it. The final
checkpoint is an approval gate — `{"type":"approval","by":"user"}`.
