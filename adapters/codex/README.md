# Zhao for Codex CLI

Zhao exposes symbol navigation and previewed, journaled code edits over MCP
stdio. The adapter supports Codex CLI 0.172.

## Install

Install Zhao from the repository root with `uv tool install --editable .`
(Python 3.14+), or use an existing installation. Check that
`command -v zhao-mcp` succeeds on Codex's PATH. Choose one setup below.

### Plugin

From the Zhao repository root, register the local marketplace and install
its plugin. The plugin bundles the MCP server configuration and the Zhao skill.

```bash
codex plugin marketplace add "$PWD/adapters/codex"
codex plugin add zhao@zhao-local
```

### Standalone MCP and skill

Merge [config.toml.snippet](./config.toml.snippet) into
`~/.codex/config.toml`. If `[mcp_servers.zhao]` already exists, update that
table in place. The 30-second startup timeout gives the stdio handshake time
under load. If needed, set `command` to the absolute path to `zhao-mcp`.
Use `codex mcp get zhao` to confirm standalone registration.

Install the skill from the same checkout.

```bash
mkdir -p ~/.agents/skills
ln -s "$PWD/adapters/codex/zhao/skills/zhao" ~/.agents/skills/zhao
```

## Use

Start a new Codex session and select `$zhao` for the
[workflow](./zhao/skills/zhao/SKILL.md). Start with `activate_repo {path}`.
Tools appear under the `zhao` server as `mcp__zhao__<tool>`. Activation
writes Zhao's index state and reconciles its undo journal, even when the
request only uses navigation tools.

## Uninstall

- **Plugin.** Run `codex plugin remove zhao@zhao-local` and
  `codex plugin marketplace remove zhao-local`.
- **Standalone.** Run `codex mcp remove zhao` and remove the
  `~/.agents/skills/zhao` symlink created at install.

Start a new session to use the updated configuration.

## Dogfood notes
