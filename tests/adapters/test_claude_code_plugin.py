"""Claude Code plugin adapter: manifests, skill and tool-name consistency.

Guards the shippable plugin in ``adapters/claude-code`` and the repo-root
marketplace against drift from ``pyproject.toml`` and the MCP server.
"""

from __future__ import annotations

import asyncio
import json
import re
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "adapters" / "claude-code"
SKILL = PLUGIN / "skills" / "zhao" / "SKILL.md"
MCP_SERVER = ROOT / "src" / "zhao" / "mcp_server.py"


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


def test_plugin_json_parses_and_matches_pyproject():
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    project = _pyproject()["project"]
    assert manifest["name"] == "zhao"
    assert manifest["version"] == project["version"]
    assert manifest["author"] == {"name": "devlux76"}
    assert manifest["description"].strip()
    assert manifest["homepage"] == "https://github.com/devlux76/zhao"


def test_mcp_json_command_is_pyproject_script():
    cfg = json.loads((PLUGIN / ".mcp.json").read_text())
    server = cfg["mcpServers"]["zhao"]
    scripts = _pyproject()["project"]["scripts"]
    assert server["type"] == "stdio"
    assert server["command"] in scripts
    assert server["args"] == []


def test_marketplace_json_points_at_plugin():
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    assert market["name"] == "zhao"
    assert market["owner"] == {"name": "devlux76"}
    (entry,) = market["plugins"]
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert entry["name"] == manifest["name"]
    assert entry["source"] == "./adapters/claude-code"
    assert (ROOT / entry["source"] / ".claude-plugin" / "plugin.json").is_file()
    assert entry["description"] == manifest["description"]


def test_skill_frontmatter_has_name_and_description():
    fields = _frontmatter(SKILL.read_text(encoding="utf-8"))
    assert fields.get("name") == "zhao"
    assert fields.get("description"), "description must say when to use the skill"


def test_skill_backtick_tool_mentions_exist_on_server():
    text = SKILL.read_text(encoding="utf-8")
    tools = _server_tool_names()
    assert len(tools) == 17, f"expected the 17-tool surface, found {sorted(tools)}"

    # Tool calls are written as `name {args}` in the skill body.
    call_mentions = set(re.findall(r"`([a-z_]+) \{", text))
    assert call_mentions, "skill should show tool calls in backticks"
    unknown = call_mentions - tools
    assert not unknown, f"SKILL.md names tools the server does not expose: {sorted(unknown)}"

    # Every server tool is mentioned by name in backticks somewhere in the skill.
    bare_mentions = set(re.findall(r"`([a-z_]+)(?:[ `{]|$)", text, re.M))
    missing = tools - bare_mentions
    assert not missing, f"skill does not mention server tools: {sorted(missing)}"


def test_skill_names_all_seventeen_tools_in_backticks():
    text = SKILL.read_text(encoding="utf-8")
    for name in sorted(_server_tool_names()):
        assert f"`{name}" in text, f"SKILL.md does not mention `{name}`"


def test_adapter_readme_lists_all_tools():
    text = (PLUGIN / "README.md").read_text(encoding="utf-8")
    for name in _server_tool_names():
        assert f"`{name}`" in text, f"adapter README omits tool {name}"


def test_docs_state_claude_code_tool_namespace_from_manifests():
    # Claude Code names plugin MCP tools mcp__plugin_<plugin>_<server>__<tool>.
    plugin = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())["name"]
    server = next(iter(json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]))
    prefix = f"mcp__plugin_{plugin}_{server}__"
    for doc in (SKILL, PLUGIN / "README.md"):
        assert prefix in doc.read_text(encoding="utf-8"), f"{doc.name} omits {prefix}"
