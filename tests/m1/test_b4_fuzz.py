"""B4 fidelity properties — docs/specs/m1.3.md §1 (M1 exit gate).

Continuous Hypothesis suites, derandomized, database=None, hermetic:

  (c) Incremental fuzz: random add/modify/delete sequences over a generated
      mini-repo; after EACH index run the resolution invariants, stale_files
      correctness and skip correctness are asserted.
  (d) Splice regression on the FROZEN M0 spike (glyphon.spike): I1 with
      CRLF sources, UTF-8 content outside the splice, comments adjacent to
      the body — byte-identity outside sym.body at shifted offsets.

Sections (a) I6 round-trip and (b) extraction invariants live in
m1.test_b4_properties (split for the 500-line hook limit); shared helpers
are in m1.b4_helpers.

These suites test EXISTING behavior; a failure is a real bug report, not a
property to weaken.
"""

from hypothesis import given, settings
from hypothesis import strategies as st

from glyphon.graph import init_schema, open_graph
from glyphon.indexer import index_repo, stale_files
from glyphon.spike.edit import replace_body
from glyphon.spike.parser import find_function, parse
from glyphon.spike.validate import validate
from m1.b4_helpers import (
    _B4_SETTINGS,
    _INVOCATION,
    _assert_resolution_invariants,
    _stored_ranges,
)
from m1.conftest import live_definitions, live_ts_definitions


# --- (c) incremental fuzz -----------------------------------------------------


def _fuzz_module_bytes(k: int, const: int, rename: bool = False) -> bytes:
    a = f"m{k}_f0" + ("_x" if rename else "")
    b, c = f"m{k}_f1", f"m{k}_f2"
    return (
        f"def {a}(x):\n    return x + {const}\n\n"
        f"def {b}(x):\n    return {a}(x) * 2\n\n"
        f"def {c}(x):\n    return {b}(x) + 1\n"
    ).encode("utf-8")


def _fuzz_importer_bytes(mod: str, fname: str, const: int) -> bytes:
    return (
        f"from {mod} import {fname}\n\ndef main(x):\n    return {fname}(x) + {const}\n"
    ).encode("utf-8")


def _fuzz_ts_u(const: int, rename: bool = False) -> bytes:
    name = "helper2" if rename else "helper"
    return f"export function {name}(x: number) {{ return x + {const}; }}\n".encode("utf-8")


def _fuzz_ts_v(const: int) -> bytes:
    return (
        'import { helper } from "./u";\n'
        f"export function main() {{ return helper({const}); }}\n"
    ).encode("utf-8")


@given(
    ops=st.lists(
        st.tuples(st.sampled_from(["add", "modify", "delete"]), st.integers(0, 2**31 - 1)),
        min_size=5,
        max_size=15,
    ),
    uid=st.uuids(),
)
@settings(max_examples=25, **_B4_SETTINGS)
def test_incremental_fuzz(tmp_path, ops, uid):
    n = next(_INVOCATION)
    repo = tmp_path / f"fuzz-{uid}-{n}"
    repo.mkdir()
    g = open_graph(tmp_path / f"fuzz-store-{uid}-{n}")
    init_schema(g)

    files = {
        "m0.py": _fuzz_module_bytes(0, 1),
        "m1.py": _fuzz_module_bytes(1, 2),
        "a0.py": _fuzz_importer_bytes("m0", "m0_f0", 3),
        "a1.py": _fuzz_importer_bytes("m1", "m1_f0", 4),
        "u.ts": _fuzz_ts_u(1),
        "v.ts": _fuzz_ts_v(1),
    }
    counter = 2  # next fresh module/importer index

    def sync_disk():
        on_disk = {p.name for p in repo.iterdir() if p.is_file()}
        for rel in on_disk - set(files):
            (repo / rel).unlink()
        for rel, data in files.items():
            (repo / rel).write_bytes(data)

    def check_run(indexed_state):
        """Assert skip/stale/invariant correctness for one index run."""
        # stale BEFORE the run == hash-mismatch/missing set (independent)
        expected_stale = sorted(
            rel for rel in indexed_state if rel not in files or files[rel] != indexed_state[rel]
        )
        assert stale_files(repo, g) == expected_stale
        report = index_repo(repo, g)
        exp_indexed = sum(1 for rel, b in files.items() if indexed_state.get(rel) != b)
        exp_skipped = sum(1 for rel, b in files.items() if indexed_state.get(rel) == b)
        exp_removed = len(set(indexed_state) - set(files))
        assert (report.indexed, report.skipped, report.removed) == (
            exp_indexed,
            exp_skipped,
            exp_removed,
        )
        _assert_resolution_invariants(g)
        assert stale_files(repo, g) == []
        # I6 under incremental change: stored ranges == live oracle per file
        for rel, b in files.items():
            oracle = live_ts_definitions if rel.endswith(".ts") else live_definitions
            assert _stored_ranges(g, rel) == oracle(b)
        return dict(files)

    sync_disk()
    report = index_repo(repo, g)
    assert (report.indexed, report.skipped, report.removed) == (6, 0, 0)
    _assert_resolution_invariants(g)
    indexed_state = dict(files)

    for kind, seed in ops:
        rels = sorted(files)
        if kind == "add" or not rels:
            mods = [r for r in rels if r.startswith("m") and r.endswith(".py")]
            if seed % 2 == 0 or not mods:
                rel = f"m{counter}.py"
                files[rel] = _fuzz_module_bytes(counter, seed % 7)
            else:
                mod = mods[seed % len(mods)][:-3]
                rel = f"a{counter}.py"
                files[rel] = _fuzz_importer_bytes(mod, f"{mod}_f0", seed % 5)
            counter += 1
        elif kind == "modify":
            rel = rels[seed % len(rels)]
            if rel.startswith("m") and rel.endswith(".py"):
                k = int(rel[1:-3])
                files[rel] = _fuzz_module_bytes(k, (seed % 9) + 1, rename=(seed % 3 == 0))
            elif rel.endswith(".py"):
                mod = files[rel].split(b"\n")[0].split()[1].decode()
                files[rel] = _fuzz_importer_bytes(mod, f"{mod}_f{seed % 3}", seed % 5)
            elif rel == "u.ts":
                files[rel] = _fuzz_ts_u((seed % 9) + 1, rename=(seed % 3 == 0))
            else:
                files[rel] = _fuzz_ts_v(seed % 9)
        else:  # delete
            del files[rels[seed % len(rels)]]
        sync_disk()
        indexed_state = check_run(indexed_state)


