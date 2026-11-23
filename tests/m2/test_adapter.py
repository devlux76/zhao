"""OpenCode reference adapter — docs/specs/m2-tests.md §5 (m2.md §3.5).

Red-first: adapters/opencode/ does not exist yet, so both tests fail with
FileNotFoundError until the adapter lands. These are static artifact checks
(JSON parses; guidance covers the loop) — no server, no network, no writes.
The artifacts live in the repo (not tmp), located relative to this file.

Keyword assertions are deliberately substantive, not exact-prose (m2-tests
§5 "guidance present"): each concept may be expressed by any of several
terms.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = ROOT / "adapters" / "opencode"


def _command_text(entry) -> str:
    cmd = entry.get("command")
    if isinstance(cmd, list):
        return " ".join(str(c) for c in cmd)
    return str(cmd)


def test_snippet_valid_json_with_mcp_local_glyphon_entry():
    path = ADAPTERS / "opencode.json.snippet"
    data = json.loads(path.read_text())  # FileNotFoundError until adapter lands
    assert isinstance(data, dict) and "mcp" in data
    mcp = data["mcp"]
    assert isinstance(mcp, dict) and mcp
    # opencode formats: flat mcp.<name> OR nested mcp.servers.<name> (the
    # fork's live config uses servers; verified during adoption).
    entries = list(mcp.values())
    servers = mcp.get("servers")
    if isinstance(servers, dict):
        entries += list(servers.values())
    found = any(
        isinstance(entry, dict)
        and entry.get("type") == "local"
        and "glyphon-mcp" in _command_text(entry)
        for entry in entries
    )
    assert found, "no mcp local command entry invoking glyphon-mcp"


def test_guidance_covers_loop_refusals_preview_first_undo():
    path = ADAPTERS / "guidance.md"
    text = path.read_text().lower()  # FileNotFoundError until adapter lands
    assert text.strip()

    def has(*words):
        return any(w in text for w in words)

    assert has("navigate", "where", "outline")                 # navigate
    assert has("address", "name_path", "inspect", "target")    # address
    assert has("replace_body", "edit")                         # edit
    assert has("validate", "validation", "parse")              # validate
    assert has("refus", "reject", "error", "ambiguous", "stale")  # refusal handling
    assert has("preview")                                      # preview-first policy
    assert has("apply", "first", "default", "dry")             # preview vs apply
    assert has("undo")                                         # when to undo
