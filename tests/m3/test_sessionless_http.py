"""Sessionless MCP (protocol 2026-07-28, e.g. OpenCode 2.x): no transport
session outlives a request, so per-client state is keyed on the client's own
``_meta`` session tag. Before the fix every call forgot activate_repo."""

import json
import urllib.request

from m2.conftest import WRITE_SOURCES
from m3.http_util import http_server, mk_repo

PROTOCOL = "2026-07-28"


def _call(url, tool, args, session=None):
    meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL,
            "io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "0"},
            "io.modelcontextprotocol/clientCapabilities": {}}
    if session is not None:
        meta["ai.opencode/sessionID"] = session
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": args, "_meta": meta}}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": "tools/call", "Mcp-Name": tool})
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode()
    if raw.lstrip().startswith("{"):
        msg = json.loads(raw)
    else:  # SSE: the last data line carries the JSON-RPC response
        msg = json.loads([ln[5:] for ln in raw.splitlines() if ln.startswith("data:")][-1])
    return json.loads(msg["result"]["content"][0]["text"])


def test_sessionless_client_keeps_its_activation(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    with http_server(root, tmp_path / "state", tmp_path) as srv:
        act = _call(srv.url, "activate_repo", {"path": str(root)}, session="ses_A")
        assert act["repo"] == str(root.resolve())
        st = _call(srv.url, "status", {}, session="ses_A")
        assert st["repo"] == str(root.resolve())
        assert "symbols" in _call(srv.url, "outline", {"path": "arith.py"}, session="ses_A")

        # Another client session never sees ses_A's activation.
        assert _call(srv.url, "status", {}, session="ses_B")["repo"] is None
        # Untagged sessionless requests stay per-request (pass root=...).
        assert _call(srv.url, "outline", {"path": "arith.py"})["error"]["code"] == "no_active_repo"
        assert "symbols" in _call(srv.url, "outline", {"path": "arith.py", "root": str(root)})


def test_sessionless_pins_and_batches_follow_the_client(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    with http_server(root, tmp_path / "state", tmp_path) as srv:
        _call(srv.url, "activate_repo", {"path": str(root)}, session="ses_A")
        applied = _call(srv.url, "text_edit", {
            "path": "arith.py", "find": "def add", "replace": "def add", "apply": True,
        }, session="ses_A")
        assert "error" not in applied
        new = _call(srv.url, "create_file", {
            "path": "extra.py", "content": "def extra():\n    return 1\n", "apply": True,
        }, session="ses_A")
        assert new["applied"] is True
        assert new["batch_id"] in _call(srv.url, "status", {}, session="ses_A")["my_batches"]
