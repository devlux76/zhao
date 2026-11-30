"""Fault-isolated discovery of standalone language packs.

Packs are ordinary distributions that publish an entry point in the
``zhao.packs`` group. Discovery is deliberately defensive: a broken,
incompatible or colliding pack is recorded in ``pack_errors`` and skipped,
while every healthy pack stays available. Startup never fails because of a
plugin.

Selection environment variables (comma-separated entry-point names or
language ids, case-insensitive):

* ``ZHAO_ENABLED_PACKS`` -- when set, only listed packs are loaded. The
  literal value ``none`` means "no packs at all".
* ``ZHAO_DISABLED_PACKS`` -- listed packs are never loaded, even when
  enabled.

See ``docs/specs/pack-plugin-split.md`` section 4.2.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from zhao.sdk import PACK_API_VERSION, BaseLanguagePack

ENTRY_POINT_GROUP = "zhao.packs"
ENABLED_PACKS_ENV = "ZHAO_ENABLED_PACKS"
DISABLED_PACKS_ENV = "ZHAO_DISABLED_PACKS"
NONE_SELECTOR = "none"


@dataclass(frozen=True)
class PackError:
    """One structured, non-fatal pack discovery failure."""

    code: str
    entry_point: str
    value: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "entry_point": self.entry_point,
            "value": self.value,
            "message": self.message,
        }


@dataclass(frozen=True)
class PackInfo:
    """Public, pickle-free snapshot of one loaded pack."""

    language_id: str
    display_name: str
    pack_version: str
    extensions: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "language_id": self.language_id,
            "display_name": self.display_name,
            "pack_version": self.pack_version,
            "extensions": list(self.extensions),
        }


class PackRegistry:
    """Immutable result of one discovery pass."""

    def __init__(
        self,
        packs: Mapping[str, BaseLanguagePack] | None = None,
        errors: Sequence[PackError] = (),
    ) -> None:
        self._packs: dict[str, BaseLanguagePack] = dict(packs or {})
        self._errors: tuple[PackError, ...] = tuple(errors)
        self._by_extension: dict[str, BaseLanguagePack] = {}
        for pack in self._packs.values():
            for extension in pack.extensions:
                self._by_extension[extension] = pack

    # --- packs -----------------------------------------------------------

    @property
    def packs(self) -> Mapping[str, BaseLanguagePack]:
        return dict(self._packs)

    @property
    def pack_errors(self) -> tuple[PackError, ...]:
        return self._errors

    def get_pack(self, language_id: str) -> BaseLanguagePack | None:
        return self._packs.get(language_id)

    def pack_for_extension(self, extension: str) -> BaseLanguagePack | None:
        normalized = extension.lower()
        if normalized and not normalized.startswith("."):
            normalized = "." + normalized
        return self._by_extension.get(normalized)

    def pack_for_path(self, path: str | Path) -> BaseLanguagePack | None:
        return self.pack_for_extension(Path(path).suffix)

    def supported_extensions(self) -> frozenset[str]:
        return frozenset(self._by_extension)

    def status(self) -> dict[str, Any]:
        """The ``status`` payload: packs plus structured errors."""
        return {
            "packs": [
                PackInfo(
                    pack.language_id,
                    pack.display_name,
                    pack.pack_version,
                    tuple(pack.extensions),
                ).as_dict()
                for pack in self._packs.values()
            ],
            "pack_errors": [error.as_dict() for error in self._errors],
        }

    def __contains__(self, language_id: object) -> bool:
        return language_id in self._packs

    def __len__(self) -> int:
        return len(self._packs)


# --- selection helpers -----------------------------------------------------


def _selector(raw: str | None) -> frozenset[str] | None:
    """Parse one selection variable.

    ``None`` (unset or blank) means "no restriction"; ``{"none"}`` becomes
    the empty set, which selects nothing.
    """
    if raw is None or not raw.strip():
        return None
    names = frozenset(
        part.strip().lower() for part in raw.split(",") if part.strip()
    )
    return frozenset() if NONE_SELECTOR in names else names


def _matches(selectors: set[str], selection: frozenset[str]) -> bool:
    return bool(selectors & selection)


def _message(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


# --- discovery -------------------------------------------------------------


def _instantiate(loaded: object) -> object:
    """Turn an entry-point object into a pack instance when it is a factory."""
    if isinstance(loaded, BaseLanguagePack):
        return loaded
    if not callable(loaded):
        return loaded
    return loaded()


@dataclass(frozen=True)
class _PackMetadata:
    """Metadata read and validated in one fault-isolation boundary."""

    language_id: str
    display_name: str
    pack_version: str
    extensions: tuple[str, ...]
    api_version: int


class _InvalidMetadata(Exception):
    """A pack's declared metadata is missing or malformed."""

    def __init__(self, message: str, language_id: str | None = None) -> None:
        super().__init__(message)
        # Best-effort id so selection can still honour the allow/denylist.
        self.language_id = language_id


