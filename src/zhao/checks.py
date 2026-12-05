"""Run pack-defined checks on isolated, read-only snapshots via local Docker."""

from __future__ import annotations

import csv
import errno
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import uuid
import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPResponse
from pathlib import Path, PurePosixPath
from threading import Thread
from time import monotonic
from typing import Any, BinaryIO

from zhao import fsio, plugins
from zhao.plugins import PackRegistry
from zhao.sdk import CheckSpec, CheckTargetError, Diagnostic

CPU_IDLE_SECONDS = 120
CPU_POLL_SECONDS = 2
OUTPUT_LIMIT = 64 * 1024


@dataclass(frozen=True)
class ImageCheck:
    image: str
    digest: str | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    diagnostics: list[Diagnostic] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.error is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "image": self.image,
            "digest": self.digest,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "diagnostics": [
                {"path": d.path, "line": d.line, "message": d.message, "column": d.column}
                for d in self.diagnostics
            ],
            "error": self.error,
        }


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    checks: list[ImageCheck] = field(default_factory=list)
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def digests(self) -> dict[str, str]:
        return {run.image: run.digest for run in self.checks if run.digest is not None}

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [run.as_dict() for run in self.checks],
            "error": self.error,
            **({"metadata": self.metadata} if self.metadata else {}),
        }


@dataclass(frozen=True)
class ImageRefresh:
    image: str
    old_digest: str | None
    new_digest: str

    def as_dict(self) -> dict[str, str | None]:
        return {
            "image": self.image,
            "old_digest": self.old_digest,
            "new_digest": self.new_digest,
        }


class DockerError(Exception):
    """Raised when the local Docker daemon fails during inspect/pull/build/stats."""


class _HTTPPipe:
    def __init__(self, pipe: BinaryIO) -> None:
        self.pipe = pipe

    def makefile(self, mode: str) -> BinaryIO:
        return self.pipe


