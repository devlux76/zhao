import io
import json
import subprocess
from pathlib import Path

import pytest


class Process:
    def __init__(self, *, stdout=b"", stderr=b"", status=0):
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = status

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("docker", timeout)
        return self.returncode


class FakeDocker:
    def __init__(self, *, installed=True, process=None):
        self.installed = installed
        self.process = process or Process()
        self.calls = []
        self.snapshots = []
        self.cpu = iter(())
        self.volumes = None

    def call(self, *args, input=None):
        self.calls.append(args)
        if args[:2] == ("image", "inspect"):
            if not self.installed:
                return subprocess.CompletedProcess(args, 1, b"", b"No such image")
            image = {"Id": "sha256:local", "RepoDigests": ["python@sha256:registry"],
                     "Config": {"Volumes": self.volumes}}
            return subprocess.CompletedProcess(args, 0, json.dumps(image).encode(), b"")
        if args[0] == "kill":
            self.process.returncode = 137
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def start(self, args, stdin):
        self.calls.append(tuple(args))
        mount = args[args.index("--mount") + 1]
        source = Path(mount.split(",")[1].removeprefix("source="))
        self.snapshots.append({str(p.relative_to(source)): p.read_bytes()
                               for p in source.rglob("*") if p.is_file()})
        self.inputs = stdin.read()
        return self.process

    def cpu_usage(self, name):
        return next(self.cpu)


def test_check_isolated_snapshot_and_pinned_image(tmp_path):
    from zhao.container_check import check_repo

    (tmp_path / "nested").mkdir()
    (tmp_path / "nested/a.py").write_text("original = 1")
    (tmp_path / "secret.txt").write_text("secret")
    docker = FakeDocker()
    result = check_repo(tmp_path, ["nested/a.py"], {"nested/a.py": b"proposed = 2"},
                        docker=docker)

    assert result.ok
    assert result.checks[0].digest == "python@sha256:registry"
    run = docker.calls[1]
    for flag, value in {
        "--network": "none", "--cap-drop": "ALL", "--pull": "never",
        "--security-opt": "no-new-privileges", "--memory": "2g", "--cpus": "2",
        "--pids-limit": "512", "--tmpfs": "/tmp:rw,exec,size=1g",
    }.items():
        assert run[run.index(flag) + 1] == value
    assert "--read-only" in run and "--rm" in run
    assert "sha256:local" in run and "python:latest" not in run
    assert run[run.index("--mount") + 1].endswith(",target=/src,readonly")
    assert docker.snapshots == [{"nested/a.py": b"proposed = 2"}]
    assert docker.inputs == b"/src/nested/a.py\0"
    assert (tmp_path / "nested/a.py").read_text() == "original = 1"


def test_missing_image_is_a_refusal_without_pull(tmp_path):
    from zhao.container_check import check_repo

    (tmp_path / "a.py").touch()
    docker = FakeDocker(installed=False)
    result = check_repo(tmp_path, ["a.py"], docker=docker)
    assert not result.ok
    assert result.checks[0].error == "check image python:latest not present; run `zhao images refresh`"
    assert result.checks[0].digest is None
    assert [call[:2] for call in docker.calls] == [("image", "inspect")]


def test_liveness_kills_only_after_an_unchanged_cpu_counter(tmp_path, monkeypatch):
    from zhao import container_check

    (tmp_path / "a.py").touch()
    docker = FakeDocker(process=Process(status=None))
    docker.cpu = iter([42, 43, None, 43, 43, 43])
    monkeypatch.setattr(container_check, "monotonic", iter([0, 120, 250, 300, 419, 420]).__next__)
    result = container_check.check_repo(tmp_path, ["a.py"], docker=docker)

    assert not result.ok
    assert result.checks[0].exit_code == 137
    assert "120 s" in result.checks[0].error
    run = docker.calls[1]
    assert docker.calls[-1] == ("kill", run[run.index("--name") + 1])
    assert next(docker.cpu, None) is None


def test_both_output_streams_are_bounded_to_their_tails(tmp_path):
    from zhao.container_check import check_repo

    (tmp_path / "a.py").touch()
    docker = FakeDocker(process=Process(stdout=b"x" * 80_000 + b"out",
                                       stderr=b"y" * 90_000 + b"err", status=1))
    result = check_repo(tmp_path, ["a.py"], docker=docker)

    assert not result.ok
    [run] = result.checks
    assert run.exit_code == 1
    assert run.stdout == "x" * (65_536 - 3) + "out"
    assert run.stderr == "y" * (65_536 - 3) + "err"


def test_whole_repo_uses_tracked_files_only(tmp_path):
    from zhao.container_check import check_repo

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "tracked.py").touch()
    (tmp_path / "untracked.py").touch()
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.py"], check=True)
    (tmp_path / "tracked.py").write_bytes(b"working = True")
    docker = FakeDocker()
    assert check_repo(tmp_path, docker=docker).ok
    assert docker.snapshots == [{"tracked.py": b"working = True"}]