def _validate_pack(pack: BaseLanguagePack) -> _PackMetadata:
    """Read and validate every declared attribute inside a fault boundary.

    Attribute access itself is unsafe: an incomplete BaseLanguagePack
    subclass may omit a required attribute (AttributeError) or expose a
    property that raises. Every read therefore happens here, so the caller
    can turn any failure into one invalid_metadata error without losing its
    healthy siblings.
    """
    hint: str | None = None
    try:
        language_id = pack.language_id
        if isinstance(language_id, str):
            hint = language_id.lower()
        if not isinstance(language_id, str) or not language_id.strip():
            raise _InvalidMetadata(
                "pack.language_id must be a non-empty string", hint
            )
        display_name = pack.display_name
        if not isinstance(display_name, str) or not display_name.strip():
            raise _InvalidMetadata(
                "pack.display_name must be a non-empty string", hint
            )
        pack_version = pack.pack_version
        if not isinstance(pack_version, str) or not pack_version.strip():
            raise _InvalidMetadata(
                "pack.pack_version must be a non-empty string", hint
            )
        extract_version = pack.extract_version
        if not isinstance(extract_version, str) or not extract_version.strip():
            raise _InvalidMetadata(
                "pack.extract_version must be a non-empty string", hint
            )
        resolution_version = pack.resolution_version
        if (
            not isinstance(resolution_version, str)
            or not resolution_version.strip()
        ):
            raise _InvalidMetadata(
                "pack.resolution_version must be a non-empty string", hint
            )
        extensions = pack.extensions
        if not isinstance(extensions, tuple) or not extensions:
            raise _InvalidMetadata(
                "pack.extensions must be a non-empty tuple", hint
            )
        for extension in extensions:
            if not isinstance(extension, str) or not extension.startswith("."):
                raise _InvalidMetadata(
                    f"invalid extension {extension!r}: expected a string with a leading dot",
                    hint,
                )
            if extension != extension.lower():
                raise _InvalidMetadata(
                    f"invalid extension {extension!r}: must be lowercase", hint
                )
            if len(extension) < 2:
                raise _InvalidMetadata(
                    f"invalid extension {extension!r}: expected a suffix after the dot",
                    hint,
                )
        api_version = pack.api_version
    except _InvalidMetadata:
        raise
    except Exception as exc:  # missing attribute, raising property, ...
        raise _InvalidMetadata(_message(exc), hint) from exc
    return _PackMetadata(
        language_id=language_id,
        display_name=display_name,
        pack_version=pack_version,
        extensions=tuple(extensions),
        api_version=api_version,
    )


