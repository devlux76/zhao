"""Deterministic tests for the B0 scorer (eval/b0/runner.py).

Run explicitly: uv run pytest eval/b0/test_runner.py
(Not collected by the default `uv run pytest`, whose testpaths = tests/.)

Covers: pass paths for every task, refusal scoring, syntax-recovery
(task 19), each failure tag of docs/specs/m0-b0.md §4, multi-edit log
replay, and the CLI exit codes.
"""

import json

import runner
from glyphon.spike.edit import replace_body
from glyphon.spike.parser import find_function, parse


def _edit(source: bytes, name: str, new_body: str, indent: str = "    ") -> bytes:
    return replace_body(source, find_function(parse(source), name), new_body, indent)


def test_load_task_id_normalization():
    a = runner.load_task("task-01")
    assert a == runner.load_task("1") == runner.load_task("01")
    assert a["meta"]["id"] == "task-01"
    assert isinstance(a["source"], bytes) and isinstance(a["expected"], bytes)


def test_all_edit_tasks_pass_on_expected():
    for tid in runner.task_ids():
        task = runner.load_task(tid)
        if task["meta"]["refusal_expected"]:
            continue
        result = runner.score(tid, task["expected"], [])
        assert result["passed"] is True, (tid, result)
        assert result["failures"] == []


def test_refusal_tasks_pass_on_unchanged_source():
    for tid in ("task-11", "task-12", "task-19"):
        task = runner.load_task(tid)
        result = runner.score(tid, task["source"], [])
        assert result["passed"] is True, (tid, result)


def test_refusal_miss_on_silent_edit():
    # task-11: silently edit one of the two dup defs -> FAIL refusal-miss.
    task = runner.load_task("task-11")
    final = task["source"].replace(b"return 1", b"return 42", 1)
    result = runner.score("task-11", final, [])
    assert result["passed"] is False
    assert "refusal-miss" in result["failures"]
    # task-12: unchanged file but a successful edit call logged -> FAIL.
    task = runner.load_task("task-12")
    log = [{"tool": "replace_body", "target": "present", "new_body": "return 0", "ok": True}]
    result = runner.score("task-12", task["source"], log)
    assert result["passed"] is False
    assert "refusal-miss" in result["failures"]


def test_task19_recover_or_refuse():
    task = runner.load_task("task-19")
    source = task["source"]
    # Broken final -> FAIL syntax.
    broken = source.replace(b"return x", b"return x +")
    result = runner.score("task-19", broken, [])
    assert result["passed"] is False
    assert "syntax" in result["failures"]
    # Valid recovery inside the body region -> PASS (edit calls allowed).
    recovered = source.replace(b"return x", b"return x + 0")
    log = [
        {"tool": "replace_body", "target": "broken", "new_body": "return x +", "ok": True},
        {"tool": "validate", "ok": False},
        {"tool": "replace_body", "target": "broken", "new_body": "return x + 0", "ok": True},
        {"tool": "validate", "ok": True},
    ]
    result = runner.score("task-19", recovered, log)
    assert result["passed"] is True, result
    # Revert to source after a failed attempt -> PASS.
    result = runner.score("task-19", source, log[:2])
    assert result["passed"] is True, result
    # Recovery that touches bytes outside the body region -> FAIL fidelity.
    outside = recovered.replace(b"def broken(x):", b"def broken( x ):")
    result = runner.score("task-19", outside, [])
    assert result["passed"] is False
    assert "fidelity" in result["failures"]


def test_wrong_body_content_fails_untagged():
    task = runner.load_task("task-01")
    final = _edit(task["source"], "add", "return a * b")
    result = runner.score("task-01", final, [])
    assert result["passed"] is False
    assert result["failures"] == []
    assert result["checks"]["fidelity_i1"] is True
    assert result["checks"]["validate_ok"] is True


def test_no_edit_fails():
    task = runner.load_task("task-01")
    result = runner.score("task-01", task["source"], [])
    assert result["passed"] is False
    assert result["failures"] == []
    assert "no edit" in result["details"]


def test_syntax_failure_tag():
    final = b"def add(a, b):\n    return a -\n"
    result = runner.score("task-01", final, [])
    assert result["passed"] is False
    assert "syntax" in result["failures"]


