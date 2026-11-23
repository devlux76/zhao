"""Selftest for the M2.3 dogfood scorer (split from runner.py for the
repository's <=500-line rule). Synthetic fixture repos + call logs exercising
every verdict: clean pass, apply failure, fidelity violation, wrong target,
missing navigation, unlogged mutation. Expectations are the contract;
scoring was implemented red-first against them (m2-tests.md §6/§7).

`selftest(score_run)` takes the scoring function as a parameter so this
module never imports runner (no cycle when runner is __main__).
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import oracle

ST_ALPHA = b"def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
ST_TASKS = [
    {"id": "st-01", "category": "return-expression", "navigation": False,
     "target": {"file": "alpha.py", "name_path": "add"},
     "instruction": "make add subtract",
     "checks": [{"kind": "body_contains", "file": "alpha.py", "name_path": "add",
                  "text": "a - b"}, {"kind": "parses", "file": "alpha.py"}]},
    {"id": "st-02", "category": "return-expression", "navigation": True,
     "target": {"file": "alpha.py", "name_path": "sub"},
     "instruction": "the other arithmetic helper should add instead",
     "checks": [{"kind": "body_contains", "file": "alpha.py", "name_path": "sub",
                  "text": "a + b"}, {"kind": "parses", "file": "alpha.py"}]},
]


ST_CLASS = (
    b"class Calc:\n"
    b"    def add(self, a, b):\n        return a + b\n\n"
    b"    def sub(self, a, b):\n        return a - b\n"
)
ST_CLASS_TASKS = [
    {"id": "st-01", "category": "return-expression", "navigation": False,
     "target": {"file": "alpha.py", "name_path": "Calc/add"},
     "instruction": "make the method subtract",
     "checks": [{"kind": "body_contains", "file": "alpha.py", "name_path": "Calc/add",
                  "text": "a - b"}, {"kind": "parses", "file": "alpha.py"}]},
]


def _rec(tool: str, args: dict, payload: dict, is_error: bool = False,
         task: str | None = None) -> dict:
    r = {"ts": "2026-01-01T00:00:00+00:00", "tool": tool, "args": args,
         "is_error": is_error, "payload": payload}
    if task:
        r["task"] = task
    return r


def _apply_rec(task: str, name_path: str, code: str, ok: bool = True) -> dict:
    args = {"path": "alpha.py", "name_path": name_path, "code": code, "apply": True}
    if ok:
        return _rec("replace_body", args,
                    {"applied": True, "new_revision": "x", "batch_id": "b"}, task=task)
    return _rec("replace_body", args,
                {"error": {"code": "syntax_rejected", "message": "bad"}},
                is_error=True, task=task)


def _spliced(name_path: str, code: str, source: bytes = ST_ALPHA) -> bytes:
    node = oracle.unique_body(source, name_path)
    return oracle.splice(source, node.start_byte, node.end_byte, code)


def _mk_run(root: Path, files: dict[str, bytes], final: dict[str, bytes]) -> Path:
    """Synthetic run dir: clone + baseline + run.json (setup's layout)."""
    clone = root / "clone"
    clone.mkdir(parents=True)
    baseline = root / "baseline"
    for rel, data in files.items():
        p = clone / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        b = baseline / rel
        b.parent.mkdir(parents=True, exist_ok=True)
        b.write_bytes(data)
    for rel, data in final.items():
        (clone / rel).write_bytes(data)
    (root / "run.json").write_text(json.dumps({
        "repo_root": str(root / "source"), "clone": str(clone),
        "state_dir": str(root / "state"), "baseline_dir": str(baseline),
        "tasks": "selftest",
    }), encoding="utf-8")
    return clone


def selftest(score_run) -> tuple[bool, list[str]]:
    """Run every scenario against score_run; return (all_pass, lines)."""
    lines: list[str] = []
    ok = True
    both = _spliced("sub", "return a + b", _spliced("add", "return a - b"))
    only_add = _spliced("add", "return a - b")
    cls_method = _spliced("Calc/add", "return a - b", ST_CLASS)
    cls_sibling = _spliced("Calc/sub", "return a * b", cls_method)

    clean_calls = [
        _rec("where", {"name": "sub"}, [], task="st-02"),
        _rec("replace_body", {"path": "alpha.py", "name_path": "add",
                               "code": "return a - b", "apply": False},
             {"ok": True, "diff": "@@", "bytes_changed": 1}, task="st-01"),
        _apply_rec("st-01", "add", "return a - b"),
        _rec("search", {"query": "su"}, [], task="st-02"),
        _apply_rec("st-02", "sub", "return a + b"),
    ]
    scenarios = [
        # name, files, tasks, final bytes, calls, expected gates, completed ids
        ("clean_pass", {"alpha.py": ST_ALPHA}, ST_TASKS, both, clean_calls,
         {"apply_failure": True, "fidelity": True, "wrong_target": True, "navigation": True},
         {"st-01", "st-02"}),
        ("apply_failure", {"alpha.py": ST_ALPHA}, ST_TASKS, both,
         [_apply_rec("st-01", "add", "return +", ok=False)] + clean_calls,
         {"apply_failure": False, "fidelity": True, "wrong_target": True, "navigation": True},
         {"st-01", "st-02"}),
        ("fidelity_violation", {"alpha.py": ST_ALPHA}, ST_TASKS,
         only_add + b"# stray comment outside any body\n",
         [c for c in clean_calls if c.get("task") != "st-02"],
         {"apply_failure": True, "fidelity": False, "wrong_target": True, "navigation": True},
         {"st-01"}),
        ("wrong_target", {"alpha.py": ST_ALPHA}, ST_TASKS, _spliced("sub", "return a * b"),
         [_rec("where", {"name": "sub"}, [], task="st-02"),
          _apply_rec("st-01", "sub", "return a * b")],
         {"apply_failure": True, "fidelity": True, "wrong_target": False, "navigation": True},
         set()),
        ("missing_navigation", {"alpha.py": ST_ALPHA}, ST_TASKS, both,
         [_rec("inspect", {"path": "alpha.py", "name_path": "add"}, {}, task="st-01"),
          _apply_rec("st-01", "add", "return a - b"),
          _rec("outline", {"path": "alpha.py"}, {}, task="st-02"),
          _apply_rec("st-02", "sub", "return a + b")],
         {"apply_failure": True, "fidelity": True, "wrong_target": True, "navigation": False},
         {"st-01", "st-02"}),
        # Completion is byte-based (brief: "completion via its check against
        # the clone's final bytes"); the surface bypass is caught by the
        # fidelity gate, which fails the run regardless.
        ("unlogged_mutation", {"alpha.py": ST_ALPHA}, ST_TASKS, only_add, [],
         {"apply_failure": True, "fidelity": False, "wrong_target": True, "navigation": True},
         {"st-01"}),
        # Containment (found by the M2.3 exit run): editing a METHOD body
        # necessarily changes the enclosing class's body bytes. Ancestors
        # and descendants of the target are expected changes, not wrong
        # targets; unrelated siblings still fail.
        ("method_edit_clean", {"alpha.py": ST_CLASS}, ST_CLASS_TASKS, cls_method,
         [_rec("inspect", {"path": "alpha.py", "name_path": "Calc/add"}, {}, task="st-01"),
          _apply_rec("st-01", "Calc/add", "return a - b")],
         {"apply_failure": True, "fidelity": True, "wrong_target": True, "navigation": True},
         {"st-01"}),
        ("sibling_method_wrong", {"alpha.py": ST_CLASS}, ST_CLASS_TASKS, cls_sibling,
         [_apply_rec("st-01", "Calc/add", "return a - b")],
         {"apply_failure": True, "fidelity": False, "wrong_target": False, "navigation": True},
         {"st-01"}),
        # Attribution (exit-review complaint 1): a successful apply with a
        # missing or unknown task stamp bypasses the exact-target check;
        # combined with the ancestor exclusion it could hide a wrong target.
        # Any unstamped/unknown-stamped successful apply is a violation.
        ("unstamped_apply", {"alpha.py": ST_CLASS}, ST_CLASS_TASKS, cls_method,
         [_apply_rec(None, "Calc/add", "return a - b")],
         {"apply_failure": True, "fidelity": True, "wrong_target": False, "navigation": True},
         {"st-01"}),
        ("unknown_stamp_apply", {"alpha.py": ST_CLASS}, ST_CLASS_TASKS, cls_method,
         [_apply_rec("st-99", "Calc/add", "return a - b")],
         {"apply_failure": True, "fidelity": True, "wrong_target": False, "navigation": True},
         {"st-01"}),
    ]
    with tempfile.TemporaryDirectory(prefix="glyphon-dogfood-selftest-") as td:
        for name, files, tasks, final, calls, gates, completed in scenarios:
            root = Path(td) / name
            try:
                clone = _mk_run(root, files, {"alpha.py": final})
                report = score_run(clone, calls, tasks, files)
                problems = []
                if report["gates"] != gates:
                    problems.append(f"gates {report['gates']} != expected {gates}")
                got = {t["id"] for t in report["tasks"] if t["completed"]}
                if got != completed:
                    problems.append(f"completed {sorted(got)} != expected {sorted(completed)}")
                if problems:
                    ok = False
                    lines.append(f"{name} FAIL: {'; '.join(problems)}")
                else:
                    lines.append(f"{name} PASS")
            except Exception as exc:
                ok = False
                lines.append(f"{name} ERROR: {type(exc).__name__}: {exc}")
    lines.append("selftest: GREEN — all verdicts exercised" if ok
                 else "selftest: RED — scoring does not meet expectations")
    return ok, lines