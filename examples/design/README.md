# Design example

Goal: design a logo.

```bash
python .agents/skills/progress-track/checkpoint.py init --plan-file examples/design/sample_plan.json --workspace .
python .agents/skills/progress-track/checkpoint.py load --workspace .
# sketch one -> save with evidence -> next step
python .agents/skills/progress-track/checkpoint.py verify --paths research.md --workspace .
```

Evidence for c1 (research done):
```json
{"step_id": "c1", "type": "artifact", "data": {"path": "research.md", "size": 245678, "hash": "a1b2c3d4e5f6g7h8"}}
```

`verify` checks the file exists and matches the manifest; checks like
`min_width>=1024` are performed by the agent (the engine does not need to run them).
