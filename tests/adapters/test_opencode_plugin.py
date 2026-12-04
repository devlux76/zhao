"""OpenCode adapter: config, native skill and tool-name consistency.

The adapter is a config fragment plus an on-demand OpenCode skill. These tests
keep its tool names in sync with the live MCP registry and guard the install
instructions against drifting back to the pre-2.x config shape.
"""

from __future__ import annotations

import asyncio
import inspect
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
CLAUDE_SKILL = ROOT / "adapters" / "claude-code" / "skills" / "zhao" / "SKILL.md"
CODEX_SKILL = ROOT / "adapters" / "codex" / "zhao" / "skills" / "zhao" / "SKILL.md"
COMMAND_CODE_SKILL = ROOT / "adapters" / "command-code" / "skills" / "zhao" / "SKILL.md"
# Every doc that describes Zhao behaviour to an agent; drift is checked in all of them.
AGENT_DOCS = (SKILL, GUIDANCE, CLAUDE_SKILL, CODEX_SKILL, COMMAND_CODE_SKILL)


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
    assert len(tools) == 19, f"expected the 19-tool surface, found {sorted(tools)}"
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


def _tool_fn(name: str):
    import zhao.mcp_server as mcp_server

    return mcp_server.server._tool_manager.get_tool(name).fn


def _tool_params(name: str) -> set[str]:
    return set(inspect.signature(_tool_fn(name)).parameters)


def _server_error_codes() -> set[str]:
    """Codes the server can return: its _MESSAGES table plus every snake_case
    string literal on a refusal, error or error_code line in src/zhao."""
    import zhao.mcp_server as mcp_server

    codes = set(mcp_server._MESSAGES)
    # A refusal call may span lines, so the first-argument form is matched on the whole file.
    refusal = re.compile(r'refusal\(\s*(?:(?:b?""|[\w.]+)\s*,\s*)?"([a-z]+(?:_[a-z]+)+)"')
    literal = re.compile(r'"([a-z]+(?:_[a-z]+)+)"')
    for source in (ROOT / "src" / "zhao").glob("*.py"):
        text = source.read_text(encoding="utf-8")
        codes.update(refusal.findall(text))
        for line in text.splitlines():
            if re.search(r"_err\(|error_code", line):
                codes.update(literal.findall(line))
    return codes


def test_documented_error_codes_exist_in_the_server():
    codes = _server_error_codes()
    # Argument and result field names that look like codes; not error codes.
    non_codes = _server_tool_names() | {
        "name_path", "batch_id", "new_name", "repo_path", "new_revisions", "error_code",
        "add_alias", "body_start", "body_end", "in_symbol", "parse_errors", "sig_hash",
    }
    for tool in _server_tool_names():
        non_codes |= _tool_params(tool)
    for doc in AGENT_DOCS:
        text = doc.read_text(encoding="utf-8")
        documented = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", text)) - non_codes
        unknown = documented - codes
        assert not unknown, f"{doc.name} names error codes the server never returns: {sorted(unknown)}"
    assert "empty_batch" in codes and "empty_batch" in SKILL.read_text(encoding="utf-8")


def test_documented_call_arguments_exist_in_tool_signatures():
    tools = _server_tool_names()
    all_params = set().union(*(_tool_params(t) for t in tools))
    call = re.compile(r"`([a-z_]+) \{([^`}]*)\}`")
    checked = 0
    for doc in AGENT_DOCS:
        text = doc.read_text(encoding="utf-8")
        for tool, args in call.findall(text):
            for token in args.split(","):
                arg = re.split(r"[:=?\s]", token.strip())[0]
                if not arg or arg.startswith("..."):
                    continue
                checked += 1
                assert arg in _tool_params(tool), (
                    f"{doc.name} passes {arg!r} to {tool}, which has parameters {sorted(_tool_params(tool))}"
                )
        for arg in re.findall(r"`([a-z_]+)=(?:true|false)`", text):
            assert arg in all_params, f"{doc.name} documents {arg}=, which no tool accepts"
            checked += 1
    assert checked > 20, "the argument check found too few documented calls to mean anything"


def test_documented_rename_strict_default_matches_the_tool():
    default = inspect.signature(_tool_fn("rename")).parameters["strict"].default
    assert default is True
    for doc in (SKILL, GUIDANCE, CLAUDE_SKILL):
        text = doc.read_text(encoding="utf-8")
        assert "Strict (default)" in text, f"{doc.name} does not state the strict default"
