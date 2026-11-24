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


# --- M3 new-op scenarios (additive; the 10 M2 scenarios below stay frozen) --

ST_M3 = (
    b"def alpha():\n    return 1\n\n\n"
    b"def beta():\n    return 2\n\n\n"
    b"def gamma():\n    return 3\n"
)
ST_M3_OTHER = (
    b"from alpha import alpha\n\n\n"
    b"def use_it():\n    return alpha()\n"
)
ST_M3_TASKS = [
    {"id": "m3-i", "category": "insert", "navigation": False,
     "target": {"file": "alpha.py", "name_path": "alpha"},
     "instruction": "insert a delta definition after alpha",
     "checks": [{"kind": "body_contains", "file": "alpha.py", "name_path": "delta",
                 "text": "return 4"}, {"kind": "parses", "file": "alpha.py"}]},
    {"id": "m3-b", "category": "batch", "navigation": False,
     "target": {"file": "alpha.py", "name_path": "delta"},
     "instruction": "batch two edits on delta",
     "checks": [{"kind": "body_contains", "file": "alpha.py", "name_path": "delta",
                 "text": "return 41"}, {"kind": "parses", "file": "alpha.py"}]},
    {"id": "m3-t", "category": "text-edit", "navigation": False,
     "target": {"file": "alpha.py", "name_path": "beta"},
     "instruction": "change beta's return literal",
     "checks": [{"kind": "body_contains", "file": "alpha.py", "name_path": "beta",
                 "text": "return 20"}, {"kind": "parses", "file": "alpha.py"}]},
    {"id": "m3-d", "category": "delete", "navigation": False,
     "target": {"file": "alpha.py", "name_path": "gamma"},
     "instruction": "delete the no-caller gamma definition",
     "checks": [{"kind": "def_absent", "file": "alpha.py", "name_path": "gamma"},
                {"kind": "parses", "file": "alpha.py"}]},
    {"id": "m3-r", "category": "rename", "navigation": True,
     "target": {"file": "alpha.py", "name_path": "alpha"}, "files": ["other.py"],
     "instruction": "rename alpha to zeta across both files",
     "checks": [{"kind": "file_contains", "file": "alpha.py", "text": "def zeta"},
                {"kind": "file_contains", "file": "other.py", "text": "zeta()"},
                {"kind": "parses", "file": "alpha.py"},
                {"kind": "parses", "file": "other.py"}]},
]
ST_RENAME_TASK = ST_M3_TASKS[-1]


def _new_apply(tool: str, args: dict, task: str, sites: list[dict] | None = None) -> dict:
    pay = {"applied": True, "new_revision": "x", "batch_id": "b"}
    if sites is not None:
        pay["sites"] = sites
    return _rec(tool, args, pay, task=task)


def _m3_final() -> tuple[dict[str, bytes], list[dict]]:
    """Final bytes for the clean new-op run, built via the same oracle helpers
    the replay uses (deterministic, self-consistent fixture construction)."""
    s = oracle.insert_adjacent(ST_M3, "alpha", "after", "def delta():\n    return 4")
    s = oracle.batch_ops(s, "alpha.py", [
        {"op": "replace_body", "name_path": "delta", "code": "return 40"},
        {"op": "text_edit", "find": "return 40", "replace": "return 41"},
    ])
    s = oracle.text_edit(s, "return 2", "return 20")
    s = oracle.delete_definition(s, "gamma")
    off = ST_M3_OTHER.index(b"alpha()")
    sites = [
        {"file": "alpha.py", "start_byte": 4, "end_byte": 9, "kind": "definition"},
        {"file": "other.py", "start_byte": off, "end_byte": off + 5, "kind": "use"},
    ]
    state = oracle.rename_sites(
        {"alpha.py": s, "other.py": ST_M3_OTHER}, sites, "zeta", "alpha"
    )
    return state, sites


