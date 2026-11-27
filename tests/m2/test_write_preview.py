"""write.py preview contract — docs/specs/m2-tests.md §1 (m2.md §3.1).

Red-first: zhao.write does not exist yet; this module fails collection
with ImportError until M2.1 lands. Ground truth comes from the fixture
bytes + the independent m1 live-tree oracle, never from the implementation.

Shape assumptions (flagged in the tester report):
- candidates carry tool-surface.md §1 keys {path, name_path, range}, range
  being the symbol's stored definition range [start_byte, end_byte].
- validation is the ported spike Validation: .ok + .errors (Range objects
  with start_byte/end_byte), per m2.md §2 "behavior identical".
- bytes_changed > 0 even for the length-neutral "return a - b" edit
  (m2-tests §1 pins it), so it cannot be a length delta; read as bytes
  rewritten/differing.
"""

import hashlib

from zhao.write import SpliceResult, file_revision, preview_replace_body
from m1.conftest import DUPE_BYTES, live_definitions
from m2.conftest import ARITH_BYTES

# --- encoding variants (m2-tests §1 "CRLF / tabs / UTF-8") -----------------
# Expected bytes hand-verified against the splice contract (edit-engine §4:
# dominant-ending normalization, continuation lines inherit the body line's
# whitespace prefix, I1 outside the splice) and cross-checked with the
# live-tree oracle's body ranges.

CRLF_BYTES = b"def add(a, b):\r\n    return a + b\r\n"
CRLF_EXPECTED = b"def add(a, b):\r\n    x = a + b\r\n    return x\r\n"

TABS_BYTES = b"def add(a, b):\n\treturn a + b\n"
TABS_EXPECTED = b"def add(a, b):\n\tx = a + b\n\treturn x\n"

UTF8_BYTES = (
    b"def add(a, b):\n"
    b"    return a + b\n"
    b"\n"
    b"def greet(name):\n"
    b'    return "h\xc3\xa9llo " + name  # na\xc3\xafve caf\xc3\xa9\n'
)


def _add_body_range(source: bytes) -> tuple[int, int]:
    (_s, _e, bs, be) = live_definitions(source)["add"][0]
    return bs, be


def test_clean_preview_no_mutation(repo):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = preview_replace_body(repo, "arith.py", "add", "return a - b")

    assert isinstance(res, SpliceResult)
    assert res.ok is True
    assert res.error_code is None
    assert res.candidates == []
    assert res.validation.ok is True
    assert res.validation.errors == []
    assert isinstance(res.diff, str) and res.diff.strip()
    assert "@@" in res.diff  # unified diff preview
    assert res.bytes_changed > 0
    bs, be = _add_body_range(ARITH_BYTES)
    assert res.new_source == ARITH_BYTES[:bs] + b"return a - b" + ARITH_BYTES[be:]
    assert target.read_bytes() == pre  # NO mutation on disk


def test_unknown_target(repo):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = preview_replace_body(repo, "arith.py", "no_such_fn", "return 1")

    assert res.ok is False
    assert res.error_code == "unknown_target"
    assert res.candidates == []
    assert target.read_bytes() == pre


def test_ambiguous_target_candidates(repo):
    target = repo.root / "dupe.py"
    pre = target.read_bytes()

    res = preview_replace_body(repo, "dupe.py", "twin", "return 3")

    assert res.ok is False
    assert res.error_code == "ambiguous_target"
    assert len(res.candidates) >= 2  # I2: never silently pick
    for c in res.candidates:
        assert c["path"] == "dupe.py"
        assert c["name_path"] == "twin"
        rng = c["range"]
        assert len(rng) == 2
        assert all(isinstance(x, int) for x in rng)
        assert rng[0] < rng[1]
    # the candidates are exactly the two distinct twin definitions
    expected = {(s, e) for (s, e, _bs, _be) in live_definitions(DUPE_BYTES)["twin"]}
    assert {tuple(c["range"]) for c in res.candidates} == expected
    assert target.read_bytes() == pre


def test_stale_revision_candidates(repo):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = preview_replace_body(repo, "arith.py", "add", "return a - b", revision="0" * 64)

    assert res.ok is False
    assert res.error_code == "stale_revision"
    assert res.candidates  # I3: re-resolved candidates attached
    assert any(
        c["path"] == "arith.py" and c["name_path"] == "add" for c in res.candidates
    )
    assert target.read_bytes() == pre