class Docker:
    def call(
        self, *args: str, input: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["docker", *args], check=False, input=input, capture_output=True)

    def start(self, args: list[str], stdin: BinaryIO) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            ["docker", *args], stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )

    def cpu_usage(self, name: str) -> int | None:
        request = (
            f"GET /containers/{name}/stats?stream=false&one-shot=true HTTP/1.1\r\n"
            "Host: docker\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        try:
            with subprocess.Popen(
                ["docker", "system", "dial-stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as proc:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(request)
                proc.stdin.flush()
                with HTTPResponse(_HTTPPipe(proc.stdout)) as response:  # type: ignore[arg-type]
                    response.begin()
                    if response.status == 404:
                        return None
                    if response.status != 200:
                        raise DockerError(f"Docker CPU stats returned HTTP {response.status}")
                    return json.load(response)["cpu_stats"]["cpu_usage"]["total_usage"]
        except (ValueError, KeyError, OSError, HTTPException) as exc:
            raise DockerError(f"Docker CPU stats unavailable: {exc}") from exc


@dataclass(frozen=True)
class _Image:
    id: str
    digest: str
    volumes: bool


def _decode(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def _norm_ext(ext: str) -> str:
    cleaned = ext.strip().lower()
    return "" if not cleaned else (cleaned if cleaned.startswith(".") else f".{cleaned}")


def _require(proc: subprocess.CompletedProcess[bytes]) -> None:
    if proc.returncode:
        raise DockerError(
            _decode(proc.stderr[-OUTPUT_LIMIT:]).strip()
            or f"Docker exited with status {proc.returncode}"
        )


def _inspect(docker: Docker, spec: CheckSpec) -> _Image | None:
    proc = docker.call("image", "inspect", "--format", "{{json .}}", spec.image)
    if proc.returncode and (
        b"No such image" in proc.stderr or b"No such object" in proc.stderr
    ):
        return None
    _require(proc)
    image = json.loads(proc.stdout)
    image_id = image["Id"]
    digests = image.get("RepoDigests") or []
    digest = digests[0] if digests and spec.build is None else image_id
    return _Image(image_id, digest, bool((image.get("Config") or {}).get("Volumes")))


def active_check_specs(pack_registry: PackRegistry | None = None) -> tuple[CheckSpec, ...]:
    """Return all ``CheckSpec`` instances declared by active packs."""
    reg = plugins.registry() if pack_registry is None else pack_registry
    return tuple(spec for pack in reg.packs.values() if (spec := pack.check_spec()) is not None)


def refresh_images(
    *, pack_registry: PackRegistry | None = None, docker: Docker | None = None
) -> list[ImageRefresh]:
    """Pull or build check images for active packs; return ``[]`` when none exist."""
    specs = active_check_specs(pack_registry)
    if not specs:
        return []
    client = Docker() if docker is None else docker
    seen: set[str] = set()
    refreshed: list[ImageRefresh] = []
    skipped: list[CheckTargetError] = []
    for spec in specs:
        if spec.for_repo:
            try:
                spec, _metadata = spec.for_repo(spec, str(Path.cwd()))
            except CheckTargetError as exc:
                warnings.warn(f"Skipping check image {spec.image}: {exc}", RuntimeWarning, stacklevel=2)
                skipped.append(exc)
                continue
        if spec.image in seen:
            continue
        seen.add(spec.image)
        old = _inspect(client, spec)
        if spec.build is None:
            _require(client.call("pull", spec.image))
        else:
            _require(
                client.call(
                    "build", "--pull", "--tag", spec.image, "-", input=spec.build.encode("utf-8")
                )
            )
        new = _inspect(client, spec)
        if new is None:
            raise DockerError(f"check image {spec.image} missing after refresh")
        refreshed.append(ImageRefresh(spec.image, old.digest if old else None, new.digest))
    if not refreshed and skipped:
        raise skipped[-1]
    return refreshed


def _tail(pipe: BinaryIO, tail: bytearray) -> None:
    with pipe:
        while chunk := pipe.read(8192):
            tail.extend(chunk)
            del tail[:-OUTPUT_LIMIT]


def _run(
    docker: Docker, spec: CheckSpec, image: _Image, source: Path, stdin: BinaryIO
) -> ImageCheck:
    name = f"zhao-check-{uuid.uuid4().hex}"
    mount = io.StringIO()
    csv.writer(mount, lineterminator="\r\n").writerow(
        ["type=bind", f"source={source}", "target=/src", "readonly"]
    )
    args = [
        "run", "--name", name, "--rm", "--pull", "never", "--interactive",
        "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,exec,size=1g",
        "--memory", "2g", "--cpus", "2", "--pids-limit", "512",
        "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--log-driver", "none",
        "--mount", mount.getvalue().removesuffix("\r\n"),
        "--workdir", "/src", "--env", "HOME=/tmp", "--entrypoint", spec.command[0],
        image.id, *spec.command[1:],
    ]
    process = docker.start(args, stdin)
    stdout, stderr = bytearray(), bytearray()
    readers = [
        Thread(target=_tail, args=(pipe, tail))
        for pipe, tail in [(process.stdout, stdout), (process.stderr, stderr)]
        if pipe is not None
    ]
    for reader in readers:
        reader.start()
    error: str | None = None
    previous: int | None = None
    unchanged_since: float | None = None
    try:
        while process.poll() is None:
            try:
                process.wait(timeout=CPU_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                usage = docker.cpu_usage(name)
                now = monotonic()
                if unchanged_since is None:
                    unchanged_since = now
                if usage is not None and usage != previous:
                    previous = usage
                    unchanged_since = now
                elif now - unchanged_since >= CPU_IDLE_SECONDS:
                    killed = docker.call("kill", name)
                    if killed.returncode == 0:
                        error = f"check made no CPU progress for {CPU_IDLE_SECONDS} s"
                        break
                    if process.poll() is None:
                        _require(killed)
        code = process.wait()
    except BaseException:
        docker.call("rm", "--force", name)
        raise
    finally:
        for reader in readers:
            reader.join()
    out, err = _decode(stdout), _decode(stderr)
    diagnostics = spec.parse_diagnostics(out + "\n" + err) if spec.parse_diagnostics else []
    return ImageCheck(spec.image, image.digest, code, out, err, diagnostics, error)


def _relative(path: str) -> str:
    relative = PurePosixPath(path)
    if (
        relative.is_absolute()
        or not relative.parts
        or "\0" in path
        or any(part.casefold() in ("..", ".git") for part in relative.parts)
    ):
        raise ValueError(f"invalid check path: {path!r}")
    return relative.as_posix()


def _tracked(root: Path) -> list[str]:
    if not (root / ".git").exists():
        raise ValueError("whole-repo checks need a Git worktree root; provide files explicitly")
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files", "--cached", "-z"],
        check=False,
        cwd=root,
        capture_output=True,
    )
    if proc.returncode:
        raise ValueError(f"cannot list tracked files: {_decode(proc.stderr).strip()}")
    return sorted({_relative(os.fsdecode(p)) for p in proc.stdout.split(b"\0") if p})


def _open_source(root: Path, path: str) -> BinaryIO:
    """Open a repo-relative source file through the contained-I/O layer."""
    return fsio.contained_open(root, path)


def _snapshot(
    root: Path,
    source: Path,
    paths: Iterable[str],
    proposed: Mapping[str, bytes],
    required: set[str],
) -> set[str]:
    copied: set[str] = set()
    for path in paths:
        try:
            original: BinaryIO = _open_source(root, path)
        except FileNotFoundError:
            if path not in proposed:
                if path in required:
                    raise
                continue
            original = io.BytesIO()
        except OSError as exc:
            if path in required or exc.errno not in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
                raise
            continue
        try:
            mode = stat.S_IMODE(os.fstat(original.fileno()).st_mode)
        except (AttributeError, OSError):
            mode = None
        with original:
            target = source / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as output:
                if path in proposed:
                    output.write(proposed[path])
                else:
                    shutil.copyfileobj(original, output)
            if mode is not None:
                os.chmod(target, mode)
        copied.add(path)
    return copied


def _check_image(
    docker: Docker, spec: CheckSpec, source: Path, manifest: BinaryIO
) -> ImageCheck:
    image: _Image | None = None
    try:
        image = _inspect(docker, spec)
        if image is None:
            return ImageCheck(
                spec.image,
                error=f"check image {spec.image} not present; run `zhao images refresh`",
            )
        if image.volumes:
            return ImageCheck(spec.image, image.digest, error="check image declares writable volumes")
        if not spec.command:
            return ImageCheck(spec.image, image.digest, error="check spec has empty command")
        return _run(docker, spec, image, source, manifest)
    except FileNotFoundError as exc:
        return ImageCheck(spec.image, error=f"Docker unavailable: {exc}")
    except (DockerError, OSError) as exc:
        return ImageCheck(spec.image, image.digest if image else None, error=str(exc))


def check_repo(
    repo_path: Path | str,
    files: Iterable[str] | None = None,
    overlay: Mapping[str, bytes] | None = None,
    *,
    pack_registry: PackRegistry | None = None,
    docker: Docker | None = None,
) -> CheckResult:
    """Check selected files (or tracked git worktree) in isolated Docker snapshots."""
    specs = active_check_specs(pack_registry)
    client: Docker | None = docker
    runs: list[ImageCheck] = []
    metadata: dict[str, Any] = {}
    try:
        root = Path(repo_path).resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"check repository is not a directory: {repo_path}")
        proposed = {_relative(path): data for path, data in (overlay or {}).items()}
        selected = (
            set(map(_relative, files))
            if files is not None
            else set(_tracked(root)) | proposed.keys()
        )
        groups = [
            (spec, {p for p in selected if Path(p).suffix.lower() in {_norm_ext(e) for e in spec.extensions}})
            for spec in specs
        ]
        if files is not None:
            matched: set[str] = set().union(*(paths for _, paths in groups))
            unsupported = selected - matched
            if unsupported:
                raise ValueError(f"no container check for: {', '.join(sorted(unsupported))}")
        for spec, paths in groups:
            if not paths:
                continue
            if spec.for_repo:
                spec, resolved_metadata = spec.for_repo(spec, str(root))
                metadata.update(resolved_metadata)
            if client is None:
                client = Docker()
            with tempfile.TemporaryDirectory(prefix="zhao-check-") as temp:
                source = Path(temp) / "src"
                source.mkdir()
                inputs = (set(_tracked(root)) | paths | proposed.keys()) if spec.whole_project else paths
                required = paths if files is not None else set()
                copied = _snapshot(root, source, sorted(inputs), proposed, required)
                if not (paths & copied):
                    continue
                with tempfile.TemporaryFile() as manifest:
                    for path in sorted(paths & copied):
                        manifest.write(os.fsencode(f"/src/{path}") + b"\0")
                    manifest.seek(0)
                    runs.append(_check_image(client, spec, source, manifest))
    except CheckTargetError as exc:
        return CheckResult(False, runs, str(exc), {**metadata, **exc.metadata})
    except (OSError, ValueError) as exc:
        return CheckResult(False, runs, str(exc), metadata)
    if not runs:
        return CheckResult(False, error="no files matched a container check")
    return CheckResult(all(run.ok for run in runs), runs, metadata=metadata)


__all__ = [
    "CPU_IDLE_SECONDS",
    "CPU_POLL_SECONDS",
    "OUTPUT_LIMIT",
    "CheckResult",
    "Docker",
    "DockerError",
    "ImageCheck",
    "ImageRefresh",
    "active_check_specs",
    "check_repo",
    "refresh_images",
]
