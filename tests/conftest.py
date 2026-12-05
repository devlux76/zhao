"""Shared fixtures for the M0 spike test suite (docs/specs/m0-tests.md §1).

Hermetic: every store lives under pytest's tmp_path; no network, no services.
"""

import pytest


@pytest.fixture
def sample_source() -> bytes:
    """The canonical two-function sample from the test spec."""
    return (
        b"def add(a, b):\n"
        b"    return a + b\n"
        b"\n"
        b"def greet(name):\n"
        b'    return "hi " + name\n'
    )


@pytest.fixture
def tmp_db(tmp_path) -> str:
    """A fresh tmp_path-based path string for Ladybug / Qdrant local stores."""
    return str(tmp_path / "store")


@pytest.fixture(autouse=True)
def legacy_python_target(monkeypatch):
    """The legacy corpora target 3.14 explicitly; target-resolution tests opt out.

    Most fixtures intentionally contain only source files, with no packaging
    metadata. Their write/graph assertions aren't metadata-discovery tests.
    """
    monkeypatch.setenv('ZHAO_PYTHON_TARGET', '3.14')
