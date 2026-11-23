"""search() FTS fix — docs/specs/m2-tests.md §3 (m2.md §3.3, carryover
831189b).

Targets the EXISTING read.search: BEHAVIORAL red on current code (probed
on ladybug 0.22.3: 'service' and 'Service' both return [] because read.py
wildcard-expands every token and wildcards miss capitalized terms; 'u1'
and 'u1*' return every symbol EXCEPT u1 — digit-split garbage). The
lowercase-prefix and mixed-case-prefix cases already pass today and guard
against regressions from the fix.

Fixture ground truth (hand-verified + probed): 6 symbols — Service
(svc.py, no methods), helper / u1 / parseURL (util.py), alpha / beta
(other.py). 'service' can only match Service; 'u1' only u1; 'parse' only
parseURL; 'help' only helper.
"""

import pytest

from glyphon.indexer import index_repo
from glyphon.read import activate_repo, search

SEARCH_SOURCES = {
    "svc.py": b"class Service:\n    pass\n",
    "util.py": (
        b"def helper(x):\n"
        b"    return x + 1\n"
        b"\n"
        b"def u1(x):\n"
        b"    return x\n"
        b"\n"
        b"def parseURL(s):\n"
        b"    return s\n"
    ),
    "other.py": b"def alpha():\n    return 0\n\ndef beta():\n    return 0\n",
}


@pytest.fixture
def search_repo(tmp_path):
    root = tmp_path / "searchproj"
    for rel, data in SEARCH_SOURCES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    r = activate_repo(root, state_dir=tmp_path / "search-state")
    index_repo(root, r.graph)
    return r


def test_capitalized_findable_both_cases(search_repo):
    lower = search(search_repo, "service")
    assert lower
    assert lower[0]["name_path"] == "Service"  # ranked first

    upper = search(search_repo, "Service")
    assert upper
    assert upper[0]["name_path"] == "Service"


def test_lowercase_prefix_helper(search_repo):
    hits = search(search_repo, "help")

    assert hits
    assert hits[0]["name_path"] == "helper"


def test_digit_token_exact_only_u1(search_repo):
    hits = search(search_repo, "u1")

    assert hits
    assert {h["name_path"] for h in hits} == {"u1"}  # exact; NOT every doc


def test_digit_wildcard_treated_exact(search_repo):
    hits = search(search_repo, "u1*")

    assert hits
    # digit-bearing token: '*' dropped, matched as-is — no wildcard garbage
    assert {h["name_path"] for h in hits} == {"u1"}


def test_mixed_case_prefix_parseurl(search_repo):
    hits = search(search_repo, "parse")

    assert hits
    assert hits[0]["name_path"] == "parseURL"
