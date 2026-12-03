"""Module attribute calls are not dynamic method dispatch (over-match fix)."""

from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)

from zhao.dynamic_callers import possible_method_callers
from zhao.write import preview_delete

JOB = (
    b"class Job:\n"
    b"    def run(self):\n"
    b"        return 1\n"
    b"    def join(self):\n"
    b"        return 2\n"
)

CALLER = (
    b"def go(j):\n"
    b"    return j.run()\n"
    b"\n"
    b"def go2(obj):\n"
    b"    return obj.run()\n"
    b"\n"
    b"class Caller:\n"
    b"    def r(self):\n"
    b"        return self.box.run()\n"
)

MODULE_CALLS = (
    b"import subprocess\n"
    b"\n"
    b"subprocess.run(['echo', 'hi'])\n"
    b"\n"
    b"from os import path\n"
    b"\n"
    b"path.join('a', 'b')\n"
)


def _repo(build_indexed_repo):
    return build_indexed_repo({
        "job.py": JOB,
        "caller.py": CALLER,
        "module_calls.py": MODULE_CALLS,
    })


def test_import_bound_qualifiers_are_not_possible_method_callers(build_indexed_repo):
    repo = _repo(build_indexed_repo)
    assert {
        c["target_name"]
        for c in possible_method_callers(repo, "job.py", "Job/run")
    } == {"j.run", "obj.run", "self.box.run"}
    # `path.join` is a module attribute call, not a caller of Job/join.
    assert possible_method_callers(repo, "job.py", "Job/join") == []


def test_delete_still_refuses_for_real_dynamic_callers(build_indexed_repo):
    repo = _repo(build_indexed_repo)
    result = preview_delete(repo, "job.py", "Job/run")
    assert result.error_code == "has_callers"
    assert {(c["file"], c["target_name"]) for c in result.callers} == {
        ("caller.py", "j.run"),
        ("caller.py", "obj.run"),
        ("caller.py", "self.box.run"),
    }
