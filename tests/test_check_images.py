import json
import subprocess

from zhao import cli, container_check
from zhao.packs.checks import CheckSpec


def test_refresh_reports_registry_digest_and_build_image_id(monkeypatch, capsys):
    dockerfile = "FROM upstream:latest\nRUN setup-check\n"
    specs = [
        CheckSpec("upstream:latest", ("check",), (".file",)),
        CheckSpec("zhao-check-derived:latest", ("check",), (".derived",), build=dockerfile),
    ]
    calls = []
    configured = {
        "upstream:latest": {"Id": "sha256:old-config", "RepoDigests": ["upstream@sha256:old"]},
    }

    def call(self, *args, input=None):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            if args[-1] not in configured:
                return subprocess.CompletedProcess(args, 1, b"", b"No such image")
            return subprocess.CompletedProcess(args, 0, json.dumps(configured[args[-1]]).encode(), b"")
        if args[0] == "pull":
            configured[args[-1]] = {"Id": "sha256:new-config", "RepoDigests": ["upstream@sha256:new"]}
        if args[0] == "build":
            assert input == dockerfile.encode()
            configured[args[-2]] = {"Id": "sha256:derived", "RepoDigests": []}
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(container_check, "check_specs", lambda: specs)
    monkeypatch.setattr(container_check.Docker, "call", call)
    assert cli.main(["images", "refresh"]) == 0

    assert ("pull", "upstream:latest") in calls
    assert ("build", "--pull", "--tag", "zhao-check-derived:latest", "-") in calls
    assert capsys.readouterr().out.splitlines() == [
        "upstream:latest  upstream@sha256:old → upstream@sha256:new",
        "zhao-check-derived:latest  (absent) → sha256:derived",
    ]
