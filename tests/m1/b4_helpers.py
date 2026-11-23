"""Shared helpers for the B4 fidelity suites (docs/specs/m1.3.md §1).

Moved verbatim out of test_b4_properties.py when it was split into
m1.test_b4_properties (sections a/b) and m1.test_b4_fuzz (sections c/d)
for the 500-line hook limit. _INVOCATION is shared by both suites so
retry dirs stay unique across them.
"""

import itertools
import re

from hypothesis import HealthCheck
from hypothesis import strategies as st

from glyphon.graph import init_schema, open_graph
from glyphon.indexer import index_repo
from m1.conftest import rows

# Per-invocation suffix: Hypothesis replays/shrinks examples with the same
# drawn values, so drawn ids alone cannot name fresh dirs on retry.
_INVOCATION = itertools.count()

_B4_SETTINGS = dict(
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


# --- shared helpers ----------------------------------------------------------


def _index_single(tmp_path, uid, rel: str, source: bytes):
    """Fresh hermetic repo + graph holding exactly one indexed file."""
    n = next(_INVOCATION)
    repo = tmp_path / f"b4-{uid}-{n}"
    repo.mkdir()
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(source)
    g = open_graph(tmp_path / f"b4-store-{uid}-{n}")
    init_schema(g)
    index_repo(repo, g)
    return repo, g


def _stored_ranges(g, rel: str) -> dict:
    stored: dict = {}
    for name_path, start, end, body_start, body_end in rows(
        g,
        "MATCH (s:Symbol) WHERE s.file = $f "
        "RETURN s.name_path, s.start_byte, s.end_byte, s.body_start, s.body_end",
        {"f": rel},
    ):
        stored.setdefault(name_path, []).append((start, end, body_start, body_end))
    return {k: sorted(v) for k, v in stored.items()}


def _assert_ranges_match(source: bytes, stored: dict, expected: dict) -> None:
    """I6: EVERY stored range equals the live-tree oracle's range; body ⊆
    definition; all ranges within the source bounds."""
    assert stored == expected
    for ranges in stored.values():
        for sb, eb, bs, be in ranges:
            assert 0 <= sb <= eb <= len(source)
            assert sb <= bs <= be <= eb


def _assert_resolution_invariants(g) -> None:
    """m1.md §3.4 / m1.2.md §5: no USES to a nonexistent symbol;
    resolved=true ⇔ a USES edge exists."""
    resolved = {r[0] for r in rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN r.id")}
    with_uses = {r[0] for r in rows(g, "MATCH (r:Ref)-[:USES]->() RETURN DISTINCT r.id")}
    assert resolved == with_uses
    assert rows(g, "MATCH ()-[e:USES]->() RETURN count(e)")[0][0] == rows(
        g, "MATCH (:Ref)-[e:USES]->(:Symbol) RETURN count(e)"
    )[0][0]


def _finalize(draw, lines: list[str]) -> bytes:
    """Encoding variants: optional tab indentation (4 spaces -> 1 tab) and
    optional CRLF line endings, then UTF-8 encode."""
    if draw(st.booleans()):
        lines = [
            re.sub(r"^ +", lambda m: "\t" * (len(m.group(0)) // 4), ln) for ln in lines
        ]
    text = "\n".join(lines) + "\n"
    if draw(st.booleans()):
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8")