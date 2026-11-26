# Zhao × OpenCode reference adapter

A thin wrapper that lets OpenCode drive Zhao's structural editing surface
(`surface: 1`) over MCP stdio. There is **no code here beyond config** — the
server is the `zhao-mcp` console script shipped by the `zhao` package.

Zhao is **graph + resolution + AST editing**, not AST editing alone: every
apply/undo/reindex refreshes the code graph and cross-file resolution, so the
read intelligence (`where`/`uses`/`impact`/`search`/`diagnostics`) stays true
after each mutation.

## 1. Install

From the repository root (Python ≥ 3.14):

```bash
# uv (recommended)
uv sync                 # installs zhao + the mcp SDK into .venv
uv run zhao-mcp      # smoke-run the stdio server (Ctrl-C to exit)

# or pip
pip install -e .
zhao-mcp
```

Both put the `zhao-mcp` entry point on your PATH (`pyproject.toml`
`[project.scripts]`). The server reads its state dir from `ZHAO_STATE_DIR`
when set, then `GLYPHON_STATE_DIR` for pre-rebrand installations, otherwise
the platform user-state dir.

## 2. Register the MCP server in OpenCode

Merge [`opencode.json.snippet`](./opencode.json.snippet) into your
`opencode.json` (project or global). It declares a **local** MCP server whose
command is `zhao-mcp`:

```json
{
  "mcp": {
    "servers": {
      "zhao": {
        "type": "local",
        "command": ["zhao-mcp"],
        "enabled": true
      }
    }
  }
}
```

Config shapes vary by OpenCode version/fork: entries may sit directly under
`mcp` or nested under `mcp.servers` (the snippet uses `servers`, verified
against the live fork during adoption). Some builds hot-load MCP config —
the tools appeared without a restart; if yours does not, restart OpenCode.

If `zhao-mcp` is not on OpenCode's PATH, point `command` at the interpreter
explicitly, e.g. `["uv", "run", "zhao-mcp"]` or
`["/abs/path/.venv/bin/zhao-mcp"]`. To keep state hermetic, add
`"environment": {"ZHAO_STATE_DIR": "/abs/path/state"}` to the entry.

## 3. Verify via tools/list

Confirm the handshake and the tool set (restart first if your build does not
hot-load MCP config). With the official `mcp` SDK client:

```python
import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    params = StdioServerParameters(command="zhao-mcp")
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print(sorted(t.name for t in tools.tools))

asyncio.run(main())
```

Expected tool set (12): `activate_repo`, `status`, `outline`, `inspect`,
`where`, `uses`, `impact`, `search`, `diagnostics`, `replace_body`, `undo`,
`reindex`. In OpenCode itself, the tools appear under the `zhao` MCP server
once the config is loaded.

## 4. Drive it

Follow [`guidance.md`](./guidance.md): navigate → address → **preview** →
apply → validate. Start every session with `activate_repo {path}`; `status`
before activation is an honest empty state, not an error.