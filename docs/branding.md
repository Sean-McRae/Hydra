# Brand guidelines

## Name and idea

**Hydra** is the many-headed serpent that guards an entrance. In this project
each head is a model server or a coding agent; one body is the single config
and command that connects them.

- Name in prose: **Hydra** (capital H).
- Command name: `hydra` (lowercase, monospace).
- Tagline: **Many heads. One command.**
- Longer line: *Connect every local LLM to every coding agent.*
- Short description: *One command for every local model and every coding agent.*

The brand is technical, confident, and direct. It should feel like a sharp
developer tool, not a toy or a cloud dashboard.

## Logo system

All assets live in `assets/brand/` (and are copied into `docs/assets/brand/`
for the static site).

| File | Use |
|---|---|
| `hydra-mark.svg` | App icon, favicon, avatar, small placements, square backgrounds |
| `hydra-logo.svg` | Horizontal lockup with mark, wordmark, and tagline; light/dark documents |
| `hydra-banner.svg` | README and documentation hero, 1280 x 420 |
| `hydra-social.svg` | GitHub social preview source, 1280 x 640 |
| `hydra-architecture.svg` | Architecture diagram used in docs and README |
| `badge-license.svg`, `badge-python.svg`, `badge-providers.svg`, `badge-clients.svg` | Self-hosted README badges |
| `docs/assets/social-preview.png` | Upload-ready 1280 x 640 social preview image |

### Mark construction

- A central hexagon with an **H** monogram is the body.
- Five serpent heads fan out from the top and sides on curved necks.
- Colors flow from cyan at the core through violet to pink at the heads.
- The mark always sits on a dark ink background or is placed on one with enough
  contrast. Do not recolor individual necks or rotate the mark.
- Minimum clear space around the mark: one quarter of its width.
- Minimum digital size for the tile version: 32 px. For the mark without the
  tile: 48 px.

### What not to do

- Do not stretch, skew, rotate, add drop shadows, or outline the logo.
- Do not recolor the wordmark with unrelated colors.
- Do not place the full-color logo on a busy photo or a low-contrast light
  background without a dark backing.
- Do not change the tagline capitalization or add punctuation.
- Do not use the mark to imply endorsement by another project.

## Color

| Token | Hex | Use |
|---|---|---|
| Ink | `#070B14` | Main background |
| Panel | `#0D1426` | Cards, terminal panels |
| Panel raised | `#101B35` | Rows, nested cards |
| Border | `#1E2A52` | Hairlines and card borders |
| Cyan | `#35E7FF` | Primary accent, success highlights, model side |
| Violet | `#7C5CFF` | Secondary accent, Hydra layer, focus |
| Pink | `#F472B6` | Spark accent, terminal side of the gradient |
| Gradient | `#35E7FF → #7C5CFF → #F472B6` | Top rules, mark necks, emphasis |
| Text | `#E6F1FF` | Primary text on dark |
| Muted | `#93A9C8` | Secondary text, captions |
| Dim | `#7F96B8` | Micro labels, metadata |
| Green | `#34D399` | Success states (badges, check marks) |
| Yellow | `#FDE68A` | Warnings |

Use the dark palette as the default. Light documents may use the horizontal
logo on white with the mark tile intact. Keep body text at `#111827` on light
backgrounds.

## Typography

- **Interface and docs:** system sans stack, for example
  `"DejaVu Sans", "Segoe UI", Inter, Arial, sans-serif`.
- **Code and terminal:** `"JetBrains Mono", "Fira Code", "DejaVu Sans Mono", ui-monospace, monospace`.
- **Wordmark:** heavy geometric sans (weight 800–900), wide tracking, uppercase.
- **Eyebrows / labels:** 12–13 px, weight 700, tracking 2 px, uppercase.
- **Headings:** tight line-height (1.05–1.2), strong weight contrast with body.
- **Body:** 16–18 px on web, 15–16 px line height 1.6.

Avoid decorative scripts, serif display faces, or all-lowercase branding. The
only lowercase brand element is the command `hydra`.

## Voice

Hydra's voice is clear, practical, and quietly confident.

- Lead with the user's outcome: "Connect your model", not "Leverage our
  revolutionary AI orchestration platform."
- Use short sentences and active voice.
- Be honest about limits. Say "Codex uses the OpenAI Responses API, which Hydra exposes for every provider" and
  give the alternative.
- Show the command. A working snippet is worth more than a feature adjective.
- No emoji in product UI, documentation headings, or release assets.
- Use the check, cross, dot, and arrow glyphs already used in the CLI
  (`✓`, `✗`, `·`, `→`) for status lines.
- Bypass is "trusted local only", never the default.
- Never claim support for a backend or client that has not been implemented
  and documented.

### Example phrases

- "One command connects every local LLM to every coding agent."
- "Not tied to Ollama. Any OpenAI or Anthropic compatible endpoint."
- "OpenAI-only server? Claude Code still works. Hydra starts the bridge."
- "Inspect it first: `hydra claude --dry-run`."
- "No telemetry. No daemon. No dependencies outside Python's standard library."

## Layout and UI patterns

- Dark ink background with subtle grid and cyan/violet glows.
- Rounded panels: 20–24 px for large cards, 10–12 px for rows, 6–8 px for code.
- Borders are thin and low-contrast. Use glow and gradient sparingly for focus.
- Terminal screenshots use a three-dot window chrome, a single command per
  step, and the same dark palette as the site.
- Status symbols are colored: green check, red cross, yellow warning, violet
  dot, cyan arrow.
- Documentation diagrams read left to right: models → Hydra → agents.

## Social preview

Upload `docs/assets/social-preview.png` (1280 x 640) in GitHub repository
settings under Social preview. The source is `assets/brand/hydra-social.svg`;
regenerate both with `python3 scripts/render_screenshots.py`.

## Asset checklist for new material

- Use the current mark and wordmark from `assets/brand/`, not a redrawn copy.
- Keep the tagline exact: "Many heads. One command."
- Use the palette values above.
- Include alt text that describes the diagram or screenshot.
- Run SVG files through an XML parser and view the resulting page before
  publishing.
- Do not add third-party logos without permission. Text names of supported
  backends and clients are fine.
