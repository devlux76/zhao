# Zhao × OpenCode adapter

A native OpenCode 2.x integration: a **local MCP server** declared in
`opencode.json` plus an on-demand **`zhao` skill** that teaches the read-first
workflow. There is no plugin module and no `tool.execute` hook: OpenCode already
discovers MCP tools and loads skills, so a wrapper would only add code to
maintain. The server is the `zhao-mcp` console script shipped by the `zhao`
package; the adapter ships no runtime of its own.

Mechanisms checked in the OpenCode fork (read-only):

- `packages/schema/src/mcp.ts` — `Mcp.LocalConfig`: `type: "local"`, `command`
  as an array, `environment`, `disabled`, `codemode` and `timeout` with
  `startup`/`catalog`/`execution` fields.
- `packages/schema/src/config.ts` — top-level `mcp`, `skills` and `instructions`
  keys.
- `packages/core/src/config/normalize.ts` — `mcp.servers` is the canonical shape;
  the older `mcp.<name>` + `enabled` form is legacy and normalized.
- `packages/core/src/mcp/instructions.ts` and `packages/core/src/tool/mcp.ts` —
  MCP tools are namespaced through Code Mode by default.
- `packages/web/src/content/docs/skills.mdx` — project skill discovery at
  `.opencode/skills/<name>/SKILL.md`, global at
  `~/.config/opencode/skills/<name>/SKILL.md`.

## Components

| File | Purpose |
|---|---|
| [`opencode.json`](opencode.json) | Config fragment: `mcp.servers.zhao`, local stdio command, startup/catalog timeouts |
| [`skills/zhao/SKILL.md`](skills/zhao/SKILL.md) | On-demand skill: activate → navigate → address → preview → apply → validate → undo |
| [`guidance.md`](guidance.md) | The same workflow as a plain Markdown file for installs without skills |

The config sets `timeout.startup` to 120 s and `timeout.catalog` to 60 s because
`zhao-mcp` can take several seconds to start under load. `execution` keeps
OpenCode's 12-hour default. Omitting `disabled` or setting it to `false` enables
the server; the legacy `enabled` flag is deliberately not used.

## 1. Install the server

Python ≥ 3.14 is required. From a checkout of this repository:

```bash
uv tool install .          # puts zhao-mcp on PATH
# or: pip install -e .
command -v zhao-mcp
```

State lives in `ZHAO_STATE_DIR` when set, then `GLYPHON_STATE_DIR` for
pre-rebrand installations, otherwise the platform user-state directory. An
explicitly empty `ZHAO_STATE_DIR` still counts as set.

## 2. Install the adapter

### Project-level

From the repository root, with `PROJECT` set to the target project directory:

```bash
mkdir -p "$PROJECT/.opencode/skills"
cp -R adapters/opencode/skills/zhao "$PROJECT/.opencode/skills/"

# If the project has no opencode.json:
cp adapters/opencode/opencode.json "$PROJECT/opencode.json"
# Otherwise deep-merge the fragment into the existing config:
jq -s '.[0] * .[1]' "$PROJECT/opencode.json" adapters/opencode/opencode.json \
  > "$PROJECT/opencode.json.merged" && mv "$PROJECT/opencode.json.merged" "$PROJECT/opencode.json"
```

OpenCode discovers the project skill at `.opencode/skills/zhao/SKILL.md` and
merges the project `opencode.json` after global config. Check in both files if
the workflow should be shared with the team.

### Global-level

```bash
mkdir -p ~/.config/opencode/skills
cp -R adapters/opencode/skills/zhao ~/.config/opencode/skills/

# If there is no global config:
cp adapters/opencode/opencode.json ~/.config/opencode/opencode.json
# Otherwise deep-merge the fragment into it:
jq -s '.[0] * .[1]' ~/.config/opencode/opencode.json adapters/opencode/opencode.json \
  > ~/.config/opencode/opencode.json.merged && mv ~/.config/opencode/opencode.json.merged \
  ~/.config/opencode/opencode.json
```

Global config applies to every project; a project config can override the
server entry. If `zhao-mcp` is not on OpenCode's PATH, replace
`"command": ["zhao-mcp"]` with the absolute script path, or prepend
`"uv", "run"` to the command array. To isolate state, add an `environment`
object with `ZHAO_STATE_DIR`.

