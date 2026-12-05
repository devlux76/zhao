"""trail: seeded personalized-PageRank reading list packed into a char budget."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from zhao import embedder, nav, store, trail, vectors
from zhao.plugins import PackInfo, PackRegistry
from zhao.sdk import CALL_REF_KIND, BaseLanguagePack, ExtractedRef, ExtractedSymbol

FILES = {
    "a.py": "def lex():\n    return 1\n\n\ndef parse():\n    return lex()\n",
    "b.py": "def render():\n    return 2\n",
    "c.py": "def run():\n    return parse()\n",
    "big.py": "def big():\n" + "".join(f"    x{i} = {i}\n" for i in range(30)) + "    return 0\n\n\ndef small():\n    return 1\n",
}


class PyPack(BaseLanguagePack):
    """Name-matching metadata only: the fixture writes symbols directly, no parsing."""

    language_id = "python"
    display_name = "Python"
    extensions = (".py",)

    def parse(self, *args: object) -> None:
        raise NotImplementedError

    def extract(self, *args: object) -> None:
        raise NotImplementedError

    def analyze(self, *args: object) -> None:
        raise NotImplementedError

    def definition_name_range(self, *args: object) -> None:
        raise NotImplementedError

    def reference_name_node(self, *args: object) -> None:
        raise NotImplementedError


class FakeClient:
    """Injected embedder: answers every query with one fixed vector."""

    def __init__(self, vector: list[float]) -> None:
        self.vector = vector

    def query(self, text: str) -> list[float]:
        return self.vector


class DownClient:
    def query(self, text: str) -> list[float]:
        raise embedder.EmbeddingError("unavailable", "endpoint down")


def unit(axis: int) -> list[float]:
    vec = [0.0] * embedder.DIMS
    vec[axis] = 1.0
    return vec


def extract(source: str) -> tuple[list[ExtractedSymbol], list[ExtractedRef]]:
    """One symbol per top-level ``def``; every ``name(`` in a body is a call from it."""
    symbols = []
    for match in re.finditer(r"^def (\w+)", source, re.MULTILINE):
        end = source.find("\n\n", match.start())
        end = len(source) if end < 0 else end
        body = source.index("\n", match.start()) + 1
        symbols.append(ExtractedSymbol(match.group(1), "function", match.start(), end, body, end))
    refs = []
    for match in re.finditer(r"(?<!def )\b(\w+)\(", source):
        owners = [sym for sym in symbols if sym.start_byte < match.start()]
        if owners:
            refs.append(ExtractedRef(match.group(1), CALL_REF_KIND, match.start(), match.end(), owners[-1].name_path))
    return symbols, refs


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[nav.Repo]:
    root = tmp_path / "repo"
    root.mkdir()
    graph, _ = store.open_store(tmp_path / "g")
    parsed = {}
    for rel, source in FILES.items():
        (root / rel).write_text(source)
        parsed[rel] = extract(source)
    by_name = {}
    for rel, (symbols, _) in parsed.items():
        for sym in symbols:
            by_name[sym.name_path] = store.symbol_id(rel, sym)
    for rel, source in FILES.items():
        symbols, refs = parsed[rel]
        sha = hashlib.sha256(source.encode()).hexdigest()
        store.replace_file(graph, rel, "python", sha, 1, symbols, refs, [],
                           lambda path, ref: by_name.get(ref.target_name), lambda m: None)
    active = nav.Repo(store=graph, root=root, store_path=tmp_path / "g",
                      journal_path=tmp_path / "j.json", embed=None)
    yield active
    store.close_store(graph)


@pytest.fixture
def reg() -> PackRegistry:
    pack = PyPack()
    info = PackInfo(pack.language_id, pack.display_name, "0", pack.extensions)
    return PackRegistry({pack.language_id: pack}, (), infos={pack.language_id: info})


def symbol_id(repo: nav.Repo, name: str) -> int:
    return int(store.rows(repo.store, "MATCH (s:Symbol) WHERE s.name_path = $n RETURN s.id", {"n": name})[0][0])


def names(result: dict) -> list[str]:
    return [item["name_path"] for item in result["items"]]


def test_names_seed_walk_reaches_callee_and_caller_not_unrelated(repo, reg) -> None:
    result = trail.trail(repo, "investigate the output", names=["parse"], pack_registry=reg)

    assert result["mode"] == "names-only"
    assert {"parse", "lex", "run"} <= set(names(result))
    assert "render" not in names(result)


def test_identifiers_in_task_text_seed_the_walk(repo, reg) -> None:
    result = trail.trail(repo, "Traceback (most recent call last) ... in parse", pack_registry=reg)

    assert symbol_id(repo, "parse") in result["seeds"]["identifiers"]
    assert "parse" in names(result)


def test_file_seeds_restrict_the_walk(repo, reg) -> None:
    result = trail.trail(repo, "anything", files=["b.py"], pack_registry=reg)

    assert result["seeds"]["files"] == [symbol_id(repo, "render")]
    assert names(result) == ["render"]


def test_file_seed_outside_the_root_is_refused(repo, reg) -> None:
    with pytest.raises(nav.NavError) as raised:
        trail.trail(repo, "anything", files=["../outside.py"], pack_registry=reg)

    assert raised.value.code == "outside_active_root"


def test_prose_words_are_not_identifier_seeds(repo, reg) -> None:
    """Common words must not seed fuzzy name matches that outrank vector hits (Q9)."""
    task = "investigate why the parse output is wrong"
    assert trail._identifiers(task) == []

    result = trail.trail(repo, task, pack_registry=reg)

    assert result["seeds"]["identifiers"] == []
    assert result["items"] == []


def test_identifier_shapes_and_stack_frames_are_seeds() -> None:
    assert trail._identifiers("fix parse_header and PageRank in Mod.fun") == [
        "parse_header", "PageRank", "Mod.fun",
    ]
    assert trail._identifiers('Traceback...\n  File "a.py", line 2, in parse') == ["parse"]
    # Prose "in" does not turn the next word into a frame name.
    assert trail._identifiers("the bug is in the middle") == []


def test_vector_seeding_ranks_the_targeted_symbol_first(repo, reg) -> None:
    vectors.upsert(repo.store, embedder.CONTRACT, [
        (symbol_id(repo, "parse"), "h-parse", unit(0)),
        (symbol_id(repo, "lex"), "h-lex", unit(1)),
        (symbol_id(repo, "render"), "h-render", unit(2)),
    ])

    result = trail.trail(repo, "something vague", client=FakeClient(unit(0)), k=1, pack_registry=reg)

    assert result["mode"] == "hybrid"
    assert result["seeds"]["vector"] == [symbol_id(repo, "parse")]
    assert names(result)[0] == "parse"
    assert result["embedded"] == {"done": 3, "total": 6}


def test_embedding_error_falls_back_to_names_only(repo, reg) -> None:
    result = trail.trail(repo, "anything", names=["parse"], client=DownClient(), pack_registry=reg)

    assert result["mode"] == "names-only"
    assert result["seeds"]["vector"] == []
    assert "parse" in names(result)


def test_packed_text_respects_budget_and_uses_both_forms(repo, reg) -> None:
    result = trail.trail(repo, "anything", names=["big", "small"], budget=100, pack_registry=reg)

    assert len(result["trail"]) <= 100 * 4
    assert {item["form"] for item in result["items"]} == {"full", "signature"}
    listed = names(result)
    assert len(listed) == len(set(listed))


def test_a_large_body_is_downgraded_to_its_signature(repo, reg) -> None:
    """One body over the full-body share must not crowd out the signatures (C3)."""
    result = trail.trail(repo, "anything", names=["big"], budget=100, pack_registry=reg)

    assert [item["form"] for item in result["items"]] == ["signature"]
    assert "x29 = 29" not in result["trail"]
    assert len(result["trail"]) <= 100 * 4


def test_full_bodies_never_emit_the_same_lines_twice(repo, reg) -> None:
    result = trail.trail(repo, "anything", names=["parse", "lex", "run"], budget=4000, pack_registry=reg)

    spans = [(i["file"], i["start"], i["end"]) for i in result["items"] if i["form"] == "full"]
    for n, (file_a, lo_a, hi_a) in enumerate(spans):
        for file_b, lo_b, hi_b in spans[n + 1:]:
            assert not (file_a == file_b and lo_a <= hi_b and lo_b <= hi_a)
