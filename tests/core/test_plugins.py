"""Plugin discovery, fault isolation and SDK helper contracts (v2, zero packs)."""

from __future__ import annotations

import concurrent.futures
import threading
from types import SimpleNamespace

from zhao.plugins import (
    PackRegistry,
    discover_packs,
    get_pack,
    pack_for_extension,
    pack_for_path,
    reset_registry,
    supported_extensions,
)
from zhao.sdk import (
    PACK_API_VERSION,
    Analysis,
    BaseLanguagePack,
    Extraction,
    ThreadLocalParser,
)
from zhao.sdk_testing import assert_conformance, check_metadata


class _Bindings:
    module_defs: dict[str, int] = {}
    module_other: dict[str, int] = {}
    functions: list = []
    classes: list = []


class SyntheticPack(BaseLanguagePack):
    """Minimal valid pack; usable as an entry-point factory."""

    def __init__(
        self,
        language_id: str = "synthetic",
        extensions: tuple[str, ...] = (".syn",),
        *,
        display_name: str | None = None,
        api_version: int = PACK_API_VERSION,
    ) -> None:
        self.language_id = language_id
        self.display_name = display_name or language_id.title()
        self.extensions = extensions
        self.api_version = api_version

    def parse(self, path: str, source: bytes):
        return SimpleNamespace(path=path, source=source, root_node=None)

    def extract(self, tree, source: bytes) -> Extraction:
        return Extraction((), (), ())

    def analyze(self, tree) -> Analysis:
        return Analysis(bindings=_Bindings(), import_sites=())

    def definition_name_range(self, tree, byte: int):
        return None

    def reference_name_node(self, node):
        return None


class FakeEntryPoint:
    def __init__(
        self,
        name: str,
        value: str,
        loaded=None,
        error: BaseException | None = None,
    ) -> None:
        self.name = name
        self.value = value
        self._loaded = loaded
        self._error = error

    def load(self):
        if self._error is not None:
            raise self._error
        return self._loaded


def factory(**kwargs):
    return lambda: SyntheticPack(**kwargs)


def _discover(entry_points, **environ):
    return discover_packs(entry_points, environ=environ)


# --- entry-point discovery ------------------------------------------------


