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


def _metadata_error(pack: BaseLanguagePack) -> str | None:
    language_id = pack.language_id
    if not isinstance(language_id, str) or not language_id.strip():
        return "pack.language_id must be a non-empty string"
    if not isinstance(pack.display_name, str) or not pack.display_name.strip():
        return "pack.display_name must be a non-empty string"
    extensions = pack.extensions
    if not isinstance(extensions, tuple) or not extensions:
        return "pack.extensions must be a non-empty tuple"
    for extension in extensions:
        if not isinstance(extension, str) or not extension.startswith("."):
            return f"invalid extension {extension!r}: expected a string with a leading dot"
        if extension != extension.lower():
            return f"invalid extension {extension!r}: must be lowercase"
        if len(extension) < 2:
            return f"invalid extension {extension!r}: expected a suffix after the dot"
    return None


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
        selectors = {name.lower()}

        if enabled is not None and not _matches(selectors, enabled):
            continue
        if _matches(selectors, disabled):
            continue

        try:
            pack = _instantiate(entry_point.load())
        except Exception as exc:  # ImportError, RuntimeError, bad factory, ...
            errors.append(PackError("load_failed", name, value, _message(exc)))
            continue

        if not isinstance(pack, BaseLanguagePack):
            errors.append(
                PackError(
                    "load_failed",
                    name,
                    value,
                    "entry point did not produce a BaseLanguagePack",
                )
            )
            continue

        language_id = pack.language_id
        if isinstance(language_id, str):
            selectors.add(language_id.lower())
        if enabled is not None and not _matches(selectors, enabled):
            continue
        if _matches(selectors, disabled):
            continue

        problem = _metadata_error(pack)
        if problem is not None:
            errors.append(PackError("invalid_metadata", name, value, problem))
            continue

        if pack.api_version != PACK_API_VERSION:
            errors.append(
                PackError(
                    "incompatible_api_version",
                    name,
                    value,
                    f"pack api_version {pack.api_version!r} != {PACK_API_VERSION}",
                )
            )
            continue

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

        collisions = [ext for ext in pack.extensions if ext in claimed]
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
        for extension in pack.extensions:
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
    return (pack_registry or registry()).supported_extensions()


def pack_for_extension(
    extension: str, pack_registry: PackRegistry | None = None
) -> BaseLanguagePack | None:
    return (pack_registry or registry()).pack_for_extension(extension)


def pack_for_path(
    path: str | Path, pack_registry: PackRegistry | None = None
) -> BaseLanguagePack | None:
    return (pack_registry or registry()).pack_for_path(path)


def get_pack(
    language_id: str, pack_registry: PackRegistry | None = None
) -> BaseLanguagePack | None:
    return (pack_registry or registry()).get_pack(language_id)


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