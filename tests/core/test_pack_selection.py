"""Pre-import pack selection and canonical entry-point names (v2, zero packs).

``zhao.packs`` entry-point names are the canonical ``language_id`` values, so
``ZHAO_ENABLED_PACKS`` / ``ZHAO_DISABLED_PACKS`` are applied to ``ep.name``
before ``entry_point.load()``: an excluded or non-selected entry point must
never be imported or executed.
"""

from __future__ import annotations

from tests.core.test_plugins import FakeEntryPoint, _discover, factory


def test_enabled_packs_filter_before_load():
    loaded: list[str] = []

    class RecordingEntryPoint(FakeEntryPoint):
        def load(self):
            loaded.append(self.name)
            return super().load()

    entries = [
        RecordingEntryPoint(
            "alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))
        ),
        RecordingEntryPoint(
            "beta",
            "pkg:b",
            error=AssertionError("a non-selected entry point must not be loaded"),
        ),
    ]
    registry = _discover(entries, ZHAO_ENABLED_PACKS="alpha")

    assert list(registry.packs) == ["alpha"]
    assert registry.pack_errors == ()
    assert loaded == ["alpha"]


def test_disabled_packs_filter_before_load():
    loaded: list[str] = []

    class RecordingEntryPoint(FakeEntryPoint):
        def load(self):
            loaded.append(self.name)
            return super().load()

    entries = [
        RecordingEntryPoint(
            "alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))
        ),
        RecordingEntryPoint(
            "beta",
            "pkg:b",
            error=AssertionError("a disabled entry point must not be loaded"),
        ),
    ]
    registry = _discover(entries, ZHAO_DISABLED_PACKS="beta")

    assert list(registry.packs) == ["alpha"]
    assert registry.pack_errors == ()
    assert loaded == ["alpha"]


def test_language_id_must_match_the_entry_point_name():
    registry = _discover(
        [
            FakeEntryPoint(
                "alpha",
                "pkg:a",
                factory(language_id="other", extensions=(".a",)),
            )
        ]
    )

    assert registry.packs == {}
    assert [error.code for error in registry.pack_errors] == ["invalid_metadata"]
    assert registry.pack_errors[0].entry_point == "alpha"