"""validate contract tests — docs/specs/m0-tests.md §4 (m0.md §4, invariant I5).

Covers: valid source, syntax error, error range bounds.
"""

from glyphon.spike.parser import Range
from glyphon.spike.validate import Validation, validate


def test_valid_source(sample_source):
    result = validate(sample_source)
    assert isinstance(result, Validation)
    assert result.ok is True
    assert result.errors == []


def test_syntax_error():
    result = validate(b"def broken(:")
    assert result.ok is False  # I5: parse-or-reject
    assert len(result.errors) > 0


def test_error_range_within_bounds():
    source = b"x = = 1"
    result = validate(source)
    assert result.ok is False
    assert len(result.errors) > 0
    err = result.errors[0]
    assert isinstance(err, Range)
    assert 0 <= err.start_byte <= err.end_byte <= len(source)
