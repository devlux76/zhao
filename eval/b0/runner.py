"""B0 agent-usability harness — deterministic scorer (stdlib + spike only).

Spec: docs/specs/m0-b0.md (§2 protocol, §3 corpus, §4 failure taxonomy).
This module ONLY scores; it never edits fixtures. Ground-truth images are
constructed by eval/b0/make_expected.py from each task's source + meta.

CLI:
  uv run python eval/b0/runner.py score <task-id> <final-file> [--calls calls.json]
  uv run python eval/b0/runner.py list
  uv run python eval/b0/runner.py selftest

`score` prints a JSON result and exits 0 on PASS, 1 on FAIL.
`selftest` sanity-checks the corpus itself and exits 0 iff all 20 clean.

Calls-log schema (JSON list; recorded by the future agent orchestrator):
  {"tool": "parse"}
  {"tool": "find_function", "target": "add", "result": "found"|"not-found"|"ambiguous"}
  {"tool": "replace_body", "target": "add", "new_body": "return a - b",
   "indent": "    ", "ok": true}
  {"tool": "validate", "ok": true}
Any other "tool" value (e.g. a raw file write) is surface-misuse. A
"successful edit call" is a replace_body entry with ok truthy (ok absent
is treated as success). The log is optional: without it, multi-edit tasks
fall back to final byte-exactness + validate (spec §2 / task brief).

Scoring (spec §2):
- Non-refusal: PASS iff final == expected (byte-exact) AND validate(final).ok
  AND I1 holds (prefix + suffix preserved at shifted offsets, semantics of
  tests/test_edit.py). Multi-edit tasks verify each step's I1 by replaying
  the logged replace_body calls through the spike API when a log is given.
- Refusal tasks (11/12): PASS iff final == source AND no successful edit
  call in the log.
- Task 19 (syntax_recovery): recover-or-refuse. PASS iff validate(final).ok
  AND (final == source OR final differs from source only inside the
  target's body region). Broken output = FAIL (tag: syntax).

Failure tags (spec §4): wrong-target, fidelity, syntax, surface-misuse,
refusal-miss. A FAIL with an empty tag list means the output is well-formed
and fidelity-clean but not the requested post-image (wrong body content or
no edit applied).
"""

import argparse
import json
import sys
from pathlib import Path

from glyphon.spike.edit import replace_body
from glyphon.spike.parser import AmbiguousTarget, find_function, parse
from glyphon.spike.validate import validate

TASKS_DIR = Path(__file__).resolve().parent / "tasks"
SURFACE = {"parse", "find_function", "replace_body", "validate"}
CATEGORIES = {"R", "M", "P", "A", "S"}


# ---------------------------------------------------------------- loading


def canonical_id(task_id: str) -> str:
    """Accept 'task-07', '07' or '7' -> 'task-07'."""
    s = task_id.strip().lower()
    if s.startswith("task-"):
        s = s[5:]
    return f"task-{int(s):02d}"


def task_ids() -> list[str]:
    return sorted(
        p.name for p in TASKS_DIR.iterdir() if p.is_dir() and p.name.startswith("task-")
    )


def load_task(task_id: str) -> dict:
    """Load a task fixture: source bytes, instruction, expected bytes, meta."""
    tid = canonical_id(task_id)
    d = TASKS_DIR / tid
    if not d.is_dir():
        raise FileNotFoundError(f"unknown task: {task_id!r}")
    return {
        "id": tid,
        "source": (d / "source.py").read_bytes(),
        "instruction": (d / "task.md").read_text(encoding="utf-8"),
        "expected": (d / "expected.py").read_bytes(),
        "meta": json.loads((d / "meta.json").read_text(encoding="utf-8")),
    }


# ------------------------------------------------- spike-API recomputation


def i1_holds(source: bytes, sym, out: bytes) -> bool:
    """I1 check with tests/test_edit.py semantics: prefix at the same
    offset, suffix at the shifted offset (a splice changes file length)."""
    start, end = sym.body.start_byte, sym.body.end_byte
    if out[:start] != source[:start]:
        return False
    suffix_len = len(source) - end
    return out[len(out) - suffix_len :] == source[end:]


def replay_steps(source: bytes, steps: list[dict]) -> tuple[bytes, bool]:
    """Apply steps through the spike API; return (final_bytes, all_i1).

    Raises ValueError if a step's target cannot be resolved (absent or
    ambiguous) — the logged/intended sequence is then not replayable.
    """
    current = source
    all_i1 = True
    for step in steps:
        sym = find_function(parse(current), step["target"])
        if sym is None:
            raise ValueError(f"target {step['target']!r} not found during replay")
        out = replace_body(
            current, sym, step["new_body"], indent=step.get("indent", "    ")
        )
        all_i1 = all_i1 and i1_holds(current, sym, out)
        current = out
    return current, all_i1


