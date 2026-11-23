"""Python pack contract tests — docs/specs/m1-tests.md §3 (m1.md §3.2).

Plus the CRLF / tab-indented fixture variants listed in m1-tests.md §1.
"""

import pytest

from glyphon.packs import ExtractedImport, get_pack, pack_for_path


def _extract(source: bytes):
    pack = get_pack("python")
    return pack.extract(pack.parse(source), source)


def _by_name(symbols, name_path):
    return [s for s in symbols if s.name_path == name_path]


def test_symbols_core(fixture_sources):
    symbols, _, _ = _extract(fixture_sources["pkg/core.py"])

    assert {(s.name_path, s.kind) for s in symbols} == {
        ("helper", "function"),
        ("Calc", "class"),
        ("Calc/double", "method"),
    }


def test_ranges_core(fixture_sources):
    source = fixture_sources["pkg/core.py"]
    symbols, _, _ = _extract(source)

    helper = _by_name(symbols, "helper")[0]
    assert source[helper.start_byte : helper.end_byte] == (
        b"def helper(x):\n    return x + 1"
    )
    assert source[helper.body_start : helper.body_end] == b"return x + 1"

    calc = _by_name(symbols, "Calc")[0]
    assert source[calc.start_byte : calc.end_byte] == (
        b"class Calc:\n    def double(self, x):\n        return helper(x) * 2"
    )

    double = _by_name(symbols, "Calc/double")[0]
    # body excludes the signature (and the class line)
    assert source[double.start_byte : double.end_byte].startswith(b"def double(self, x):")
    assert source[double.body_start : double.body_end] == b"return helper(x) * 2"


def test_decorated_range_includes_decorator():
    source = b"@dec\ndef f():\n    pass\n"
    symbols, _, _ = _extract(source)

    f = _by_name(symbols, "f")[0]
    assert f.kind == "function"
    assert source[f.start_byte : f.end_byte] == b"@dec\ndef f():\n    pass"
    assert source[f.body_start : f.body_end] == b"pass"


def test_refs_call(fixture_sources):
    source = fixture_sources["app.py"]
    _, refs, _ = _extract(source)

    hits = [r for r in refs if r.target_name == "helper" and r.in_symbol == "main"]
    assert len(hits) == 1
    assert hits[0].kind == "call"
    assert source[hits[0].start_byte : hits[0].end_byte] == b"helper(1)"


def test_refs_attribute(fixture_sources):
    source = fixture_sources["app.py"]
    _, refs, _ = _extract(source)

    hits = [r for r in refs if r.in_symbol == "uses_attr"]
    assert len(hits) == 1
    assert hits[0].kind == "attribute_call"
    assert hits[0].target_name == "obj.method"
    assert source[hits[0].start_byte : hits[0].end_byte] == b"obj.method()"


def test_module_level_call_has_no_in_symbol(fixture_sources):
    source = fixture_sources["app.py"] + b"\nhelper(3)\n"
    _, refs, _ = _extract(source)

    hits = [r for r in refs if r.in_symbol is None]
    assert len(hits) == 1
    assert hits[0].target_name == "helper"
    assert hits[0].kind == "call"
    assert source[hits[0].start_byte : hits[0].end_byte] == b"helper(3)"


def test_imports(fixture_sources):
    _, _, imports = _extract(fixture_sources["app.py"])

    assert imports == [
        ExtractedImport(module="pkg.core", names=["helper"], source_names=["helper"], alias=None)
    ]


def test_plain_import_with_alias():
    _, _, imports = _extract(b"import pkg.core as pc\n")

    assert imports == [ExtractedImport(module="pkg.core", names=[], source_names=[], alias="pc")]


def test_relative_import_preserves_dots():
    _, _, imports = _extract(b"from . import x\n")
    assert len(imports) == 1
    # spec allows ".x" (name folded in) or "." + names ["x"]; dots preserved
    assert (imports[0].module, imports[0].names) in [(".x", []), (".", ["x"])]

    _, _, imports = _extract(b"from .pkg import y\n")
    assert imports == [ExtractedImport(module=".pkg", names=["y"], source_names=["y"], alias=None)]


def test_tolerant_on_bad_syntax():
    symbols, refs, imports = _extract(b"def broken(:")

    # no raise; partial results are fine, shape must hold
    assert isinstance(symbols, list)
    assert isinstance(refs, list)
    assert isinstance(imports, list)


def test_registry():
    pack = get_pack("python")
    assert pack.language_id == "python"
    assert ".py" in pack.extensions

    assert pack_for_path("a.py").language_id == "python"
    assert pack_for_path("a.rs") is None
    with pytest.raises(KeyError):
        get_pack("nope")


def test_crlf_ranges(fixture_sources):
    # §1 variant: CRLF file — byte ranges must stay byte-accurate
    source = b"def f(x):\r\n    return x\r\n"
    symbols, _, _ = _extract(source)

    f = _by_name(symbols, "f")[0]
    assert source[f.start_byte : f.end_byte] == b"def f(x):\r\n    return x"
    assert source[f.body_start : f.body_end] == b"return x"


def test_tab_indented_body():
    # §1 variant: tab-indented file
    source = b"def f(x):\n\treturn x\n"
    symbols, _, _ = _extract(source)

    f = _by_name(symbols, "f")[0]
    assert source[f.start_byte : f.end_byte] == b"def f(x):\n\treturn x"
    assert source[f.body_start : f.body_end] == b"return x"
