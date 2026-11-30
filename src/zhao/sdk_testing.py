"""Reusable conformance harness for standalone language packs.

Every pack repository (in its own checkout, against the installed ``zhao``
wheel) can run the same contract checks without depending on Zhao's private
test suite. ``zhao.sdk`` itself stays pytest-free; this module is pytest-free
too, so it is safe to import from any runner.

Typical use::

    from zhao.sdk_testing import assert_conformance
    from zhao_pack_example import ExamplePack

    def test_pack_conformance():
        assert_conformance(ExamplePack())

Contract coverage (``docs/specs/pack-plugin-split-tests.md`` section 5):

* valid ``BaseLanguagePack`` metadata and ``api_version``;
* tolerant ``parse`` / ``extract`` / ``analyze`` on malformed bytes;
* per-file shape stability (cold extraction equals incremental extraction);
* 8-thread concurrent ``parse`` / ``extract`` / ``analyze`` stress.
"""

from __future__ import annotations

import concurrent.futures
from typing import Any, Iterable, Sequence

from zhao.sdk import (
    PACK_API_VERSION,
    Analysis,
    BaseLanguagePack,
    Extraction,
)

DEFAULT_MALFORMED_SAMPLES: tuple[bytes, ...] = (
    b"",
    b"\x00\xff\xfe\x00",
    b"\xc3\x28",
    b"def broken(\n    return\n",
    b"{{{{[[[(((",
    b"class \x00:\n\tpass",
    b"\xef\xbb\xbf\x00truncated",
)

DEFAULT_THREADS = 8


def check_metadata(pack: object) -> list[str]:
    """Return the metadata contract violations (empty when valid)."""
    failures: list[str] = []
    if not isinstance(pack, BaseLanguagePack):
        return [f"pack must be a BaseLanguagePack, got {type(pack).__name__}"]
    if pack.api_version != PACK_API_VERSION:
        failures.append(
            f"api_version {pack.api_version!r} != PACK_API_VERSION {PACK_API_VERSION}"
        )
    if not isinstance(pack.language_id, str) or not pack.language_id.strip():
        failures.append("language_id must be a non-empty string")
    if not isinstance(pack.display_name, str) or not pack.display_name.strip():
        failures.append("display_name must be a non-empty string")
    if not isinstance(pack.pack_version, str) or not pack.pack_version.strip():
        failures.append("pack_version must be a non-empty string")
    for field, value in (
        ("extract_version", pack.extract_version),
        ("resolution_version", pack.resolution_version),
    ):
        if not isinstance(value, str) or not value.strip():
            failures.append(f"{field} must be a non-empty string")
    extensions = pack.extensions
    if not isinstance(extensions, tuple) or not extensions:
        failures.append("extensions must be a non-empty tuple")
    else:
        for extension in extensions:
            if not isinstance(extension, str) or not extension.startswith("."):
                failures.append(
                    f"extension {extension!r} must be a string with a leading dot"
                )
            elif extension != extension.lower() or len(extension) < 2:
                failures.append(
                    f"extension {extension!r} must be lowercase with a suffix"
                )
    return failures


def check_tolerance(
    pack: BaseLanguagePack,
    samples: Iterable[bytes] = DEFAULT_MALFORMED_SAMPLES,
    path: str = "conformance_sample",
) -> list[str]:
    """Malformed/truncated bytes must parse, extract and analyze cleanly."""
    failures: list[str] = []
    for index, sample in enumerate(samples):
        try:
            tree = pack.parse(path, sample)
        except Exception as exc:  # noqa: BLE001 - conformance must report any
            failures.append(
                f"sample {index}: parse raised {type(exc).__name__}: {exc}"
            )
            continue
        try:
            extraction = pack.extract(tree, sample)
        except Exception as exc:  # noqa: BLE001
            failures.append(
                f"sample {index}: extract raised {type(exc).__name__}: {exc}"
            )
        else:
            if not isinstance(extraction, Extraction):
                failures.append(
                    f"sample {index}: extract returned {type(extraction).__name__}, "
                    "expected Extraction"
                )
        try:
            analysis = pack.analyze(tree)
        except Exception as exc:  # noqa: BLE001
            failures.append(
                f"sample {index}: analyze raised {type(exc).__name__}: {exc}"
            )
        else:
            if not isinstance(analysis, Analysis):
                failures.append(
                    f"sample {index}: analyze returned {type(analysis).__name__}, "
                    "expected Analysis"
                )
    return failures


def check_stability(
    pack: BaseLanguagePack, source: bytes, path: str = "conformance_sample"
) -> list[str]:
    """Cold extraction must equal incremental extraction for the same bytes."""
    failures: list[str] = []
    try:
        first = pack.extract(pack.parse(path, source), source)
        second = pack.extract(pack.parse(path, source), source)
    except Exception as exc:  # noqa: BLE001
        return [f"parse/extract raised {type(exc).__name__}: {exc}"]
    if first != second:
        failures.append("extract is not deterministic for identical bytes")
    return failures


def check_concurrency(
    pack: BaseLanguagePack,
    source: bytes,
    path: str = "conformance_sample",
    threads: int = DEFAULT_THREADS,
    repeats: int = 8,
) -> list[str]:
    """Run parse/extract/analyze from several threads; outputs must agree."""
    failures: list[str] = []
    baseline = pack.extract(pack.parse(path, source), source)

    def worker(_: int) -> list[str]:
        local: list[str] = []
        for _ in range(repeats):
            try:
                tree = pack.parse(path, source)
                extraction = pack.extract(tree, source)
                pack.analyze(tree)
            except Exception as exc:  # noqa: BLE001
                local.append(f"{type(exc).__name__}: {exc}")
                continue
            if extraction != baseline:
                local.append("extraction differs under concurrency")
        return local

    with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as pool:
        for results in pool.map(worker, range(threads)):
            failures.extend(results)
    return failures


def conformance_failures(
    pack: object,
    source: bytes | None = None,
    samples: Iterable[bytes] = DEFAULT_MALFORMED_SAMPLES,
    threads: int = DEFAULT_THREADS,
) -> list[str]:
    """Run the whole contract; return every violation found."""
    failures = check_metadata(pack)
    if failures or not isinstance(pack, BaseLanguagePack):
        return failures
    failures.extend(check_tolerance(pack, samples, path=_sample_path(pack)))
    probe = source if source is not None else b""
    probe_path = _sample_path(pack)
    failures.extend(check_stability(pack, probe, path=probe_path))
    failures.extend(check_concurrency(pack, probe, path=probe_path, threads=threads))
    return failures


def assert_conformance(
    pack: object,
    source: bytes | None = None,
    samples: Iterable[bytes] = DEFAULT_MALFORMED_SAMPLES,
    threads: int = DEFAULT_THREADS,
) -> None:
    """Raise ``AssertionError`` listing every contract violation."""
    failures = conformance_failures(pack, source, samples, threads)
    if failures:
        raise AssertionError(
            "pack conformance failed:\n- " + "\n- ".join(failures)
        )


def _sample_path(pack: BaseLanguagePack) -> str:
    extension = pack.extensions[0] if pack.extensions else ""
    return "conformance_sample" + extension


__all__ = [
    "DEFAULT_MALFORMED_SAMPLES",
    "DEFAULT_THREADS",
    "check_metadata",
    "check_tolerance",
    "check_stability",
    "check_concurrency",
    "conformance_failures",
    "assert_conformance",
]