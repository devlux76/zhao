"""Rebrand contract: Glyphon -> Zhao (bug 535fe11).

The package, console script, MCP registration and state-dir environment are the
public surface of the rename. The legacy ``GLYPHON_STATE_DIR`` remains as a
migration fallback; everything else is Zhao.
"""

from __future__ import annotations

import importlib.util
import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_zhao_package_importable() -> None:
    import zhao

    assert Path(zhao.__file__).parent.name == "zhao"


def test_glyphon_package_not_shadowing() -> None:
    assert not (ROOT / "src" / "glyphon").exists()
    assert importlib.util.find_spec("glyphon") is None


def test_project_metadata_uses_zhao() -> None:
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert meta["project"]["name"] == "zhao"
    assert meta["project"]["scripts"] == {
        "zhao": "zhao.cli:main",
        "zhao-mcp": "zhao.mcp_server:main",
    }
    assert meta["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/zhao"
    ]


def test_state_dir_prefers_zhao_and_falls_back(monkeypatch, tmp_path: Path) -> None:
    from zhao.mcp_server import _state_dir
    from zhao.state import default_state_dir

    primary = tmp_path / "zhao-state"
    legacy = tmp_path / "glyphon-state"
    monkeypatch.setenv("ZHAO_STATE_DIR", str(primary))
    monkeypatch.setenv("GLYPHON_STATE_DIR", str(legacy))
    assert _state_dir() == primary

    monkeypatch.delenv("ZHAO_STATE_DIR")
    assert _state_dir() == legacy

    monkeypatch.delenv("GLYPHON_STATE_DIR")
    assert _state_dir() == default_state_dir()


def test_http_env_legacy_fallback(monkeypatch) -> None:
    from zhao.mcp_server import _env

    monkeypatch.delenv("ZHAO_HTTP_HOST", raising=False)
    monkeypatch.setenv("GLYPHON_HTTP_HOST", "127.0.0.2")
    assert _env("ZHAO_HTTP_HOST", "GLYPHON_HTTP_HOST", "127.0.0.1") == "127.0.0.2"

    monkeypatch.setenv("ZHAO_HTTP_HOST", "127.0.0.3")
    assert _env("ZHAO_HTTP_HOST", "GLYPHON_HTTP_HOST", "127.0.0.1") == "127.0.0.3"


def test_mcp_server_identity() -> None:
    from zhao import mcp_server

    assert mcp_server.server.name == "zhao"
    assert "Zhao loop" in mcp_server._LOOP
    assert "Glyphon" not in mcp_server._LOOP


def test_opencode_adapter_registers_zhao() -> None:
    snippet = json.loads(
        (ROOT / "adapters" / "opencode" / "opencode.json.snippet").read_text()
    )
    servers = snippet["mcp"]["servers"]
    assert list(servers) == ["zhao"]
    assert servers["zhao"]["command"] == ["zhao-mcp"]


def test_brand_assets_are_committed_and_documented() -> None:
    assets = ("zhao-brand.html", "zhao-logo.svg", "zhao-mark.svg")
    for name in assets:
        assert (ROOT / "brand_bible" / name).is_file()
    brand = (ROOT / "docs" / "brand.md").read_text()
    for name in assets:
        assert f"brand_bible/{name}" in brand
