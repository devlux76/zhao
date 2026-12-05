"""Regression for #46: preview diffs must be valid unified patches at EOF.

The preview used ``str.splitlines`` and joined ``difflib`` records directly.
That splits on CR/CRLF/Unicode separators (not just physical LF) and glues a
final line without LF onto the next record (``-end+end``), which ``git apply``
rejects as a corrupt patch. Ground truth here is a REAL ``git apply -p0``
round trip against the pre-image, not the formatter's own output.
"""

import subprocess

import pytest

from zhao.rename import preview_rename
from zhao.write import _unified_diff, preview_text_edit
from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)


def _apply(tmp_path, files, diff):
    """Apply ``diff`` (paths are repo-relative) to a scratch copy of ``files``."""
    work = tmp_path / "apply"
    for name, data in files.items():
        target = work / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    result = subprocess.run(
        ["git", "apply", "-p0", "-"],
        cwd=work,
        input=diff.encode("utf-8"),
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    return {name: (work / name).read_bytes() for name in files}


def test_issue_46_missing_final_lf_keeps_records_separate():
    """The reflection.ex shape: old ends ``...end``, new ends ``...end\\n``."""
    diff = _unified_diff("reflection.ex", b"  end\nend", b"  end\nend\n")

    assert "-end\n\\ No newline at end of file\n+end\n" in diff
    assert "-end+end" not in diff


CASES = [
    pytest.param(
        b"def f():\n    return 1",
        "    return 1",
        "    return 1\n",
        b"def f():\n    return 1\n",
        1,
        id="add-final-lf",
    ),
    pytest.param(
        b"def f():\n    return 1\n",
        "    return 1\n",
        "    return 1",
        b"def f():\n    return 1",
        1,
        id="remove-final-lf",
    ),
    pytest.param(
        b"def f():\n    return 1",
        "return 1",
        "return 2",
        b"def f():\n    return 2",
        2,
        id="both-ends-changed",
    ),
    pytest.param(
        b"x = 1\ny = 2",
        "x = 1",
        "x = 9",
        b"x = 9\ny = 2",
        1,
        id="shared-eof-context",
    ),
    pytest.param(
        b"def f():\r\n    a = 1\n    return a",
        "return a",
        "return a + 1",
        b"def f():\r\n    a = 1\n    return a + 1",
        2,
        id="mixed-crlf",
    ),
    pytest.param(
        "def f():\n    # a\u2028b\n    return 1".encode(),
        "return 1",
        "return 2",
        "def f():\n    # a\u2028b\n    return 2".encode(),
        2,
        id="unicode-separator-content",
    ),
    pytest.param(
        b"def f():\n    # a\r    # b\n    return 1",
        "return 1",
        "return 2",
        b"def f():\n    # a\r    # b\n    return 2",
        2,
        # Both CR-separated logical lines remain comments, so the fixture
        # passes Python validation while still exercising raw CR in a diff.
        id="lone-cr-content",
    ),
]


@pytest.mark.parametrize(("old", "find", "replace", "new", "markers"), CASES)
def test_preview_text_edit_diff_applies(build_indexed_repo, tmp_path, old, find, replace, new, markers):
    repo = build_indexed_repo({"mod.py": old})

    preview = preview_text_edit(repo, "mod.py", find, replace)

    assert preview.ok is True
    assert preview.new_source == new
    assert preview.diff.count("\\ No newline at end of file\n") == markers
    assert _apply(tmp_path, {"mod.py": old}, preview.diff) == {"mod.py": new}


RENAME_SOURCES = {
    "arith.py": b"def add(a, b):\n    return a + b",
    "caller.py": b"from arith import add\n\ndef use_add():\n    return add(1, 2)",
}


def test_rename_multifile_diff_is_sorted_and_applies(build_indexed_repo, tmp_path):
    """_diff_all shares the writer formatter: sorted headers, EOF markers."""
    repo = build_indexed_repo(RENAME_SOURCES)

    preview = preview_rename(repo, "arith.py", "add", "triple")

    assert preview.ok is True
    diff = preview.diff
    assert diff.index("--- arith.py\n") < diff.index("--- caller.py\n")
    assert diff.count("--- arith.py\n") == 1
    assert diff.count("--- caller.py\n") == 1
    # arith.py keeps its last line as shared EOF context (1 marker);
    # caller.py rewrites its last line on both sides (2 markers).
    assert diff.count("\\ No newline at end of file\n") == 3
    applied = _apply(tmp_path, RENAME_SOURCES, diff)
    assert applied == preview.new_sources