# --- (d) splice regression on the frozen M0 spike -----------------------------

_SPIKE_NAMES = ["f", "fn", "compute", "helper", "work", "task"]
_SPIKE_STMTS = ["return x", "return x + 1", "y = x * 2", "pass", "return 0"]


@st.composite
def splice_case(draw):
    """Single-function sources with CRLF/tabs variants, UTF-8 content
    OUTSIDE the splice (docstring, preceding comment, suffix function),
    comments adjacent to the body (after the colon; leading body line —
    both OUTSIDE the body block, probed), and an independent new body."""
    name = draw(st.sampled_from(_SPIKE_NAMES))
    crlf = draw(st.booleans())
    tabs = draw(st.booleans())
    unit = "\t" if tabs else "    "
    nl = "\r\n" if crlf else "\n"
    parts: list[str] = []
    if draw(st.booleans()):
        parts.append('"""Dócstring: café 日本語."""')
    if draw(st.booleans()):
        parts.append("# preceding: naïve")
    if draw(st.booleans()):
        parts.append("@dec")
    header = f"def {name}(x):"
    if draw(st.booleans()):
        header += "  # adjacent note"
    parts.append(header)
    if draw(st.booleans()):
        parts.append(unit + "# body-adjacent: 日本語")
    for s in draw(st.lists(st.sampled_from(_SPIKE_STMTS), min_size=1, max_size=2)):
        parts.append(unit + s)
    if draw(st.booleans()):
        parts.append("")
        parts.append("def after(y):")
        parts.append(unit + 'return "suffix UTF-8: naïve 日本語"')
    source = (nl.join(parts) + nl).encode("utf-8")

    stmt = st.sampled_from(_SPIKE_STMTS)
    new_body = draw(
        st.one_of(
            stmt,
            st.tuples(stmt, stmt).map(lambda p: p[0] + "\n" + p[1]),
            st.tuples(stmt, stmt).map(lambda p: "if x:\n    " + p[0] + "\n" + p[1]),
        )
    )
    if crlf and draw(st.booleans()):
        new_body = new_body.replace("\n", "\r\n")
    return source, name, new_body, crlf


@given(case=splice_case())
@settings(max_examples=60, derandomize=True, database=None, deadline=None)
def test_splice_regression_frozen_spike(case):
    """I1 on the FROZEN spike: byte-identity outside sym.body at shifted
    offsets; validate ok for valid bodies; CRLF dominance preserved."""
    source, name, new_body, crlf = case
    sym = find_function(parse(source), name)
    assert sym is not None
    out = replace_body(source, sym, new_body)

    assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
    suffix_len = len(source) - sym.body.end_byte
    assert out[len(out) - suffix_len :] == source[sym.body.end_byte :]
    assert validate(out).ok is True
    if crlf:
        assert b"\n" not in out.replace(b"\r\n", b"")
    new_sym = find_function(parse(out), name)
    assert new_sym is not None
    assert out[new_sym.body.start_byte : new_sym.body.end_byte].strip() != b""