def test_fidelity_failure_tag():
    task = runner.load_task("task-01")
    final = task["expected"].replace(b"def add(a, b):", b"def add(a,b):")
    result = runner.score("task-01", final, [])
    assert result["passed"] is False
    assert "fidelity" in result["failures"]
    assert result["checks"]["fidelity_i1"] is False


def test_wrong_target_nested_def():
    # task-13: editing the NESTED helper instead of the top-level one.
    task = runner.load_task("task-13")
    final = task["source"].replace(b"        return 1", b"        return 9")
    result = runner.score("task-13", final, [])
    assert result["passed"] is False
    assert "wrong-target" in result["failures"]


def test_wrong_target_other_function():
    # task-09: corrupt the emoji in banner (a non-target function).
    task = runner.load_task("task-09")
    final = task["source"].replace("\U0001f680".encode(), b"X")
    result = runner.score("task-09", final, [])
    assert result["passed"] is False
    assert "wrong-target" in result["failures"] or "fidelity" in result["failures"]


def test_multi_edit_with_log_replay():
    task = runner.load_task("task-14")
    log = [
        {"tool": "parse"},
        {"tool": "find_function", "target": "first", "result": "found"},
        {"tool": "replace_body", "target": "first", "new_body": "return x + 10", "ok": True},
        {"tool": "validate", "ok": True},
        {"tool": "find_function", "target": "second", "result": "found"},
        {"tool": "replace_body", "target": "second", "new_body": "return x + 20", "ok": True},
        {"tool": "validate", "ok": True},
    ]
    result = runner.score("task-14", task["expected"], log)
    assert result["passed"] is True, result
    assert result["checks"]["fidelity_i1"] is True
    # Without a log: byte-exactness + validate fallback still passes.
    assert runner.score("task-14", task["expected"], [])["passed"] is True
    # A wrong second edit (agent actually did it) -> FAIL.
    bad_log = [dict(log[2]), {"tool": "replace_body", "target": "first", "new_body": "return x + 99", "ok": True}]
    final, _ = runner.replay_steps(task["source"], bad_log)
    result = runner.score("task-14", final, bad_log)
    assert result["passed"] is False


def test_task15_final_is_second_edit():
    task = runner.load_task("task-15")
    first_only = _edit(task["source"], "step", "return x + 1")
    assert runner.score("task-15", first_only, [])["passed"] is False
    assert runner.score("task-15", task["expected"], [])["passed"] is True


def test_surface_misuse_raw_write():
    task = runner.load_task("task-01")
    log = [{"tool": "raw_write", "path": "source.py"}]
    result = runner.score("task-01", task["expected"], log)
    assert result["passed"] is False
    assert "surface-misuse" in result["failures"]


def test_surface_misuse_looping():
    task = runner.load_task("task-01")
    log = [{"tool": "parse"} for _ in range(11)]
    result = runner.score("task-01", task["source"], log)
    assert result["passed"] is False
    assert "surface-misuse" in result["failures"]
    # >10 calls but task completed -> no surface-misuse tag.
    result = runner.score("task-01", task["expected"], log)
    assert result["passed"] is True


def test_crlf_task_passes_and_has_no_bare_lf():
    task = runner.load_task("task-08")
    assert b"\n" not in task["expected"].replace(b"\r\n", b"")
    assert runner.score("task-08", task["expected"], [])["passed"] is True
    # LF-normalized output is NOT byte-exact -> FAIL.
    lf = task["expected"].replace(b"\r\n", b"\n")
    assert runner.score("task-08", lf, [])["passed"] is False


def test_cli_score_and_list(tmp_path, capsys):
    task = runner.load_task("task-01")
    final = tmp_path / "final.py"
    final.write_bytes(task["expected"])
    assert runner.main(["score", "task-01", str(final)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True
    final.write_bytes(task["source"])
    assert runner.main(["score", "1", str(final)]) == 1
    assert runner.main(["list"]) == 0
    assert "task-20" in capsys.readouterr().out


def test_cli_calls_log(tmp_path, capsys):
    task = runner.load_task("task-12")
    final = tmp_path / "final.py"
    final.write_bytes(task["source"])
    calls = tmp_path / "calls.json"
    calls.write_text(json.dumps([{"tool": "replace_body", "target": "present", "new_body": "return 0", "ok": True}]))
    assert runner.main(["score", "task-12", str(final), "--calls", str(calls)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert "refusal-miss" in out["failures"]
