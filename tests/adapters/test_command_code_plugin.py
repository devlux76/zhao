"""Command Code adapter: Agent Plugin manifests, skill and tool-name consistency.

Guards the shippable plugin in ``adapters/command-code`` against drift from
``pyproject.toml`` and the MCP server. Command Code loads it as an Agent
Plugins 1.0.0 plugin, so the manifests, the MCP server they register and the
skill travel together.
"""

from __future__ import annotations

import asyncio
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "adapters" / "command-code"
MANIFEST = PLUGIN / "plugin.json"
MCP_CONFIG = PLUGIN / "mcp.json"
SKILL = PLUGIN / "skills" / "zhao" / "SKILL.md"
README = PLUGIN / "README.md"

PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
# Every field plugin.json may carry under Agent Plugins 1.0.0.
MANIFEST_FIELDS = {
    "$schema", "name", "version", "description", "author", "homepage",
    "repository", "license", "keywords", "extensions",
}
NAME_PATTERN = re.compile(r"^(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _server_tool_names() -> set[str]:
    """Tool names from the live MCP registry (core + M3 write surface)."""
    import zhao.mcp_server as mcp_server

    tools = asyncio.run(mcp_server.server.list_tools())
    return {t.name for t in tools}


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m, "SKILL.md must start with YAML frontmatter"
    fields: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
    return fields


def test_plugin_json_follows_agent_plugins_1_0_0():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["$schema"] == PLUGIN_SCHEMA
    assert manifest["name"] == "zhao"
    assert NAME_PATTERN.fullmatch(manifest["name"]), "invalid Agent Plugins name"
    assert manifest["version"] == _pyproject()["project"]["version"]
    assert manifest["author"] == {"name": "devlux76"}
    assert manifest["description"].strip()
    assert manifest["homepage"] == "https://github.com/devlux76/zhao"
    unknown = set(manifest) - MANIFEST_FIELDS
    assert not unknown, f"plugin.json has fields Agent Plugins reject: {sorted(unknown)}"


def test_mcp_json_registers_pyproject_script_as_stdio():
    config = json.loads(MCP_CONFIG.read_text(encoding="utf-8"))
    assert config["$schema"] == MCP_SCHEMA
    assert set(config) == {"$schema", "mcpServers"}
    (server_name, server), = config["mcpServers"].items()
    assert server_name == "zhao"
    # Agent Plugins require "type"; Command Code runs the entry as given.
    assert server == {"type": "stdio", "command": "zhao-mcp", "args": []}
    assert server["command"] in _pyproject()["project"]["scripts"]


def test_docs_use_the_plugin_server_namespace():
    # Command Code exposes a plugin's server as <plugin>_<server>.
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    (server,) = json.loads(MCP_CONFIG.read_text(encoding="utf-8"))["mcpServers"]
    tools = _server_tool_names()
    for doc in (SKILL, README):
        text = doc.read_text(encoding="utf-8")
        namespaces = set(re.findall(r"`mcp__([a-z]+(?:_[a-z]+)*)__", text))
        assert f"{manifest['name']}_{server}" in namespaces, (
            f"{doc.name} omits the mcp__{manifest['name']}_{server}__ prefix"
        )
        documented = set(re.findall(r"`mcp__zhao_zhao__([a-z_]+)`", text))
        assert documented, f"{doc.name} shows no namespaced tool call"
        unknown = documented - tools
        assert not unknown, f"{doc.name} names tools the server does not expose: {sorted(unknown)}"


def test_skill_frontmatter_has_name_and_description():
    fields = _frontmatter(SKILL.read_text(encoding="utf-8"))
    assert fields.get("name") == SKILL.parent.name, "skill name must match its directory"
    assert fields.get("description"), "description must say when to use the skill"
    assert len(fields["description"]) <= 1024


def test_skill_backtick_tool_mentions_exist_on_server():
    text = SKILL.read_text(encoding="utf-8")
    tools = _server_tool_names()
    assert len(tools) == 20, f"expected the 20-tool surface, found {sorted(tools)}"

    # Tool calls are written as `name {args}` in the skill body.
    call_mentions = set(re.findall(r"`([a-z_]+) \{", text))
    assert call_mentions, "skill should show tool calls in backticks"
    unknown = call_mentions - tools
    assert not unknown, f"SKILL.md names tools the server does not expose: {sorted(unknown)}"

    # Every server tool is mentioned by name in backticks somewhere in the skill.
    bare_mentions = set(re.findall(r"`([a-z_]+)(?:[ `{]|$)", text, re.M))
    missing = tools - bare_mentions
    assert not missing, f"skill does not mention server tools: {sorted(missing)}"


def test_readme_lists_all_tools():
    text = README.read_text(encoding="utf-8")
    for name in sorted(_server_tool_names()):
        assert f"`{name}`" in text, f"adapter README omits tool {name}"


def test_readme_covers_install_uninstall_and_troubleshooting():
    text = README.read_text(encoding="utf-8")
    for phrase in (
        "cmd plugins add",
        "--plugin-dir",
        "~/.commandcode/plugins",
        "/plugins",
        "/mcp",
        "zhao-mcp",
        "Uninstall",
        "Troubleshooting",
    ):
        assert phrase in text, f"README omits {phrase}"
