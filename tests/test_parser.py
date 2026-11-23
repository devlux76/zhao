"""parser contract tests — docs/specs/m0-tests.md §2 (m0.md §4).

Covers: find present, find absent, ambiguity (I2), body excludes signature,
tolerant parse.
"""

import pytest
import tree_sitter

from glyphon.spike.parser import AmbiguousTarget, find_function, parse
from glyphon.spike.validate import validate


def test_find_present(sample_source):
    tree = parse(sample_source)
    sym = find_function(tree, "add")

    assert sym is not None
    assert sym.name == "add"
    assert sym.kind == "function"
    # range covers the whole definition
    whole = sample_source[sym.range.start_byte : sym.range.end_byte].strip()
    assert whole == b"def add(a, b):\n    return a + b"
    # body range covers the return statement only, not the signature
    body = sample_source[sym.body.start_byte : sym.body.end_byte].strip()
    assert body == b"return a + b"


def test_find_absent(sample_source):
    tree = parse(sample_source)
    assert find_function(tree, "nope") is None


def test_ambiguity_raises():
    source = b"def dup():\n    pass\n\ndef dup():\n    pass\n"
    tree = parse(source)
    with pytest.raises(AmbiguousTarget):
        find_function(tree, "dup")


def test_ambiguity_mixed_decorated_and_plain():
    # one @cache-decorated dup + one plain dup: counted alike (I2)
    source = b"@cache\ndef dup():\n    pass\n\ndef dup():\n    pass\n"
    tree = parse(source)
    with pytest.raises(AmbiguousTarget):
        find_function(tree, "dup")


def test_body_excludes_signature(sample_source):
    tree = parse(sample_source)
    sym = find_function(tree, "add")

    signature_end = sample_source.index(b"\n")  # end of `def add(a, b):`
    assert sym.body.start_byte > signature_end
    body = sample_source[sym.body.start_byte : sym.body.end_byte].strip()
    assert body == b"return a + b"


def test_tolerant_parse():
    tree = parse(b"def broken(:")
    assert isinstance(tree, tree_sitter.Tree)  # no raise on bad syntax
    result = validate(b"def broken(:")
    assert result.ok is False
    assert len(result.errors) > 0


def test_decorated_function_found():
    source = b"@cache\ndef cached(x):\n    return x\n"
    sym = find_function(parse(source), "cached")

    assert sym is not None
    assert sym.name == "cached"
    assert sym.kind == "function"
    # range covers the whole definition INCLUDING the decorator
    whole = source[sym.range.start_byte : sym.range.end_byte].strip()
    assert whole == b"@cache\ndef cached(x):\n    return x"
    body = source[sym.body.start_byte : sym.body.end_byte].strip()
    assert body == b"return x"