def test_correct_revision_pin(repo):
    rev = hashlib.sha256((repo.root / "arith.py").read_bytes()).hexdigest()

    res = preview_replace_body(repo, "arith.py", "add", "return a - b", revision=rev)

    assert res.ok is True


def test_file_revision_matches_disk(repo):
    for path in ("arith.py", "pkg/core.py"):
        digest = hashlib.sha256((repo.root / path).read_bytes()).hexdigest()
        assert file_revision(repo, path) == digest


def test_syntax_rejected_ranges(repo):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = preview_replace_body(repo, "arith.py", "add", "return +")

    assert res.ok is False
    assert res.error_code == "syntax_rejected"
    assert res.validation.ok is False  # I5: ERROR/MISSING scan
    assert res.validation.errors
    for err in res.validation.errors:
        assert isinstance(err.start_byte, int)
        assert isinstance(err.end_byte, int)
        assert 0 <= err.start_byte <= err.end_byte
    assert target.read_bytes() == pre


def test_i1_shifted_offsets(repo):
    bs, be = _add_body_range(ARITH_BYTES)

    # longer AND shorter replacements: every byte outside the body must be
    # identical, the suffix re-attached at its shifted offset (I1).
    for code in ("return a - b - 1", "return a"):
        res = preview_replace_body(repo, "arith.py", "add", code)
        assert res.ok is True
        assert res.new_source == ARITH_BYTES[:bs] + code.encode("utf-8") + ARITH_BYTES[be:]

    assert (repo.root / "arith.py").read_bytes() == ARITH_BYTES


def test_crlf_variant_preserved(build_indexed_repo):
    r = build_indexed_repo({"arith.py": CRLF_BYTES})

    res = preview_replace_body(r, "arith.py", "add", "x = a + b\nreturn x")

    assert res.ok is True
    assert res.validation.ok is True
    # CRLF dominant ending kept outside AND inside the splice; the 4-space
    # body-line prefix is outside sym.body and preserved (I1).
    assert res.new_source == CRLF_EXPECTED
    assert (r.root / "arith.py").read_bytes() == CRLF_BYTES


def test_tabs_variant_preserved(build_indexed_repo):
    r = build_indexed_repo({"arith.py": TABS_BYTES})

    res = preview_replace_body(r, "arith.py", "add", "x = a + b\nreturn x")

    assert res.ok is True
    assert res.validation.ok is True
    # tab indent unit preserved; continuation lines inherit the tab prefix
    assert res.new_source == TABS_EXPECTED
    assert (r.root / "arith.py").read_bytes() == TABS_BYTES


def test_utf8_variant_preserved(build_indexed_repo):
    r = build_indexed_repo({"arith.py": UTF8_BYTES})

    res = preview_replace_body(r, "arith.py", "add", "return a - b - 1")

    assert res.ok is True
    bs, be = _add_body_range(UTF8_BYTES)
    assert res.new_source == UTF8_BYTES[:bs] + b"return a - b - 1" + UTF8_BYTES[be:]
    # multi-byte suffix survives byte-for-byte at its shifted offset
    assert res.new_source.endswith(UTF8_BYTES[be:])
    assert (r.root / "arith.py").read_bytes() == UTF8_BYTES


def test_unindexed_file(repo):
    # exists on disk but never indexed; unsupported language; absent path
    (repo.root / "late.py").write_bytes(b"def late():\n    return 0\n")
    (repo.root / "notes.txt").write_bytes(b"not code\n")

    for path, name in (("late.py", "late"), ("notes.txt", "anything"), ("missing.py", "ghost")):
        res = preview_replace_body(repo, path, name, "return 1")
        assert res.ok is False
        assert res.error_code == "unindexed_file"


# Bug 914582b review: a body that round-trips unchanged must be a zero diff,
# even when it holds a whitespace-only line (the splice used to blank it).
WS_LINE_SOURCE = b"def add(a, b):\n    x = a\n      \n    return x + b\n"
WS_LINE_BODY = "x = a\n  \nreturn x + b"  # continuation relative to the body column


def test_unchanged_body_with_whitespace_only_line_is_zero_diff(build_indexed_repo):
    repo = build_indexed_repo({"calc.py": WS_LINE_SOURCE})
    res = preview_replace_body(repo, "calc.py", "add", WS_LINE_BODY)

    assert res.ok is True, res.validation.errors
    assert res.new_source == WS_LINE_SOURCE
    assert res.bytes_changed == 0
    assert res.diff == ""
