"""OpenCode adapter: config, native skill and tool-name consistency.

The adapter is a config fragment plus an on-demand OpenCode skill. These tests
keep its tool names in sync with the live MCP registry and guard the install
instructions against drifting back to the pre-2.x config shape.
"""

from __future__ import annotations

import asyncio
import json
import re
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "adapters" / "opencode"
CONFIG = ADAPTER / "opencode.json"
SKILL = ADAPTER / "skills" / "zhao" / "SKILL.md"
GUIDANCE = ADAPTER / "guidance.md"
README = ADAPTER / "README.md"


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _server_tool_names() -> set[str]:
    import zhao.mcp_server as mcp_server

    tools = asyncio.run(mcp_server.server.list_tools())
    return {t.name for t in tools}


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m, "OpenCode SKILL.md must start with YAML frontmatter"
    fields: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
    return fields


def _documented_tools(text: str) -> set[str]:
    """Tool names the docs claim are callable: short calls and Code Mode calls."""
    short = set(re.findall(r"`([a-z_]+) \{", text))
    codemode = set(re.findall(r"tools\.zhao\.([a-z_]+)\(", text))
    return short | codemode


def test_config_parses_and_is_native_opencode_2_shape():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    server = cfg["mcp"]["servers"]["zhao"]
    assert server["type"] == "local"
    assert server["command"] == ["zhao-mcp"]
    assert server["command"][0] in _pyproject()["project"]["scripts"]
    assert "enabled" not in server, "the legacy enabled flag is not an OpenCode 2 server field"
    timeout = server["timeout"]
    assert set(timeout) == {"startup", "catalog"}
    assert all(isinstance(value, int) and value > 0 for value in timeout.values())
    assert timeout["startup"] >= 60_000, "zhao-mcp can take several seconds to start under load"


def test_skill_frontmatter_matches_opencode_discovery_rules():
    fields = _frontmatter(SKILL.read_text(encoding="utf-8"))
    assert fields.get("name") == "zhao", "OpenCode derives the skill id from its directory"
    assert fields.get("description"), "description must say when to load the skill"
    assert 1 <= len(fields["description"]) <= 1024


def test_documented_tools_exist_and_cover_the_server():
    tools = _server_tool_names()
    assert len(tools) == 18, f"expected the 18-tool surface, found {sorted(tools)}"
    for doc in (SKILL, GUIDANCE):
        text = doc.read_text(encoding="utf-8")
        documented = _documented_tools(text)
        assert documented, f"{doc.name} documents no callable tools"
        unknown = documented - tools
        assert not unknown, f"{doc.name} names tools the server does not expose: {sorted(unknown)}"
        missing = tools - documented
        assert not missing, f"{doc.name} does not document server tools: {sorted(missing)}"


def test_skill_names_every_tool_in_backticks():
    text = SKILL.read_text(encoding="utf-8")
    for name in sorted(_server_tool_names()):
        assert f"`{name}" in text, f"SKILL.md does not mention `{name}`"


def test_docs_use_the_codemode_namespace_from_the_config():
    server = next(iter(json.loads(CONFIG.read_text(encoding="utf-8"))["mcp"]["servers"]))
    for doc in (SKILL, GUIDANCE, README):
        text = doc.read_text(encoding="utf-8")
        assert f"tools.{server}." in text, f"{doc.name} omits the Code Mode namespace tools.{server}"
        assert f"{server}_" in text, f"{doc.name} omits the direct tool prefix {server}_"


def test_readme_lists_all_tools():
    text = README.read_text(encoding="utf-8")
    for name in sorted(_server_tool_names()):
        assert f"`{name}`" in text, f"README omits tool {name}"


def test_guidance_covers_revision_preview_rename_and_undo():
    text = GUIDANCE.read_text(encoding="utf-8")
    for phrase in (
        "activate_repo",
        "outline",
        "where",
        "uses",
        "impact",
        "apply=false",
        "revision",
        "strict",
        "scope_uncertain",
        "stale_revision",
        "undo",
    ):
        assert phrase in text, f"guidance.md omit {phrase}"


def test_readme_covers_project_and_global_install_and_uninstall():
    text = README.read_text(encoding="utf-8")
    for phrase in (
        "Project-level",
        "Global-level",
        ".opencode/skills",
        "~/.config/opencode/skills",
        "opencode.json",
        "Uninstall",
        "zhao-mcp",
    ):
        assert phrase in text, f"README omits {phrase}"
