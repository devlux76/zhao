# Zhao × Claude Code plugin

A Claude Code plugin that connects Claude Code to Zhao's structural editing
surface (`surface: 1`) over MCP stdio, and ships a `zhao` skill that teaches
the navigate → address → preview → apply → validate loop. There is **no code
here beyond manifests and a skill**. The server is the `zhao-mcp` console
script shipped by the `zhao` package.

Zhao is graph, resolution and AST editing together. An applied edit, an applied
undo and a reindex re-index the changed files. Cross-file resolution is refreshed
incrementally: the written files and the files that import them. Resolution can
still leave a new call unresolved, so check `uses` after an edit. The skill's
safe-use rules (`skills/zhao/SKILL.md`, sections 2, 3a, 4, 5 and 6) cover the
current limits.

## 1. Install the server

The plugin runs `zhao-mcp` from your `PATH`, so install the package first.
Python ≥ 3.14 is required.

```bash
# from a checkout of this repository (uv, recommended)
uv tool install .          # puts zhao-mcp on PATH

# or pip, into the active environment
pip install -e .
```

Check it resolves:

```bash
command -v zhao-mcp
```

State lives in `ZHAO_STATE_DIR` when it is set, then `GLYPHON_STATE_DIR` for
pre-rebrand installations, otherwise the platform user-state directory. An
explicitly empty `ZHAO_STATE_DIR` still counts as set: it suppresses
`GLYPHON_STATE_DIR` and selects the platform default.

## 2. Install the plugin

Pick one.

**Marketplace (from GitHub):**

```
/plugin marketplace add devlux76/zhao
/plugin install zhao@zhao
```

**Local load (from a checkout, for development):**

```bash
claude --plugin-dir adapters/claude-code
```

Restart Claude Code or run `/reload-plugins` after changing plugin files.

## 3. What the plugin provides

| Component | Path | Purpose |
|---|---|---|
| Manifest | [`.claude-plugin/plugin.json`](.claude-plugin/plugin.json) | Plugin identity and version |
| MCP server | [`.mcp.json`](.mcp.json) | Starts `zhao-mcp` over stdio as server `zhao` |
| Skill | [`skills/zhao/SKILL.md`](skills/zhao/SKILL.md) | Workflow: when to use Zhao and how to edit with it |

The server exposes 20 tools.

Read and navigate: `activate_repo`, `status`, `outline`, `inspect`, `where`,
`uses`, `impact`, `search`, `diagnostics`, `read`, `reindex`, `check`. `read`
takes `path`, `offset` and `limit` and returns plain, un-numbered content.

Edit (each previews with `apply=false` by default, and `apply=true` writes and
journals): `replace_body`, `insert_adjacent`, `delete`, `text_edit`,
`apply_batch`, `rename`, `create_file`. Reverse with `undo`.

**Tool names in Claude Code.** The server key is `zhao` and the plugin is `zhao`,
so Claude Code exposes each tool as `mcp__plugin_zhao_zhao__<tool>`, for example
`mcp__plugin_zhao_zhao__activate_repo`. A separately configured Zhao server gets a
different prefix.

**Side effects.** `activate_repo` and `reindex` write index state, and activation
also reconciles the undo journal. An `undo` preview (`apply=false`) never writes source
files and never reindexes. It can create the per-repo journal, and if a legacy
shared `journal.db` exists it renames that file to `journal.db.quarantine`. It does not
migrate the journal directory, and legacy entries stay unavailable to undo. A
successful preview never authorizes a write by itself.

Verify the tool set with the official `mcp` SDK client:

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

## 4. Use it

Start with `activate_repo {path}` and check the returned `repo`. Then follow the
skill: navigate, inspect the target by `name_path`, **preview** with
`replace_body` (`apply=false`, the default), read the diff, apply, and validate
with `diagnostics` and `uses`.

`undo` reverses an applied edit. Every call previews by default; nothing is
restored until `apply:true`. `undo {path}` restores the latest journaled edit for
that path, and for one file of a rename it restores only that file. `undo
{batch_id}` restores the batch's remaining journal entries, checking every file
before any write. Restores are not atomic across files, so see `skills/zhao/SKILL.md`
section 6. Use the batch form to revert a `rename` across the files it touched.

## Troubleshooting

**`zhao-mcp` not found.** Claude Code cannot start the server because the
console script is not on `PATH`. Confirm with `command -v zhao-mcp`. If you
installed into a virtualenv, either activate it before starting Claude Code or
point `.mcp.json` at the absolute path of the script (for example
`/abs/path/.venv/bin/zhao-mcp`) in a local copy of the plugin.

**`store_locked` on `activate_repo`.** Another Zhao writer holds the store lock.
Activation waits about five seconds, then returns a structured `store_locked`
refusal. Retry once the other writer finishes, or check for a second Zhao
process on the same state directory. Do not delete the state directory to
clear a lock: the journal there is what `undo` relies on.

**`no_active_repo` on every call.** Call `activate_repo {path}` first. `status`
before activation is expected to show an empty state.

**Stale results after outside edits.** `status` lists files changed outside
Zhao as `stale`. Run `reindex`, which compares content hashes, then inspect the
target again. Structural previews refuse when indexed ranges and disk bytes
differ. In a git checkout, `reindex` covers files listed by `git ls-files`.