def test_entry_point_discovery_is_deterministic_and_unions_extensions():
    entries = [
        FakeEntryPoint("beta", "pkg:b", factory(language_id="beta", extensions=(".b",))),
        FakeEntryPoint("alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))),
    ]
    registry = _discover(reversed(entries))

    assert isinstance(registry, PackRegistry)
    assert list(registry.packs) == ["alpha", "beta"]
    assert registry.supported_extensions() == frozenset({".a", ".b"})
    assert registry.pack_errors == ()
    assert registry.status() == {
        "packs": [
            {
                "language_id": "alpha",
                "display_name": "Alpha",
                "pack_version": "0.1.0",
                "extensions": [".a"],
            },
            {
                "language_id": "beta",
                "display_name": "Beta",
                "pack_version": "0.1.0",
                "extensions": [".b"],
            },
        ],
        "pack_errors": [],
    }
    assert len(registry) == 2


def test_already_instantiated_pack_is_accepted():
    pack = SyntheticPack()
    registry = _discover([FakeEntryPoint("synthetic", "pkg:pack", pack)])
    assert registry.get_pack("synthetic") is pack


def test_pack_lookup_by_path_extension_and_language_id():
    entries = [
        FakeEntryPoint("alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))),
    ]
    registry = _discover(entries)
    assert registry.pack_for_path("src/x.a").language_id == "alpha"
    assert registry.pack_for_path("src/x.A") is not None
    assert registry.pack_for_extension(".a") is not None
    assert registry.pack_for_extension("a") is not None
    assert registry.pack_for_path("src/x.unknown") is None
    assert registry.get_pack("alpha") is not None
    assert registry.get_pack("missing") is None
    assert "alpha" in registry


# --- environment filtering -------------------------------------------------


def test_enabled_packs_restricts_to_named_entries():
    entries = [
        FakeEntryPoint("alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))),
        FakeEntryPoint("beta", "pkg:b", factory(language_id="beta", extensions=(".b",))),
    ]
    registry = _discover(entries, ZHAO_ENABLED_PACKS=" ALPHA ")
    assert list(registry.packs) == ["alpha"]
    assert registry.supported_extensions() == frozenset({".a"})


def test_enabled_none_yields_zero_active_packs():
    entries = [
        FakeEntryPoint("alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))),
    ]
    registry = _discover(entries, ZHAO_ENABLED_PACKS="none")
    assert registry.packs == {}
    assert registry.supported_extensions() == frozenset()
    assert registry.pack_errors == ()


def test_disabled_packs_are_never_loaded():
    entries = [
        FakeEntryPoint("alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))),
        FakeEntryPoint(
            "beta",
            "pkg:b",
            error=AssertionError("disabled pack must not be loaded"),
        ),
    ]
    registry = _discover(entries, ZHAO_DISABLED_PACKS="beta")
    assert list(registry.packs) == ["alpha"]
    assert registry.pack_errors == ()


# --- fault isolation ------------------------------------------------------


def test_broken_plugin_import_is_isolated():
    entries = [
        FakeEntryPoint("broken", "pkg:broken", error=ImportError("no such module")),
        FakeEntryPoint("healthy", "pkg:h", factory(language_id="healthy", extensions=(".h",))),
    ]
    registry = _discover(entries)

    assert list(registry.packs) == ["healthy"]
    assert len(registry.pack_errors) == 1
    error = registry.pack_errors[0]
    assert error.code == "load_failed"
    assert error.entry_point == "broken"
    assert "ImportError" in error.message


def test_plugin_init_runtime_error_is_isolated():
    entries = [
        FakeEntryPoint("exploding", "pkg:x", error=RuntimeError("boom")),
    ]
    registry = _discover(entries)
    assert registry.packs == {}
    assert registry.pack_errors[0].code == "load_failed"
    assert "RuntimeError" in registry.pack_errors[0].message


def test_entry_point_that_is_not_a_pack_is_load_failed():
    entries = [FakeEntryPoint("object", "pkg:o", object())]
    registry = _discover(entries)
    assert registry.packs == {}
    assert registry.pack_errors[0].code == "load_failed"


def test_incompatible_api_version_is_rejected():
    entries = [
        FakeEntryPoint("future", "pkg:f", factory(language_id="future", api_version=99)),
    ]
    registry = _discover(entries)
    assert registry.packs == {}
    error = registry.pack_errors[0]
    assert error.code == "incompatible_api_version"
    assert "99" in error.message


def test_duplicate_language_id_first_sorted_wins():
    # Entry-point names are canonical language ids, so a duplicate language_id
    # is two entry points sharing one name; the lower value wins.
    entries = [
        FakeEntryPoint(
            "same",
            "pkg:b",
            factory(language_id="same", extensions=(".b",), display_name="Beta"),
        ),
        FakeEntryPoint(
            "same",
            "pkg:a",
            factory(language_id="same", extensions=(".a",), display_name="Alpha"),
        ),
    ]
    registry = _discover(entries)

    assert list(registry.packs) == ["same"]
    assert registry.get_pack("same").display_name == "Alpha"
    assert [error.code for error in registry.pack_errors] == ["duplicate_language_id"]
    assert registry.pack_errors[0].value == "pkg:b"
    assert "Alpha" in registry.pack_errors[0].message


def test_extension_conflict_first_sorted_pack_wins():
    entries = [
        FakeEntryPoint(
            "alpha",
            "pkg:a",
            factory(language_id="alpha", extensions=(".shared",)),
        ),
        FakeEntryPoint(
            "beta",
            "pkg:b",
            factory(language_id="beta", extensions=(".shared", ".b")),
        ),
    ]
    registry = _discover(entries)

    assert list(registry.packs) == ["alpha"]
    assert registry.supported_extensions() == frozenset({".shared"})
    error = registry.pack_errors[0]
    assert error.code == "extension_conflict"
    assert error.entry_point == "beta"


def test_invalid_metadata_is_reported_not_raised():
    entries = [
        FakeEntryPoint(
            "invalid",
            "pkg:i",
            factory(language_id="invalid", extensions=("nodot",)),
        ),
    ]
    registry = _discover(entries)
    assert registry.packs == {}
    assert registry.pack_errors[0].code == "invalid_metadata"


def test_module_level_helpers_use_the_reset_registry():
    entries = [
        FakeEntryPoint("alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",)))
    ]
    reset_registry(discover_packs(entries, environ={"ZHAO_ENABLED_PACKS": "none"}))
    assert supported_extensions() == frozenset()
    assert pack_for_path("x.a") is None
    assert pack_for_extension(".a") is None

    reset_registry(discover_packs(entries, environ={}))
    assert supported_extensions() == frozenset({".a"})
    assert pack_for_path("x.a") is not None


# --- selection and ambient-registry regressions ---------------------------

def test_explicit_empty_registry_never_leaks_ambient_packs():
    entries = [
        FakeEntryPoint(
            "alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))
        )
    ]
    reset_registry(discover_packs(entries, environ={}))
    assert supported_extensions() == frozenset({".a"})

    empty = PackRegistry({}, ())
    assert len(empty) == 0
    assert supported_extensions(empty) == frozenset()
    assert pack_for_extension(".a", empty) is None
    assert pack_for_path("x.a", empty) is None
    assert get_pack("alpha", empty) is None


def test_enabled_none_never_loads_an_entry_point():
    loaded: list[str] = []

    class RecordingEntryPoint(FakeEntryPoint):
        def load(self):
            loaded.append(self.name)
            return super().load()

    entries = [
        RecordingEntryPoint(
            "alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))
        )
    ]
    registry = _discover(entries, ZHAO_ENABLED_PACKS="none")

    assert registry.packs == {}
    assert registry.pack_errors == ()
    assert loaded == []


def test_unselected_entry_point_failure_is_silent():
    entries = [
        FakeEntryPoint("other", "pkg:o", error=ImportError("nope")),
        FakeEntryPoint(
            "alpha", "pkg:a", factory(language_id="alpha", extensions=(".a",))
        ),
    ]
    registry = _discover(entries, ZHAO_ENABLED_PACKS="alpha")

    assert list(registry.packs) == ["alpha"]
    assert registry.pack_errors == ()


# --- ThreadLocalParser concurrency ----------------------------------------


class _RecordingParser:
    """Grammar-free parser stand-in that proves thread isolation."""

    def __init__(self) -> None:
        self.owner = threading.get_ident()
        self.calls = 0

    def parse(self, source: bytes):
        if threading.get_ident() != self.owner:
            raise RuntimeError("parser used from a foreign thread")
        self.calls += 1
        return (self.owner, source)


def test_thread_local_parser_gives_each_thread_its_own_instance():
    threads = 8
    barrier = threading.Barrier(threads, timeout=20)
    shared = ThreadLocalParser(_RecordingParser)
    observations: dict[int, set[int]] = {}
    lock = threading.Lock()

    def worker(worker_index: int) -> None:
        barrier.wait()
        for _ in range(4):
            result_thread, payload = shared.parse(b"payload")
            assert result_thread == threading.get_ident()
            assert payload == b"payload"
            parser = shared.parser()
            with lock:
                observations.setdefault(result_thread, set()).add(id(parser))

    with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as pool:
        list(pool.map(worker, range(threads)))

    assert len(observations) == threads
    for parser_ids in observations.values():
        assert len(parser_ids) == 1
    all_ids = [next(iter(ids)) for ids in observations.values()]
    assert len(set(all_ids)) == threads
    assert id(shared.parser()) not in all_ids


def test_thread_local_parser_wraps_a_language_factory(monkeypatch):
    import zhao.sdk as sdk

    class _FakeLanguage:
        pass

    created: list[object] = []

    class _FakeParser:
        def __init__(self, language) -> None:
            self.language = language
            created.append(self)

        def parse(self, source: bytes):
            return (self.language, source)

    monkeypatch.setattr(sdk, "Language", _FakeLanguage)
    monkeypatch.setattr(sdk, "Parser", _FakeParser)

    shared = sdk.ThreadLocalParser(lambda: _FakeLanguage())
    first = shared.parser()
    second = shared.parser()

    assert first is second
    assert isinstance(first, _FakeParser)
    assert isinstance(first.language, _FakeLanguage)
    assert created == [first]
    assert shared.parse(b"x") == (first.language, b"x")


# --- sdk_testing conformance harness --------------------------------------


def test_sdk_testing_accepts_a_valid_pack():
    assert check_metadata(SyntheticPack()) == []
    assert_conformance(SyntheticPack())


def test_sdk_testing_reports_broken_metadata():
    broken = SyntheticPack(language_id="", extensions=(".syn",), api_version=99)
    failures = check_metadata(broken)
    assert any("language_id" in failure for failure in failures)
    assert any("api_version" in failure for failure in failures)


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