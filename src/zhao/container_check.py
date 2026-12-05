"""Run pack-defined checks on private, read-only snapshots via local Docker."""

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
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPResponse
from pathlib import Path, PurePosixPath
from threading import Thread
from time import monotonic
from typing import BinaryIO, Callable, Iterable, Mapping

from zhao.packs import check_specs
from zhao.packs.checks import CheckSpec, Diagnostic
from zhao.python_target import TargetError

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


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    checks: list[ImageCheck] = field(default_factory=list)
    error: str | None = None
    python_validation: dict | None = None

    @property
    def digests(self) -> dict[str, str]:
        return {run.image: run.digest for run in self.checks if run.digest is not None}


class DockerError(Exception):
    pass


class _HTTPPipe:
    def __init__(self, pipe: BinaryIO):
        self.pipe = pipe

    def makefile(self, mode: str) -> BinaryIO:
        return self.pipe


class Docker:
    def call(self, *args: str, input: bytes | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["docker", *args], input=input, capture_output=True)

    def start(self, args: list[str], stdin: BinaryIO) -> subprocess.Popen:
        return subprocess.Popen(["docker", *args], stdin=stdin,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def cpu_usage(self, name: str) -> int | None:
        # Use the same daemon as the CLI and read the cumulative counter behind
        # docker stats. Its displayed CPU percentage is rounded and can repeat.
        request = (f"GET /containers/{name}/stats?stream=false&one-shot=true HTTP/1.1\r\n"
                   "Host: docker\r\nConnection: close\r\n\r\n").encode("ascii")
        try:
            with subprocess.Popen(["docker", "system", "dial-stdio"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                # Keep stdin open until the daemon replies. Closing it after the
                # write can cancel a stats request before the sample is collected.
                proc.stdin.write(request)
                proc.stdin.flush()
                with HTTPResponse(_HTTPPipe(proc.stdout)) as response:
                    response.begin()
                    if response.status == 404:  # starting or already auto-removed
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


def _require(proc: subprocess.CompletedProcess) -> None:
    if proc.returncode:
        raise DockerError(_decode(proc.stderr[-OUTPUT_LIMIT:]).strip() or
                          f"Docker exited with status {proc.returncode}")


def _inspect(docker: Docker, spec: CheckSpec) -> _Image | None:
    proc = docker.call("image", "inspect", "--format", "{{json .}}", spec.image)
    if proc.returncode and (b"No such image" in proc.stderr or b"No such object" in proc.stderr):
        return None
    _require(proc)
    image = json.loads(proc.stdout)
    image_id = image["Id"]
    digests = image.get("RepoDigests") or []
    digest = digests[0] if digests and spec.build is None else image_id
    return _Image(image_id, digest, bool((image.get("Config") or {}).get("Volumes")))


def refresh_images(*, docker: Docker | None = None,
                   warn: Callable[[str], None] | None = None) -> Iterable[tuple[str, str | None, str]]:
    """Fetch check images explicitly and yield (tag, old digest, new digest)."""
    docker = Docker() if docker is None else docker
    seen = set()
    for spec in check_specs():
        if spec.for_repo:
            try:
                spec, _info = spec.for_repo(spec, Path.cwd())
            except TargetError as exc:
                message = f"Skipping check image {spec.image}: {exc}"
                if warn is not None:
                    warn(message)
                else:
                    warnings.warn(message, RuntimeWarning, stacklevel=2)
                continue
        if spec.image in seen:
            continue
        seen.add(spec.image)
        old = _inspect(docker, spec)
        if spec.build is None:
            _require(docker.call("pull", spec.image))
        else:
            _require(docker.call("build", "--pull", "--tag", spec.image, "-", input=spec.build.encode()))
        new = _inspect(docker, spec)
        if new is None:
            raise DockerError(f"check image {spec.image} missing after refresh")
        yield spec.image, old.digest if old else None, new.digest


def _tail(pipe: BinaryIO, tail: bytearray) -> None:
    with pipe:
        while chunk := pipe.read(8192):
            tail.extend(chunk)
            del tail[:-OUTPUT_LIMIT]


def _run(docker: Docker, spec: CheckSpec, image: _Image, source: Path, stdin: BinaryIO) -> ImageCheck:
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
    readers = [Thread(target=_tail, args=(pipe, tail))
               for pipe, tail in [(process.stdout, stdout), (process.stderr, stderr)]]
    for reader in readers:
        reader.start()
    error = None
    previous, unchanged_since = None, 0.0
    try:
        while process.poll() is None:
            try:
                process.wait(timeout=CPU_POLL_SECONDS)  # sampling interval, not a run deadline
            except subprocess.TimeoutExpired:
                usage = docker.cpu_usage(name)
                now = monotonic()
                if usage is None or usage != previous:
                    previous, unchanged_since = usage, now
                elif now - unchanged_since >= CPU_IDLE_SECONDS:
                    killed = docker.call("kill", name)
                    if killed.returncode == 0:
                        error = f"check made no CPU progress for {CPU_IDLE_SECONDS} s"
                        break
                    if process.poll() is None:
                        _require(killed)
        code = process.wait()
    except BaseException:
        # A check must not outlive an interrupted or broken supervisor.
        docker.call("rm", "--force", name)
        raise
    for reader in readers:
        reader.join()
    out, err = _decode(stdout), _decode(stderr)
    diagnostics = spec.parse_diagnostics(out + "\n" + err) if spec.parse_diagnostics else []
    return ImageCheck(spec.image, image.digest, code, out, err, diagnostics, error)


def _relative(path: str) -> str:
    relative = PurePosixPath(path)
    if (relative.is_absolute() or not relative.parts or "\0" in path
            or any(part.casefold() in ("..", ".git") for part in relative.parts)):
        raise ValueError(f"invalid check path: {path!r}")
    return relative.as_posix()


def _tracked(root: Path) -> list[str]:
    if not (root / ".git").exists():
        raise ValueError("whole-repo checks need a Git worktree root; provide files explicitly")
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files", "--cached", "-z"],
        cwd=root, capture_output=True,
    )
    if proc.returncode:
        raise ValueError(f"cannot list tracked files: {_decode(proc.stderr).strip()}")
    return sorted({_relative(os.fsdecode(path)) for path in proc.stdout.split(b"\0") if path})


def _open_source(root: Path, path: str) -> BinaryIO:
    """Open beneath root without following symlinks, including parent components."""
    parts = PurePosixPath(path).parts
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise IsADirectoryError(errno.EISDIR, "not a regular source file", path)
    return os.fdopen(fd, "rb")


def _snapshot(root: Path, source: Path, paths: Iterable[str],
              proposed: Mapping[str, bytes], required: set[str]) -> set[str]:
    copied = set()
    for path in paths:
        try:
            original = _open_source(root, path)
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
        with original:
            target = source / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as output:
                if path in proposed:
                    output.write(proposed[path])
                else:
                    shutil.copyfileobj(original, output)
        copied.add(path)
    return copied


def check_repo(
    repo: Path | str,
    files: Iterable[str] | None = None,
    post_edit: Mapping[str, bytes] | None = None,
    *,
    docker: Docker | None = None,
) -> CheckResult:
    """Check explicitly selected files, or the tracked working tree, with an overlay."""
    docker = Docker() if docker is None else docker
    checks = []
    python_info = None
    try:
        root = Path(repo).resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"check repository is not a directory: {repo}")
        proposed = {_relative(path): data for path, data in (post_edit or {}).items()}
        selected = set(map(_relative, files)) if files is not None else set(_tracked(root)) | proposed.keys()
        specs = list(check_specs())
        groups = [(spec, {p for p in selected if Path(p).suffix.lower() in spec.extensions})
                  for spec in specs]
        if files is not None:
            unsupported = selected.difference(*(paths for _, paths in groups))
            if unsupported:
                raise ValueError(f"no container check for: {', '.join(sorted(unsupported))}")
        for spec, paths in groups:
            if not paths:
                continue
            if spec.for_repo:
                spec, python_info = spec.for_repo(spec, root)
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
                    checks.append(_check_image(docker, spec, source, manifest))
    except TargetError as exc:
        return CheckResult(False, checks, str(exc), exc.info)
    except (OSError, ValueError) as exc:
        return CheckResult(False, checks, str(exc), python_info)
    if not checks:
        return CheckResult(False, error="no files matched a container check")
    return CheckResult(all(check.ok for check in checks), checks, python_validation=python_info)


def _check_image(docker: Docker, spec: CheckSpec, source: Path, manifest: BinaryIO) -> ImageCheck:
    image = None
    try:
        image = _inspect(docker, spec)
        if image is None:
            return ImageCheck(spec.image, error=f"check image {spec.image} not present; run `zhao images refresh`")
        if image.volumes:
            return ImageCheck(spec.image, image.digest, error="check image declares writable volumes")
        return _run(docker, spec, image, source, manifest)
    except FileNotFoundError as exc:
        return ImageCheck(spec.image, error=f"Docker unavailable: {exc}")
    except (DockerError, OSError) as exc:
        return ImageCheck(spec.image, image.digest if image else None, error=str(exc))
