"""Codex CLI adapter configuration and documentation contracts."""

from __future__ import annotations

import asyncio
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "adapters" / "codex"
PLUGIN = ADAPTER / "zhao"
SKILL = PLUGIN / "skills" / "zhao" / "SKILL.md"


def _mcp_config() -> dict:
    return tomllib.loads((ADAPTER / "config.toml.snippet").read_text())["mcp_servers"]


def test_toml_registers_zhao_stdio_with_startup_margin():
    servers = _mcp_config()
    assert set(servers) == {"zhao"}
    server = servers["zhao"]
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert server["command"] == "zhao-mcp"
    assert server["command"] in scripts
    assert "url" not in server
    assert server.get("args", []) == []
    assert server["startup_timeout_sec"] > 10


def test_plugin_and_marketplace_match_standalone_config():
    market = json.loads((ADAPTER / ".agents" / "plugins" / "marketplace.json").read_text())
    (entry,) = market["plugins"]
    source = entry["source"]
    assert source["source"] == "local"
    assert (ADAPTER / source["path"]).resolve() == PLUGIN

    manifest = json.loads((PLUGIN / ".codex-plugin" / "plugin.json").read_text())
    assert entry["name"] == manifest["name"] == "zhao"
    assert (PLUGIN / manifest["skills"] / "zhao" / "SKILL.md").resolve() == SKILL
    servers = json.loads((PLUGIN / manifest["mcpServers"]).read_text())["mcpServers"]
    assert servers == _mcp_config()


def test_skill_has_codex_frontmatter():
    frontmatter = re.match(r"^---\n(.*?)\n---\n", SKILL.read_text(), re.S)
    assert frontmatter, "Codex skills require YAML frontmatter"
    assert re.search(r"^name: zhao$", frontmatter[1], re.M)
    assert re.search(r"^description: \S", frontmatter[1], re.M)


def test_documented_tool_names_match_live_registry():
    from zhao.mcp_server import server

    tools = {tool.name for tool in asyncio.run(server.list_tools())}
    assert len(tools) == 20
    (server_name,) = _mcp_config()
    skill = SKILL.read_text()
    readme = (ADAPTER / "README.md").read_text()
    for doc in (skill, readme):
        assert f"mcp__{server_name}__" in doc
        for namespace, name in re.findall(r"`mcp__(\w+?)__([a-z_]+)`", doc):
            assert namespace == server_name
            assert name in tools
        call_mentions = set(re.findall(r"`([a-z_]+) \{", doc))
        assert call_mentions <= tools, f"Unknown tools: {sorted(call_mentions - tools)}"

    skill_mentions = set(re.findall(r"`([a-z_]+)(?=[` {])", skill))
    assert tools <= skill_mentions, f"Missing tools: {sorted(tools - skill_mentions)}"