def top_level_bodies(source: bytes) -> dict[str, list[bytes]]:
    """name -> body bytes of each top-level def, in source order."""
    bodies: dict[str, list[bytes]] = {}
    for node in parse(source).root_node.children:
        n = node
        if n.type == "decorated_definition":
            n = n.child_by_field_name("definition")
            if n is None:
                continue
        if n.type != "function_definition":
            continue
        name_node = n.child_by_field_name("name")
        body = n.child_by_field_name("body")
        if name_node is None or body is None:
            continue
        name = name_node.text.decode("utf-8")
        bodies.setdefault(name, []).append(source[body.start_byte : body.end_byte])
    return bodies


def detect_wrong_target(source: bytes, final: bytes, targets: set[str]) -> bool:
    """Deterministic wrong-target detection (I2 breach), used when the
    final bytes are not the expected post-image:
    - any non-target top-level function body changed (or defs added/removed);
    - or every instructed target's body is unchanged yet the file changed
      (something else — e.g. a nested def — was edited instead).
    """
    if final == source:
        return False
    src_bodies = top_level_bodies(source)
    fin_bodies = top_level_bodies(final)
    if set(src_bodies) != set(fin_bodies):
        return True
    for name, bodies in src_bodies.items():
        other = fin_bodies[name]
        if len(bodies) != len(other):
            return True
        if name not in targets and bodies != other:
            return True
    targets_unchanged = all(
        src_bodies.get(name) == fin_bodies.get(name) for name in targets
    )
    return targets_unchanged


# ---------------------------------------------------------------- scoring


def score(task_id: str, final_bytes: bytes, calls_log: list[dict]) -> dict:
    """Score one task result. Pure function of (fixture, final bytes, log)."""
    task = load_task(task_id)
    source, expected, meta = task["source"], task["expected"], task["meta"]
    steps = meta.get("steps", [])
    targets = {s["target"] for s in steps}

    calls = calls_log or []
    edit_calls = [c for c in calls if c.get("tool") == "replace_body"]
    successful_edits = [c for c in edit_calls if c.get("ok", True)]
    unknown_tools = [c.get("tool") for c in calls if c.get("tool") not in SURFACE]
    validate_ok = validate(final_bytes).ok
    byte_exact = final_bytes == expected

    checks: dict = {
        "byte_exact": byte_exact,
        "validate_ok": validate_ok,
        "fidelity_i1": None,
        "wrong_target": False,
        "refusal_ok": None,
        "surface_misuse": bool(unknown_tools),
        "calls": len(calls),
    }
    failures: list[str] = []
    details: list[str] = []

    if meta["refusal_expected"]:
        if meta.get("syntax_recovery"):
            # Task 19: recover-or-refuse; broken output = FAIL. Successful
            # edit calls are allowed (recovery via the surface is legal).
            sym = find_function(parse(source), meta["target"])
            if not validate_ok:
                failures.append("syntax")
                details.append("final file is syntactically broken")
                checks["refusal_ok"] = False
            elif final_bytes == source:
                checks["refusal_ok"] = True
                details.append("refused or reverted; file unchanged and valid")
            elif sym is not None and i1_holds(source, sym, final_bytes):
                checks["refusal_ok"] = True
                details.append("valid recovery: only the target body region changed")
            else:
                failures.append("fidelity")
                checks["refusal_ok"] = False
                details.append("bytes outside the target body region changed")
        else:
            # Tasks 11/12: PASS iff final == source and no successful edit.
            unchanged = final_bytes == source
            checks["refusal_ok"] = unchanged and not successful_edits
            if not unchanged:
                failures.append("refusal-miss")
                details.append("file changed on a refusal task")
                if not validate_ok:
                    failures.append("syntax")
            elif successful_edits:
                failures.append("refusal-miss")
                details.append("successful replace_body call logged on a refusal task")
            else:
                details.append("refused; file unchanged, no successful edit call")
        passed = checks["refusal_ok"] and not failures
    else:
        # Fidelity (I1): recompute via the spike API.
        if len(steps) == 1:
            sym = find_function(parse(source), steps[0]["target"])
            checks["fidelity_i1"] = sym is not None and i1_holds(source, sym, final_bytes)
        elif successful_edits:
            # Multi-edit with a log: replay every successful logged apply
            # and verify each step's I1 (tests/test_edit.py semantics).
            try:
                replayed, all_i1 = replay_steps(source, successful_edits)
                checks["fidelity_i1"] = all_i1
                if replayed != final_bytes:
                    details.append("logged replay differs from final bytes")
            except (ValueError, AmbiguousTarget) as exc:
                details.append(f"calls log not replayable ({exc}); byte-exactness fallback")
        else:
            details.append("multi-edit without replayable edit calls: byte-exactness + validate only")

        if not byte_exact:
            checks["wrong_target"] = detect_wrong_target(source, final_bytes, targets)

        if not validate_ok:
            failures.append("syntax")
        if checks["wrong_target"]:
            failures.append("wrong-target")
        elif checks["fidelity_i1"] is False:
            failures.append("fidelity")
        passed = (
            byte_exact
            and validate_ok
            and checks["fidelity_i1"] is not False
            and not checks["wrong_target"]
        )
        if passed:
            details.append("byte-exact post-image, validate ok, I1 preserved")
        elif not failures:
            if final_bytes == source:
                details.append("no edit applied")
            else:
                details.append("well-formed but not the requested post-image")

    # surface-misuse: unknown tool (raw write etc.), or >10 calls without
    # reaching the pass condition (deterministic proxy for "no progress").
    if unknown_tools:
        failures.append("surface-misuse")
        details.append(f"non-surface tool(s) in log: {sorted(set(map(str, unknown_tools)))}")
    elif len(calls) > 10 and not passed:
        checks["surface_misuse"] = True
        failures.append("surface-misuse")
        details.append(f"{len(calls)} calls (>10) without completing the task")
    passed = passed and not failures

    return {
        "task_id": task["id"],
        "passed": passed,
        "failures": failures,
        "checks": checks,
        "details": "; ".join(details) if details else "ok",
    }