def _m3_calls(sites: list[dict]) -> list[dict]:
    return [
        _new_apply("insert_adjacent", {"path": "alpha.py", "name_path": "alpha",
                                       "position": "after",
                                       "code": "def delta():\n    return 4",
                                       "apply": True}, "m3-i"),
        _new_apply("apply_batch", {"path": "alpha.py", "ops": [
            {"op": "replace_body", "name_path": "delta", "code": "return 40"},
            {"op": "text_edit", "find": "return 40", "replace": "return 41"},
        ], "apply": True}, "m3-b"),
        _new_apply("text_edit", {"path": "alpha.py", "find": "return 2",
                                 "replace": "return 20", "apply": True}, "m3-t"),
        _new_apply("delete", {"path": "alpha.py", "name_path": "gamma",
                              "apply": True}, "m3-d"),
        _rec("where", {"name": "alpha"}, [], task="m3-r"),
        _new_apply("rename", {"path": "alpha.py", "name_path": "alpha",
                              "new_name": "zeta", "apply": True}, "m3-r", sites=sites),
    ]


def _m3_dirty() -> tuple[dict[str, bytes], list[dict]]:
    """Clean M3 final bytes plus one unexplained comment in other.py."""
    final, sites = _m3_final()
    final = dict(final)
    final["other.py"] += b"# stray\n"
    return final, sites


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
    finals = final if isinstance(final, dict) else {"alpha.py": final}
    for rel, data in finals.items():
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
    # Bug 441391b fixtures: a def-changing batch (insert + target edit) whose
    # third op edits the SIBLING body, and a method edit plus an unlogged
    # extra class-level docstring (ancestor delta outside the target range).
    smuggle_ops = [
        {"op": "insert_adjacent", "name_path": "add", "position": "after",
         "code": "def helper():\n    return 42"},
        {"op": "replace_body", "name_path": "add", "code": "return b + a"},
        {"op": "text_edit", "find": "return a - b", "replace": "return a * b"},
    ]
    batch_tasks = [{
        "id": "st-01", "category": "batch", "navigation": False,
        "target": {"file": "alpha.py", "name_path": "add"},
        "instruction": "insert a helper and make add subtract in reverse",
        "checks": [{"kind": "body_contains", "file": "alpha.py", "name_path": "add",
                    "text": "return b + a"}, {"kind": "parses", "file": "alpha.py"}],
    }]
    smuggle_final = oracle.batch_ops(ST_ALPHA, "alpha.py", smuggle_ops)
    smuggle_calls = [_new_apply("apply_batch", {"path": "alpha.py", "ops": smuggle_ops,
                                                "apply": True}, "st-01")]
    def_delta_ops = smuggle_ops[:2]
    def_delta_dirty = oracle.text_edit(
        oracle.batch_ops(ST_ALPHA, "alpha.py", def_delta_ops),
        "return a - b", "return a * b")
    def_delta_calls = [_new_apply("apply_batch",
                                  {"path": "alpha.py", "ops": def_delta_ops,
                                   "apply": True}, "st-01")]
    ancestor_extra = cls_method.replace(
        b"class Calc:\n", b'class Calc:\n    "Class doc."\n', 1)

    clean_calls = [
        _rec("where", {"name": "sub"}, [], task="st-02"),
        _rec("replace_body", {"path": "alpha.py", "name_path": "add",
                               "code": "return a - b", "apply": False},
             {"ok": True, "diff": "@@", "bytes_changed": 1}, task="st-01"),
        _apply_rec("st-01", "add", "return a - b"),
        _rec("search", {"query": "su"}, [], task="st-02"),
        _apply_rec("st-02", "sub", "return a + b"),
    ]
    # Regression: read tools return NON-EMPTY list payloads in real runs;
    # the replay must not call .get on them (crashed the M3 exit re-run).
    read_rich_calls = [
        _rec("where", {"name": "sub"},
             [{"file": "alpha.py", "name_path": "sub", "start_byte": 33, "end_byte": 64}],
             task="st-02"),
        _rec("replace_body", {"path": "alpha.py", "name_path": "add",
                               "code": "return a - b", "apply": False},
             {"ok": True, "diff": "@@", "bytes_changed": 1}, task="st-01"),
        _apply_rec("st-01", "add", "return a - b"),
        _rec("search", {"query": "su"},
             [{"file": "alpha.py", "name_path": "sub", "score": 1.0}], task="st-02"),
        _apply_rec("st-02", "sub", "return a + b"),
    ]
    scenarios = [
        # name, files, tasks, final bytes, calls, expected gates, completed ids
        ("clean_pass", {"alpha.py": ST_ALPHA}, ST_TASKS, both, clean_calls,
         {"apply_failure": True, "fidelity": True, "wrong_target": True, "navigation": True},
         {"st-01", "st-02"}),
        ("read_payload_list_clean", {"alpha.py": ST_ALPHA}, ST_TASKS, both, read_rich_calls,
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
        # Bug 441391b #2: a def-changing batch hides a sibling-body text_edit.
        # The replay and ground truth agree; only the target check can catch it.
        ("batch_text_edit_smuggle", {"alpha.py": ST_ALPHA}, batch_tasks, smuggle_final,
         smuggle_calls,
         {"apply_failure": True, "fidelity": True, "wrong_target": False, "navigation": True},
         {"st-01"}),
        # Same evasion via an UNLOGGED sibling edit: the def-key delta must not
        # suppress the body-containment check for the rest of the file.
        ("def_delta_sibling_wrong", {"alpha.py": ST_ALPHA}, batch_tasks, def_delta_dirty,
         def_delta_calls,
         {"apply_failure": True, "fidelity": False, "wrong_target": False, "navigation": True},
         {"st-01"}),
        # Bug 441391b #3: the class body changes when its method is spliced,
        # but an extra edit to the class docstring lies OUTSIDE that range.
        ("ancestor_extra_edit", {"alpha.py": ST_CLASS}, ST_CLASS_TASKS, ancestor_extra,
         [_apply_rec("st-01", "Calc/add", "return a - b")],
         {"apply_failure": True, "fidelity": False, "wrong_target": False, "navigation": True},
         {"st-01"}),
        # --- M3 new-op scenarios (additive) ---------------------------------
        # Clean replay of insert / batch / text_edit / delete / cross-file
        # rename. The oracle helpers build the expected bytes independently
        # of the scorer's replay path.
        ("m3_new_ops_clean", {"alpha.py": ST_M3, "other.py": ST_M3_OTHER},
         ST_M3_TASKS, _m3_final()[0], _m3_calls(_m3_final()[1]),
         {"apply_failure": True, "fidelity": True, "wrong_target": True, "navigation": True},
         {"m3-i", "m3-b", "m3-t", "m3-d", "m3-r"}),
        # An extra comment on other.py is not explained by any logged write.
        ("m3_new_ops_unexplained_bytes", {"alpha.py": ST_M3, "other.py": ST_M3_OTHER},
         ST_M3_TASKS, _m3_dirty()[0], _m3_calls(_m3_dirty()[1]),
         {"apply_failure": True, "fidelity": False, "wrong_target": True, "navigation": True},
         {"m3-i", "m3-b", "m3-t", "m3-d", "m3-r"}),
        # Rename site in a file not declared by the task: per-call attribution
        # must flag it even though exact-byte replay still succeeds.
        ("m3_rename_wrong_file", {"alpha.py": ST_M3, "other.py": ST_M3_OTHER,
                                  "third.py": b"alpha\n"},
         ST_M3_TASKS, dict(_m3_final()[0], **{"third.py": b"zeta\n"}),
         _m3_calls(_m3_final()[1] + [
             {"file": "third.py", "start_byte": 0, "end_byte": 5, "kind": "use"}]),
         {"apply_failure": True, "fidelity": True, "wrong_target": False, "navigation": True},
         {"m3-i", "m3-b", "m3-t", "m3-d", "m3-r"}),
    ]
    with tempfile.TemporaryDirectory(prefix="glyphon-dogfood-selftest-") as td:
        for name, files, tasks, final, calls, gates, completed in scenarios:
            root = Path(td) / name
            try:
                clone = _mk_run(root, files, final)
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