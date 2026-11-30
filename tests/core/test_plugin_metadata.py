"""Fault-isolated pack metadata validation (PR #83 review, #82).

Every pack attribute read lives inside the per-entry discovery boundary, so
an incomplete or malformed ``BaseLanguagePack`` is recorded as one
``invalid_metadata`` error while its healthy siblings stay active.
"""

from __future__ import annotations

import pytest

from tests.core.test_plugins import (
    FakeEntryPoint,
    SyntheticPack,
    _discover,
    factory,
)


def _only_invalid_metadata_keeps_healthy(bad):
    registry = _discover(
        [
            FakeEntryPoint("bad", "pkg:bad", bad),
            FakeEntryPoint(
                "healthy",
                "pkg:h",
                factory(language_id="healthy", extensions=(".h",)),
            ),
        ]
    )
    assert list(registry.packs) == ["healthy"]
    assert [e.code for e in registry.pack_errors] == ["invalid_metadata"]
    assert registry.pack_errors[0].entry_point == "bad"


class _RaisingMetadata(SyntheticPack):
    """A pack whose named metadata attribute raises AttributeError."""

    def __init__(self, field: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._raising_field = field

    def __getattribute__(self, name: str):
        field = object.__getattribute__(self, "_raising_field")
        if name != "_raising_field" and name == field:
            raise AttributeError(name)
        return super().__getattribute__(name)


@pytest.mark.parametrize(
    "field",
    [
        "language_id",
        "display_name",
        "pack_version",
        "extract_version",
        "resolution_version",
        "extensions",
    ],
)
def test_missing_metadata_attribute_is_isolated(field):
    _only_invalid_metadata_keeps_healthy(
        _RaisingMetadata(field, language_id="bad", extensions=(".bad",))
    )


_BAD_METADATA = [
    ("language_id", ""),
    ("display_name", "   "),
    ("pack_version", ""),
    ("pack_version", 7),
    ("extract_version", ""),
    ("extract_version", None),
    ("resolution_version", "   "),
    ("extensions", ()),
    ("extensions", ("nodot",)),
]


@pytest.mark.parametrize(("field", "value"), _BAD_METADATA)
def test_invalid_metadata_value_is_isolated(field, value):
    bad = SyntheticPack()
    setattr(bad, field, value)
    _only_invalid_metadata_keeps_healthy(bad)


class _OneShotMetadataPack(SyntheticPack):
    """display_name/extensions succeed once, then raise on later access."""

    def __init__(self, **kwargs) -> None:
        object.__setattr__(self, "_live_reads", {})
        super().__init__(**kwargs)

    def __getattribute__(self, name: str):
        if name in {"display_name", "extensions"}:
            reads = object.__getattribute__(self, "_live_reads")
            reads[name] = reads.get(name, 0) + 1
            if reads[name] > 1:
                raise AssertionError(f"{name} read more than once")
        return super().__getattribute__(name)


def test_discovery_snapshots_live_metadata_exactly_once():
    pack = _OneShotMetadataPack(language_id="shot", extensions=(".shot",))

    registry = _discover([FakeEntryPoint("shot", "pkg:s", pack)])

    assert registry.pack_errors == ()
    assert list(registry.packs) == ["shot"]
    assert registry.supported_extensions() == frozenset({".shot"})
    assert registry.pack_for_path("x.shot") is pack
    assert registry.status() == {
        "packs": [
            {
                "language_id": "shot",
                "display_name": "Shot",
                "pack_version": "0.1.0",
                "extensions": [".shot"],
            }
        ],
        "pack_errors": [],
    }