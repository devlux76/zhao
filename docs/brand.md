# Zhao — Brand Bible

Status: adopted (operator directive, issue #5) · The product formerly known
as Glyphon rebrands to **Zhao** (爪) — an existing Glyphon product holds
trademark priority in this space. Code identifiers migrate in a dedicated
rename sprint after M3 exits, before M5 distribution; new copy and docs use
Zhao from now on.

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
- Asset files: pending (operator will supply; typography, logo usage, naming
  conventions, messaging, and example product copy covered by the full
  bible when it lands).

## Migration plan (staged, no stop-the-world)

1. **Now:** brand captured here; new docs/copy use Zhao; README points here.
2. **After M3 exit, before M5 distribution:** dedicated rename sprint —
   package `glyphon` → `zhao`, modules `src/zhao/`, console script
   `zhao-mcp`, env `ZHAO_STATE_DIR` (with `GLYPHON_STATE_DIR` fallback for
   migration), tests/eval/docs sweep, GitHub repo rename (operator),
   adapter configs + MCP registration updated. Trademark clearance on
   "Zhao" prudent before public distribution.
3. **M6 TS-port decision** uses the Zhao name.