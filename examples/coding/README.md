# Coding example

Goal: add auth to a small API.

```json
{
  "goal": "Add auth",
  "plan": [
    {"id": "c1", "d": "Auth core", "s": "pending",
     "v": {"type": "test", "cmd": "pytest tests/auth", "expect": "exit 0"}},
    {"id": "c2", "d": "Wire routes", "s": "pending",
     "v": {"type": "test", "cmd": "pytest tests/routes", "expect": "exit 0"}}
  ]
}
```

```bash
python .agents/skills/progress-track/checkpoint.py init --plan-file examples/coding/sample_plan.json --workspace .
python .agents/skills/progress-track/checkpoint.py load --workspace .
# work -> run pytest tests/auth ->
python .agents/skills/progress-track/checkpoint.py save --input save.json --workspace .
python .agents/skills/progress-track/checkpoint.py verify --paths tests/auth --workspace .
```

Evidence for c1:
```json
{"step_id": "c1", "type": "test", "data": {"cmd": "pytest tests/auth", "exit": 0, "output": "14 passed"}}
```