def discover_packs(
    entry_points: Iterable[Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> PackRegistry:
    """Load and validate every selected pack, never raising.

    ``entry_points`` defaults to ``importlib.metadata.entry_points`` for the
    ``zhao.packs`` group; tests pass fakes with ``name``, ``value`` and
    ``load()``. Entries are processed in ``(name, value)`` order so
    first-wins conflict rules are deterministic.
    """
    env = os.environ if environ is None else environ
    enabled = _selector(env.get(ENABLED_PACKS_ENV))
    disabled = _selector(env.get(DISABLED_PACKS_ENV)) or frozenset()

    if enabled is not None and not enabled:
        # ZHAO_ENABLED_PACKS="none" must not import (or even load) a pack.
        return PackRegistry({}, ())

    if entry_points is None:
        entry_points = metadata.entry_points(group=ENTRY_POINT_GROUP)
    entries = sorted(
        entry_points, key=lambda ep: (str(ep.name), str(ep.value))
    )

    registry: dict[str, BaseLanguagePack] = {}
    errors: list[PackError] = []
    claimed: dict[str, str] = {}

    for entry_point in entries:
        name = str(entry_point.name)
        value = str(entry_point.value)
        entry_name = name.lower()

        # A denylisted entry point is skipped before any import happens.
        if _matches({entry_name}, disabled):
            continue
        # Selected by name: its own failures are reportable. Selected only by
        # language_id: it must be loaded first, so a load failure is silent.
        pre_selected = enabled is None or _matches({entry_name}, enabled)

        try:
            pack = _instantiate(entry_point.load())
        except Exception as exc:  # ImportError, RuntimeError, bad factory, ...
            if pre_selected:
                errors.append(
                    PackError("load_failed", name, value, _message(exc))
                )
            continue

        if not isinstance(pack, BaseLanguagePack):
            if pre_selected:
                errors.append(
                    PackError(
                        "load_failed",
                        name,
                        value,
                        "entry point did not produce a BaseLanguagePack",
                    )
                )
            continue

        try:
            metadata_view = _validate_pack(pack)
        except _InvalidMetadata as exc:
            hint = exc.language_id
            selectors = {entry_name}
            if hint is not None:
                selectors.add(hint)
            if enabled is not None and not _matches(selectors, enabled):
                continue
            if _matches(selectors, disabled):
                continue
            if not pre_selected and hint is None:
                continue
            errors.append(
                PackError("invalid_metadata", name, value, str(exc))
            )
            continue

        selectors = {entry_name, metadata_view.language_id.lower()}
        if enabled is not None and not _matches(selectors, enabled):
            continue
        if _matches(selectors, disabled):
            continue

        if metadata_view.api_version != PACK_API_VERSION:
            errors.append(
                PackError(
                    "incompatible_api_version",
                    name,
                    value,
                    f"pack api_version {metadata_view.api_version!r} "
                    f"!= {PACK_API_VERSION}",
                )
            )
            continue

        language_id = metadata_view.language_id
        if language_id in registry:
            errors.append(
                PackError(
                    "duplicate_language_id",
                    name,
                    value,
                    f"language_id {language_id!r} already provided by "
                    f"{registry[language_id].display_name!r}",
                )
            )
            continue

        collisions = [
            ext for ext in metadata_view.extensions if ext in claimed
        ]
        if collisions:
            errors.append(
                PackError(
                    "extension_conflict",
                    name,
                    value,
                    f"extensions {collisions!r} already claimed by "
                    f"{claimed[collisions[0]]!r}",
                )
            )
            continue

        registry[language_id] = pack
        for extension in metadata_view.extensions:
            claimed[extension] = language_id

    return PackRegistry(registry, errors)


# --- default registry & module-level lookups ------------------------------

_default_registry: PackRegistry | None = None


def registry() -> PackRegistry:
    """The process-wide registry, discovered once on first use."""
    global _default_registry
    if _default_registry is None:
        _default_registry = discover_packs()
    return _default_registry


def reset_registry(discovered: PackRegistry | None = None) -> PackRegistry:
    """Replace the process-wide registry (startup and tests)."""
    global _default_registry
    _default_registry = discovered
    return registry()


def supported_extensions(
    pack_registry: PackRegistry | None = None,
) -> frozenset[str]:
    resolved = registry() if pack_registry is None else pack_registry
    return resolved.supported_extensions()


def pack_for_extension(
    extension: str, pack_registry: PackRegistry | None = None
) -> BaseLanguagePack | None:
    resolved = registry() if pack_registry is None else pack_registry
    return resolved.pack_for_extension(extension)


def pack_for_path(
    path: str | Path, pack_registry: PackRegistry | None = None
) -> BaseLanguagePack | None:
    resolved = registry() if pack_registry is None else pack_registry
    return resolved.pack_for_path(path)


def get_pack(
    language_id: str, pack_registry: PackRegistry | None = None
) -> BaseLanguagePack | None:
    resolved = registry() if pack_registry is None else pack_registry
    return resolved.get_pack(language_id)


__all__ = [
    "ENTRY_POINT_GROUP",
    "ENABLED_PACKS_ENV",
    "DISABLED_PACKS_ENV",
    "NONE_SELECTOR",
    "PackError",
    "PackInfo",
    "PackRegistry",
    "discover_packs",
    "registry",
    "reset_registry",
    "supported_extensions",
    "pack_for_extension",
    "pack_for_path",
    "get_pack",
]