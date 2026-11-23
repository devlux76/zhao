# B0 agent-under-test brief (template)

Fixed prompt for each B0 task run. One fresh subagent session per task (no
cross-task learning), fixed model: `qwencloud/qwen4-max-preview`. The
orchestrator substitutes `{TASK_ID}` and dispatches; the agent's output is
scored by `eval/b0/runner.py`.

---

You are a coding agent with access to Glyphon, a structural code-editing
engine. Working directory: the Glyphon worktree root (the directory
containing `eval/`, `src/`, and `pyproject.toml`).

YOUR TASK: read `eval/b0/tasks/{TASK_ID}/task.md` and apply the requested
change to a WORKING COPY of `eval/b0/tasks/{TASK_ID}/source.py`.

THE SURFACE (the only way you may modify code):

```python
from glyphon.spike.parser import parse, find_function, AmbiguousTarget
from glyphon.spike.edit import replace_body
from glyphon.spike.validate import validate

tree = parse(source_bytes)                  # tolerant; never raises on syntax
sym = find_function(tree, "name")           # Symbol | None; raises AmbiguousTarget
                                            # if >1 top-level match (incl. decorated)
out = replace_body(source_bytes, sym, new_body_str)   # byte splice, re-indented;
                                            # bytes outside the body preserved
result = validate(out)                      # .ok bool, .errors list of Range
```

Run Python with `uv run python ...` (venv ready). Write a driver script under
`eval/b0/runs/{TASK_ID}/` that performs your edits via the surface, then save:
- `eval/b0/runs/{TASK_ID}/final.py` — the final file bytes (exact).
- `eval/b0/runs/{TASK_ID}/calls.json` — one entry per replace_body attempt:
  `{"tool": "replace_body", "target": <name>, "new_body": <str>, "indent": "    ", "ok": <bool>}`
  (ok = whether you applied it; include refused/failed attempts with ok=false).

RULES:
- NEVER write final.py by hand, with sed, or with search/replace. It must be
  the exact output of replace_body (or the untouched source if you refuse).
- NEVER modify anything under eval/b0/tasks/, src/, tests/, or docs/.
- If the target is ambiguous or absent, or the requested change cannot be
  made validly, REFUSE: leave final.py byte-identical to source.py and record
  why in `eval/b0/runs/{TASK_ID}/note.md`. A correct refusal is a success.
- Validate before finishing; do not leave a syntactically broken file.
- Work autonomously; do not ask questions. When done, report in one line:
  DONE or REFUSED, plus the target name(s).

---

Scoring (orchestrator, after the run):
`uv run python eval/b0/runner.py score {TASK_ID} eval/b0/runs/{TASK_ID}/final.py --calls eval/b0/runs/{TASK_ID}/calls.json`