Reload the OpenCode config (or restart the client) after changing either file.
Do not install into a live configuration by hand when a supervisor owns it.

## 3. Tool names and the read-first workflow

The server exposes 20 tools. Read and navigate: `activate_repo`, `status`,
`outline`, `inspect`, `where`, `uses`, `impact`, `search`, `diagnostics`,
`read`, `reindex`, `check`. `read` takes `path`, `offset` and `limit` and
returns plain, un-numbered content. Edit (each previews with `apply=false` by default and writes
with `apply=true`): `replace_body`, `insert_adjacent`, `delete`, `text_edit`,
`apply_batch`, `rename`, `create_file`. Reverse an applied edit with `undo`.

With Code Mode enabled (the default), call them inside `execute` as
`tools.zhao.activate_repo({path: "/abs/repo"})`, `tools.zhao.outline({path})`,
`tools.zhao.uses({name_path})`, `tools.zhao.impact({name_path, depth})`,
`tools.zhao.inspect({path, name_path})`, `tools.zhao.rename({...})` and so on.
If Code Mode is off (`codemode: false` or `execute` is denied), the same tools
are exposed directly as `zhao_activate_repo`, `zhao_outline`, `zhao_rename`, etc.
The permission action names also use the `zhao_` prefix.

Start with `activate_repo {path}` and check the returned `repo`. Resolve a
symbol with `where`/`outline`/`inspect`, check callers with `uses` and blast
radius with `impact`, then preview an edit with `apply=false` (the default) and
read its `diff` and `validation` before applying it with the pinned `revision`.
Afterwards run `diagnostics` and `uses`, and check `status` for stale files.
`rename` previews candidate sites and uncertainty but no validation; keep
`strict=true`, read every site and `error.uncertainty`. To reverse the whole
rename, preview with `undo {batch_id}`, then apply with `undo {batch_id, apply:true}`. The full rules, strict rename semantics and
`stale_revision` recovery are in the skill and in `guidance.md`.

Verify the handshake and exact tool set with the official `mcp` SDK if needed:

```python
import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    params = StdioServerParameters(command="zhao-mcp")
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            print(sorted(t.name for t in (await s.list_tools()).tools))

asyncio.run(main())
```

## 4. Uninstall

Project-level:

```bash
rm -rf "$PROJECT/.opencode/skills/zhao"
jq 'del(.mcp.servers.zhao)' "$PROJECT/opencode.json" > "$PROJECT/opencode.json.tmp" \
  && mv "$PROJECT/opencode.json.tmp" "$PROJECT/opencode.json"
```

Global-level:

```bash
rm -rf ~/.config/opencode/skills/zhao
jq 'del(.mcp.servers.zhao)' ~/.config/opencode/opencode.json > ~/.config/opencode/opencode.json.tmp \
  && mv ~/.config/opencode/opencode.json.tmp ~/.config/opencode/opencode.json
```

Reload or restart OpenCode so the dropped tools and skill disappear. The
optional server uninstall is separate: `uv tool uninstall zhao` (or
`pip uninstall zhao`). The state directory holds the undo journal; leave it in
place unless you intentionally discard undo history.

## Troubleshooting

- **`zhao-mcp` not found.** OpenCode cannot start a local server whose command
  is not on its PATH. Use `command -v zhao-mcp` or set an absolute command path.
- **Server does not connect under load.** Increase `mcp.servers.zhao.timeout.startup`
  (milliseconds) in the config; 120 s is the shipped default here.
- **Tools are missing.** Confirm the key is `zhao` under `mcp.servers`, the
  server is not `disabled`, and the config was reloaded. With `execute` denied,
  look for direct `zhao_<tool>` names instead of Code Mode.
- **Skill not listed.** The `skill` tool must be allowed; the folder must be
  `skills/zhao/SKILL.md` with a unique `name: zhao` in frontmatter.
- **`no_active_repo`.** Call `activate_repo {path}` first; `status` before
  activation is an honest empty state, not an error.
- **Stale results after outside edits.** Run `reindex`, then `inspect` the target
  again and preview with the new revision.
- **`store_locked`.** Another Zhao writer holds the store lock. Retry after it
  finishes; do not delete the state directory, which holds the undo journal.
