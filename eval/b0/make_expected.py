"""Deterministic ground-truth generator for the B0 corpus.

For every task under eval/b0/tasks/, (re)write expected.py:
- refusal tasks (meta.refusal_expected): expected == source, byte for byte;
- edit tasks: replay meta.steps through the spike API
  (parse -> find_function -> replace_body), exactly as an agent would.

This makes the ground truth exactly derivable from fixture + meta and
guarantees it matches replace_body semantics (re-indent, line endings).
The scorer (runner.py) never writes fixtures; only this construction
script does. Stdlib + the installed glyphon spike package only.

Usage: uv run python eval/b0/make_expected.py
"""

import json
import sys
from pathlib import Path

from glyphon.spike.edit import replace_body
from glyphon.spike.parser import find_function, parse

TASKS_DIR = Path(__file__).resolve().parent / "tasks"


def ground_truth(source: bytes, meta: dict) -> bytes:
    """Replay meta.steps via the spike API; refusal tasks return source."""
    if meta["refusal_expected"]:
        return source
    current = source
    for step in meta["steps"]:
        sym = find_function(parse(current), step["target"])
        if sym is None:
            raise SystemExit(f"{meta['id']}: target {step['target']!r} not found")
        current = replace_body(
            current, sym, step["new_body"], indent=step.get("indent", "    ")
        )
    return current


def main() -> int:
    for task_dir in sorted(TASKS_DIR.iterdir()):
        if not task_dir.is_dir():
            continue
        meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
        source = (task_dir / "source.py").read_bytes()
        expected = ground_truth(source, meta)
        (task_dir / "expected.py").write_bytes(expected)
        print(f"{meta['id']}: expected.py written ({len(expected)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
