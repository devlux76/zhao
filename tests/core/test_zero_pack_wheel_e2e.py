"""Out-of-tree zero-pack wheel E2E gate (pack-plugin-split-tests.md §4 Phase 1).

Builds ``zhao-*.whl``, installs ONLY that wheel into a fresh venv outside the
repo, then drives the ``zhao`` CLI and a live ``zhao-mcp`` stdio session.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from tests.core.test_architecture_gates import REPO, _build_wheel

pytestmark = pytest.mark.skipif(shutil.which("uv") is None, reason="uv required")

TOOL_COUNT = 25


@pytest.fixture(scope="module")
def venv(tmp_path_factory) -> Path:
    base = tmp_path_factory.mktemp("zero_pack_wheel")
    assert not base.resolve().is_relative_to(REPO.resolve())
    wheel = _build_wheel(base / "dist")
    env_dir = base / "venv"
    uv = shutil.which("uv")
    subprocess.run([uv, "venv", "--python", sys.executable, str(env_dir)], cwd=base, check=True, capture_output=True)
    py = env_dir / "bin" / "python"
    subprocess.run([uv, "pip", "install", "--python", str(py), str(wheel)], cwd=base, check=True, capture_output=True, timeout=600)
    return env_dir


def _env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")}
    env["ZHAO_STATE_DIR"] = str(tmp_path / "state")
    return env


def _run(venv: Path, tmp_path: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(venv / "bin" / argv[0]), *argv[1:]], cwd=tmp_path, env=_env(tmp_path),
        capture_output=True, text=True, timeout=120, check=False,
    )


def test_wheel_installs_alone_with_zero_packs(venv, tmp_path):
    probe = (
        "import importlib.metadata as m, pathlib, zhao;"
        "names = sorted(d.metadata['Name'].lower() for d in m.distributions());"
        "print(zhao.__file__);"
        "print('\\n'.join(names))"
    )
    out = subprocess.run(
        [str(venv / "bin" / "python"), "-c", probe], cwd=tmp_path, env=_env(tmp_path),
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert Path(out[0]).resolve().is_relative_to(venv.resolve())
    assert not any(n.startswith(("zhao-pack-", "tree-sitter-")) for n in out[1:])


def test_cli_zero_packs(venv, tmp_path):
    res = _run(venv, tmp_path, "zhao", "packs", "list", "--json")
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {"packs": [], "pack_errors": []}
    res = _run(venv, tmp_path, "zhao", "images", "refresh")
    assert res.returncode == 0 and res.stdout.strip() and res.stderr == ""


def _wire(res: Any) -> tuple[bool, Any]:
    return bool(res.is_error), json.loads(res.content[0].text)


async def _session(venv: Path, tmp_path: Path, workspace: Path) -> None:
    params = StdioServerParameters(
        command=str(venv / "bin" / "zhao-mcp"), args=[], env=_env(tmp_path), cwd=str(tmp_path)
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()

        async def call(tool: str, **args: Any) -> tuple[bool, Any]:
            return _wire(await s.call_tool(tool, args))

        assert len((await s.list_tools()).tools) == TOOL_COUNT
        err, body = await call("status")
        assert not err and body["repo"] is None and body["packs"] == [] and body["surface"] == 2
        err, body = await call("activate_repo", path=str(workspace))
        assert not err and body["files"] == 0 and body["symbols"] == 0 and body["packs"] == []

        notes = workspace / "notes.txt"
        err, body = await call("create_file", path="notes.txt", content="hello\n")
        assert not err and not notes.exists()
        err, body = await call("create_file", path="notes.txt", content="hello\n", apply=True)
        assert not err and body["applied"] is True and notes.read_text() == "hello\n"
        err, body = await call("undo", path="notes.txt", apply=True)
        assert not err and not notes.exists()

        cfg = workspace / "config.toml"
        edit = {"path": "config.toml", "find": 'mode = "alpha"', "replace": 'mode = "beta"'}
        err, body = await call("text_edit", **edit)
        rev = body["revision"]
        assert not err and re.fullmatch(r"[0-9a-f]{64}", rev) and cfg.read_text() == 'mode = "alpha"\n'
        err, body = await call("text_edit", revision=rev, apply=True, **edit)
        assert not err and body["applied"] is True and cfg.read_text() == 'mode = "beta"\n'
        err, body = await call("undo", path="config.toml", apply=True)
        assert not err and cfg.read_text() == 'mode = "alpha"\n'

        err, body = await call("text_edit", **edit)
        pinned = body["revision"]
        cfg.write_text('mode = "external"\n')
        err, body = await call("text_edit", revision=pinned, apply=True, **edit)
        assert err and body["error"]["code"] == "stale_revision"
        assert cfg.read_text() == 'mode = "external"\n'

        err, body = await call("outline", path="pkg/core.py")
        assert err and body["error"]["code"] == "unsupported_language"
        assert ".py" in json.dumps(body)


def test_live_zhao_mcp_stdio_lifecycle(venv, tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "config.toml").write_text('mode = "alpha"\n')
    (workspace / "pkg" / "core.py").write_text('def greet():\n    return "hi"\n')
    asyncio.run(_session(venv, tmp_path, workspace))
