# Zhao — Brand Bible

Status: adopted (operator directive, issue #5) · The product formerly known
as Glyphon is now **Zhao** (爪) — an existing Glyphon product holds trademark
priority in this space. The post-M3 rename sprint is complete: package,
modules, console script, adapter registration, tests, eval and docs all use
Zhao. Legacy `GLYPHON_*` environment variables remain as migration fallbacks.
Trademark clearance on "Zhao" is prudent before public distribution.

## Identity

- **Name:** Zhao · logomark 爪 ("claw/grip") — simple enough to recognize at
  favicon size, distinctive enough to build an identity around.
- **Tagline:** *Get a grip on your code.*
- **Mission:** ZERO HALLUCINATIONS OR ACCIDENTAL OPERATIONS.
- **Promise:** Give coding agents a structural understanding of code and
  controlled mechanisms for changing it.
- **Philosophy:** Structure for addressing, text for content. (This is
  literally the engine's design: name_path addressing, byte-faithful text.)
- **Personality:** Calm, precise, capable, dependable. A precision
  engineering instrument — not a magic oracle.

## Visual direction

| Role | Color | Hex |
|---|---|---|
| Graphite | primary dark | `#101619` |
| Jade | primary accent | `#79E0BD` |
| Paper | light ground | `#EDF2EF` |
| Amber | secondary accent | `#F2B866` |

Deliberately avoid the usual AI branding vocabulary: glowing brains, circuit
boards, purple gradients, suspiciously omniscient sparkles.

## Assets

- Primary logo: horizontal glyph + wordmark.
- Standalone 爪 logomark for icons/favicons/compact branding.
- Both SVG assets use vector paths (not font-dependent text) so the glyph
  renders consistently regardless of installed fonts.
- Asset files (operator-supplied, committed):
  - [brand field guide](brand_bible/zhao-brand.html) — identity, marks, color,
    typography and voice.
  - [primary logo](brand_bible/zhao-logo.svg) — 爪 glyph + ZHAO wordmark.
  - [standalone mark](brand_bible/zhao-mark.svg) — icon/favicon form.

## Migration plan (staged, no stop-the-world)

1. **DONE:** brand captured here; new docs/copy use Zhao; README points here.
2. **DONE (bug 535fe11):** package `glyphon` → `zhao`, modules `src/zhao/`,
   console script `zhao-mcp`, primary env `ZHAO_STATE_DIR` (legacy
   `GLYPHON_STATE_DIR`, `GLYPHON_HTTP_HOST`, `GLYPHON_HTTP_PORT` still read as
   fallbacks), tests/eval/docs sweep, adapter configs + MCP registration
   (`mcp.servers.zhao`) updated, upstream repo renamed by the operator.
   Trademark clearance on "Zhao" prudent before M5 distribution.
3. **M6 TS-port decision** uses the Zhao name.