def test_whole_project_spec_gets_tracked_support_files_and_the_overlay(tmp_path, monkeypatch):
    from dataclasses import replace

    from zhao import container_check
    from zhao.packs.checks import PYTHON_CHECK

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for path in ("tracked.py", "config.toml", "extra.txt"):
        (tmp_path / path).touch()
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.py", "config.toml"], check=True)
    monkeypatch.setattr(container_check, "check_specs",
                        lambda: [replace(PYTHON_CHECK, whole_project=True)])
    docker = FakeDocker()
    result = container_check.check_repo(tmp_path, ["tracked.py"], {"tracked.py": b"new = 1"},
                                        docker=docker)
    assert result.ok
    assert docker.snapshots == [{"tracked.py": b"new = 1", "config.toml": b""}]
    assert docker.inputs == b"/src/tracked.py\0"


def test_check_refuses_image_with_implicitly_writable_volumes(tmp_path):
    from zhao.container_check import check_repo

    (tmp_path / "source.py").touch()
    docker = FakeDocker()
    docker.volumes = {"/data": {}}
    result = check_repo(tmp_path, ["source.py"], docker=docker)
    assert not result.ok
    assert "writable volumes" in result.checks[0].error
    assert not docker.snapshots


@pytest.mark.parametrize("path", ["../outside.py", ".git/config.py", "alias/file.py", "link.py", "fifo.py"])
def test_explicit_check_refuses_unsafe_sources(tmp_path, path):
    from zhao.container_check import check_repo

    import os
    (tmp_path / "alias").symlink_to(tmp_path.parent, target_is_directory=True)
    (tmp_path / "link.py").symlink_to(tmp_path.parent / "outside.py")
    os.mkfifo(tmp_path / "fifo.py")
    docker = FakeDocker()
    result = check_repo(tmp_path, [path], {path: b"value = 1"}, docker=docker)
    assert not result.ok
    assert result.error
    assert not docker.snapshots


def require_image(image):
    for args, reason in [
        (["docker", "info"], "Docker is unavailable"),
        (["docker", "image", "inspect", image], f"check image {image} is unavailable"),
    ]:
        try:
            subprocess.run(args, check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            pytest.skip(reason)


@pytest.mark.container
@pytest.mark.parametrize(("image", "name", "good", "bad", "line"), [
    ("python:latest", "script.py", b"x = 1\n", b"x =\n", 3),
    ("golang:latest", "source.go", b"package main\n\nfunc main() {}\n",
     b"package main\nfunc (\n", 4),
    ("oven/bun:latest", "component.tsx", b"const view = <div />;\n", b"const view = <div\n", 3),
    ("oven/bun:latest", "module.js", b"import x from 'missing';\n", b"const x = ;\n", 3),
    ("elixir:latest", "source.ex", b"defmodule Example do\nend\n", b"defmodule Example do\n", 3),
])
def test_real_container_reports_diagnostic(tmp_path, image, name, good, bad, line):
    from zhao.container_check import check_repo

    require_image(image)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / name).write_bytes(good)
    result = check_repo(tmp_path, [name])
    assert result.ok, result
    [passed] = result.checks
    assert passed.exit_code == 0 and "sha256:" in passed.digest
    result = check_repo(tmp_path, [name], {name: b"\n\n" + bad})
    assert not result.ok
    [failed] = result.checks
    assert failed.exit_code not in (None, 0)
    assert failed.digest == passed.digest
    assert any(d.path == name and d.line == line for d in failed.diagnostics), result
    assert (tmp_path / name).read_bytes() == good


@pytest.mark.container
def test_real_watchdog_samples_engine_cpu_counter(tmp_path, monkeypatch):
    from dataclasses import replace

    from zhao import container_check
    from zhao.packs.checks import PYTHON_CHECK

    require_image("python:latest")
    (tmp_path / "idle.py").touch()
    spec = replace(PYTHON_CHECK, command=("python", "-I", "-c", "import time; time.sleep(8)"))
    monkeypatch.setattr(container_check, "check_specs", lambda: [spec])
    monkeypatch.setattr(container_check, "CPU_POLL_SECONDS", 0.25)
    monkeypatch.setattr(container_check, "CPU_IDLE_SECONDS", 0.75)
    result = container_check.check_repo(tmp_path, ["idle.py"])

    assert not result.ok
    [check] = result.checks
    assert check.exit_code == 137 and "no CPU progress" in check.error, result


@pytest.mark.container
def test_real_go_check_refuses_unused_import_and_unformatted_source(tmp_path):
    from zhao.container_check import check_repo

    require_image("golang:latest")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    name = "main.go"
    good = b'package main\n\nfunc main() {\n\tprintln("ok")\n}\n'
    (tmp_path / name).write_bytes(good)
    result = check_repo(tmp_path, [name])
    assert result.ok, result
    [passed] = result.checks
    assert passed.exit_code == 0 and "sha256:" in passed.digest

    unused = good.replace(b"func main() {", b'import "os/exec"\n\nfunc main() {')
    result = check_repo(tmp_path, [name], {name: unused})
    assert not result.ok
    [failed] = result.checks
    assert failed.exit_code not in (None, 0)
    assert any(d.path == name and d.line == 3 and "imported and not used" in d.message
               for d in failed.diagnostics), result
    assert (tmp_path / name).read_bytes() == good

    unformatted = b'package main\n\nfunc main() {\n    println("ok")\n}\n'
    result = check_repo(tmp_path, [name], {name: unformatted})
    assert not result.ok
    [failed] = result.checks
    assert failed.exit_code not in (None, 0)
    assert (tmp_path / name).read_bytes() == good