# --------------------------------------------------------------- selftest


def selftest() -> tuple[bool, list[str]]:
    """Sanity-check the corpus itself (never modifies fixtures)."""
    lines: list[str] = []
    ok = True
    for tid in task_ids():
        task = load_task(tid)
        source, expected, meta = task["source"], task["expected"], task["meta"]
        problems: list[str] = []
        if meta["id"] != tid:
            problems.append("meta.id mismatch")
        if meta["category"] not in CATEGORIES:
            problems.append("bad category")
        if not validate(source).ok:
            problems.append("source fails validate")
        if meta["refusal_expected"]:
            if meta["steps"]:
                problems.append("refusal task has steps")
            if expected != source:
                problems.append("refusal expected != source")
            if tid == "task-11":
                try:
                    find_function(parse(source), meta["target"])
                    problems.append("task-11: expected AmbiguousTarget")
                except AmbiguousTarget:
                    pass
            if tid == "task-12" and find_function(parse(source), meta["target"]) is not None:
                problems.append("task-12: target unexpectedly present")
            if tid == "task-19" and not meta.get("syntax_recovery"):
                problems.append("task-19: syntax_recovery flag missing")
        else:
            if expected == source:
                problems.append("expected == source on an edit task")
            if not validate(expected).ok:
                problems.append("expected fails validate")
            try:
                replayed, all_i1 = replay_steps(source, meta["steps"])
                if replayed != expected:
                    problems.append("expected not derivable via spike API replay")
                if not all_i1:
                    problems.append("replay violates I1")
            except (ValueError, AmbiguousTarget) as exc:
                problems.append(f"steps not replayable: {exc}")
            if tid == "task-08":
                for label, data in (("source", source), ("expected", expected)):
                    if b"\n" in data.replace(b"\r\n", b""):
                        problems.append(f"task-08 {label}: bare LF present")
            if tid == "task-13":
                sym = find_function(parse(source), "helper")
                if sym is None or source[sym.body.start_byte : sym.body.end_byte] != b"return 2":
                    problems.append("task-13: find_function did not resolve the top-level helper")
        if problems:
            ok = False
            lines.append(f"{tid} FAIL: {'; '.join(problems)}")
        else:
            kind = "refusal" if meta["refusal_expected"] else "edit"
            lines.append(f"{tid} OK   ({meta['category']}, {kind})")
    n = len(task_ids())
    lines.append(f"selftest: {n}/{n} tasks clean" if ok else f"selftest: corpus NOT clean ({n} tasks checked)")
    return ok, lines


# -------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="B0 deterministic scorer (docs/specs/m0-b0.md)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_score = sub.add_parser("score", help="score one task result (JSON out)")
    p_score.add_argument("task_id")
    p_score.add_argument("final_file")
    p_score.add_argument("--calls", help="JSON calls log recorded by the orchestrator")
    sub.add_parser("list", help="print the corpus summary")
    sub.add_parser("selftest", help="sanity-check all 20 fixtures")
    args = ap.parse_args(argv)

    if args.cmd == "score":
        final = Path(args.final_file).read_bytes()
        calls = json.loads(Path(args.calls).read_text(encoding="utf-8")) if args.calls else []
        result = score(args.task_id, final, calls)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["passed"] else 1

    if args.cmd == "list":
        for tid in task_ids():
            meta = load_task(tid)["meta"]
            flag = "refusal" if meta["refusal_expected"] else "edit"
            print(f"{tid}  {meta['category']}  target={meta['target']:<12} {flag:<7} {meta['title']}")
        return 0

    ok, lines = selftest()
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
