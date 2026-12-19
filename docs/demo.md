# Demo

## Self-contained demo

The demo needs only Python 3.9+ and the repository. It starts a local
OpenAI-compatible mock model server, uses a throwaway Hydra config, and runs the
real CLI through these steps:

1. `hydra add demo` — probes `/v1/models`, selects `mock-model`, and saves the provider.
2. `hydra models` — shows the auto-detected context window and output limit.
3. `hydra test demo --tools` — chat completion and tool-call probe.
4. `hydra claude --dry-run` — shows the Hydra gateway translating Anthropic to
   an OpenAI-only provider.
5. `hydra pi --dry-run` — shows the gateway config for Pi with all live models.
6. `hydra run -- python ...` — launches a child process with both gateway API
   environments, then calls the gateway from inside it.
7. `hydra model` and `hydra usage` — show the live catalog and counters.
8. `hydra providers` — lists the configured provider.
9. `hydra doctor` — checks the provider and installed CLIs.

Run it:

```bash
python3 demo/demo.py
# or
./demo/demo.sh
```

No GPU, model weights, or internet access are required. The mock server listens
only on `127.0.0.1` and exits when the demo ends.

## Screenshots

Committed images live in `docs/assets/screenshots/`:

| Image | What it shows |
|---|---|
| `terminal-quickstart.png` | Live discovery, chat and tool test, and a Claude Code dry run against Crucible |
| `terminal-doctor.png` | `hydra doctor` output including installed agent CLIs |
| `site-home.png` | The rendered documentation landing page |

### Regenerate screenshots

The screenshot generator uses the real CLI against a local Crucible endpoint on
`http://127.0.0.1:8731`. If Crucible is not reachable, it falls back to the
bundled mock server so the screenshots can still be rebuilt. It needs Chromium
or Google Chrome installed, and uses a throwaway config directory.

```bash
python3 scripts/render_screenshots.py
```

The script renders terminal panels as HTML, captures them with headless
Chromium, and writes PNGs into `docs/assets/screenshots/`. It also renders the
social preview PNG from `assets/brand/hydra-social.svg` to
`docs/assets/social-preview.png` and `assets/brand/hydra-social.png`.

To run the same commands yourself against your own server:

```bash
hydra discover
hydra add crucible --url http://127.0.0.1:8731
hydra test crucible --tools
hydra model
hydra claude --dry-run
hydra doctor
```

## Interactive tour

A quick tour you can paste into a terminal:

```bash
# 1. Find what is already running
hydra discover

# 2. Add reachable servers and pick the default
hydra discover --add
hydra status

# 3. Prove the active provider works, including tools
hydra test --tools

# 4. Inspect a launch before running it
hydra claude --dry-run

# 5. Launch an agent (use --bypass only on trusted local setups)
hydra claude --bypass

# 6. Check the whole environment
hydra doctor --full
```
