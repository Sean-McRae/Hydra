<div align="center">

<img src="assets/brand/hydra-banner.svg" alt="Hydra — Many heads. One command." width="100%">

<br>

[![License: MIT](assets/brand/badge-license.svg)](LICENSE)
[![Python 3.9+](assets/brand/badge-python.svg)](#requirements)
[![Providers: any endpoint](assets/brand/badge-providers.svg)](#supported-backends)
[![Clients: 9 agents](assets/brand/badge-clients.svg)](#supported-clients)

**One command connects every local LLM to every coding agent.**

Hydra discovers your model servers, keeps one clean provider config, and launches
Claude Code, Codex, Agy, Pi, Oh My Pi, OpenCode, Aider, Goose, Qwen Code, or your
own script against the model you chose. Every launch goes through Hydra's local
gateway: `/model` inside the CLI lists the provider's live models, adapts
context and output limits, compacts overflowing history, keeps tools and
built-in web search working, and records usage.

[Quick start](#quick-start) · [Backends](#supported-backends) · [Clients](#supported-clients) · [Docs](docs/) · [Demo](#demo) · [Troubleshooting](docs/troubleshooting.md)

</div>

---

## Why Hydra

Local LLMs usually mean a pile of environment variables, per-client config files,
and half-working protocol bridges. Hydra replaces that with one small CLI and one
JSON config.

- **Provider-agnostic.** Not tied to Ollama or one API family. Use Crucible,
  llama.cpp, LM Studio, vLLM, LiteLLM, Jan, KoboldCpp, a remote GPU box,
  OpenRouter, OpenAI, Anthropic, or any server that speaks OpenAI Chat
  Completions or Anthropic Messages.
- **Client-agnostic.** One provider config drives every agent CLI. Use Claude
  Code today, Pi tomorrow, and your own tool through `hydra run`.
- **Protocol adaptive in every direction.** Hydra's gateway exposes Anthropic
  `/v1/messages`, OpenAI `/v1/chat/completions`, OpenAI `/v1/responses`, and
  Gemini `/v1beta/models/...:generateContent` for any provider. It uses native
  passthrough when available and translates the missing direction
  automatically, including streaming, tools, freeform tools (Codex
  `apply_patch`), results, thinking, images, and token counting.
- **No capability loss — web search included.** Claude Code's server-side
  `web_search` and Codex's built-in `web_search` are emulated by the gateway
  with keyless DuckDuckGo results, so search works against any local or remote
  model server. Agy gets the same live models and tools through Gemini API
  compatibility.
- **Live model catalog.** Hydra reads every model from `/v1/models` and keeps
  per-model limits. `/model` inside a launched CLI switches models on the fly;
  requests then clamp output tokens, compact overflowing history, and update
  the utilization counters. Unknown limits use configurable defaults, never a
  hardcoded model list.
- **Discovery built in.** `hydra discover` probes standard ports in parallel,
  reads `/v1/models`, and auto-fills the model, context window, and output limit
  when the server reports them.
- **Safe by default.** API keys can come from environment variables. Existing
  Pi, OMP, and OpenCode config is preserved and backed up. Claude Code sessions
  use an isolated config so a local model pin never hijacks your normal `claude`.
  `--dry-run` shows the exact command and redacted environment without running
  or writing anything.
- **Zero runtime dependencies.** Python 3.9+ standard library only. No pip
  packages, no daemon, no telemetry, no sudo.
- **Remote from your phone.** `hydra remote` shares a live agent session with
  Hydra Android over your local network. See every line, send prompts, and use
  slash commands from the full terminal. See [Hydra Remote](docs/remote.md).
- **Ready to verify.** `hydra doctor` checks Python, config, provider
  reachability, the selected model, and which agent CLIs are installed.
  `hydra test --tools` proves chat and tool calling before you open an agent.

<p align="center">
  <img src="assets/brand/hydra-architecture.svg" alt="Hydra architecture: model servers on the left, Hydra core in the middle, coding agents on the right" width="100%">
</p>

## Quick start

### Install

```bash
curl -fsSL https://raw.githubusercontent.com/Sean-McRae/Hydra/main/install.sh | bash
```

The installer puts Hydra in `~/.local/share/hydra` and links
`~/.local/bin/hydra`. It needs `curl`, `tar`, and Python 3.9 or newer. No sudo.
Update later with `hydra update`; add `--check` to see if an update is
available without installing it.

Other options:

```bash
# From a clone
git clone https://github.com/Sean-McRae/Hydra.git
cd hydra
./install.sh

# Run directly without installing
./hydra --help

# pip / pipx (installs the `hydra` console command from pyproject.toml)
pipx install .
```

### Control a session from your phone

```bash
# Terminal 1
hydra claude --bypass

# Terminal 2
hydra remote
```

Pick the live session. Then open Hydra Android, open the **Remote** tab, and
enter the pairing code once. The app finds the session automatically on the same
Wi-Fi and remembers this device for later sessions on that computer. Download
the APK from
[Hydra Android 0.3.2](https://github.com/Sean-McRae/Hydra/releases/tag/android-v0.3.2),
read the [Hydra Android guide](docs/android.html), or read
[Hydra Remote](docs/remote.md). On WSL2, run `hydra remote --wsl-mirrored`
(approve the one Windows firewall prompt), restart WSL if it asks, then run
`hydra remote` so the phone can reach the session on the LAN.

If `~/.local/bin` is not on your `PATH`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

### Connect a provider

```bash
hydra init
```

`hydra init` scans the standard local ports, lists what it finds, saves the
providers, selects the best one, and shows which agent CLIs are installed.

Prefer explicit commands? Both work:

```bash
# Crucible through its multi-protocol bridge
hydra add crucible --url http://127.0.0.1:8731

# Ollama (OpenAI-compatible API)
hydra add ollama

# llama.cpp, LM Studio, vLLM, LiteLLM
hydra add llamacpp --url http://127.0.0.1:8080
hydra add lmstudio
hydra add vllm --url http://127.0.0.1:8000/v1 --model Qwen/Qwen3-Coder-30B --api-key-env VLLM_API_KEY

# A remote machine on your LAN
hydra add gpu-box --url http://192.168.1.50:11434 --model qwen3-coder:30b
```

### Prove it works

```bash
hydra test crucible --tools
```

```text
Testing Crucible
  · provider: crucible
  · protocol: both
  · endpoint: http://127.0.0.1:8731/v1
  · model:    crucible
  · api key:  not set (keyless)
  ✓ model list reachable (1 model)
  ✓ chat completion in 0.12s — HYDRA_OK
  ✓ tool call emitted in 1.91s

  ✓ provider is ready
```

### Launch an agent

```bash
hydra claude          # Claude Code
hydra codex           # Codex CLI
hydra agy             # Agy CLI (Google Antigravity)
hydra pi              # Pi
hydra omp             # Oh My Pi
hydra opencode        # OpenCode
hydra aider           # Aider
hydra goose           # Goose
hydra qwen            # Qwen Code
```

If an agent CLI is missing, Hydra installs it for you on first launch into
your home directory (no sudo) and starts it right away. Pass `--no-install` or
set `HYDRA_NO_AUTO_INSTALL=1` to skip automatic installation.

Add `--bypass` on a trusted local setup to skip per-tool approval prompts. Use
`--dry-run` to inspect the command and environment first.

```bash
hydra claude --bypass
hydra claude --dry-run
```

Each launch starts a temporary gateway and prints one clean line such as
`Hydra · Crucible / crucible · 524,288 context · 32,000 max output`. Inside the
agent, `/model` lists the live catalog; switching adapts limits, compaction,
and counters immediately. When an interactive session exits, Hydra prints a
ready-to-run command to resume it, such as
`hydra claude --bypass --resume <session-id>`. Check progress anytime:

```bash
hydra model                 # show active model and every live model's limits
hydra model <id>            # set the saved default model
hydra usage                 # requests, tokens, compactions, context utilization
```

## See it running

<p align="center">
  <img src="docs/assets/screenshots/terminal-quickstart.png" alt="Hydra terminal: discover, test with tools, and dry-run Claude Code" width="92%">
</p>

<p align="center"><em>Captured against a local Crucible endpoint. Your paths, models, and listeners will differ.</em></p>

<p align="center">
  <img src="docs/assets/screenshots/site-home.png" alt="Hydra documentation site" width="92%">
</p>

## Supported backends

Hydra works with any endpoint that exposes **OpenAI Chat Completions**
(`/v1/chat/completions`) or **Anthropic Messages** (`/v1/messages`). The
gateway always exposes Anthropic, OpenAI Chat, OpenAI Responses, and Gemini API
on the local side, and translates whichever direction the upstream is missing.

| Backend | Default endpoint | Protocol | Notes |
|---|---|---|---|
| **Crucible** | `http://127.0.0.1:8731` | both | Recommended path is the multi-protocol bridge. `hydra add crucible` uses it. |
| **Ollama** | `http://127.0.0.1:11434` | OpenAI | Any client works through the Hydra gateway, which translates Anthropic and Responses to Ollama's OpenAI API. Every pulled model is available for `/model` switching. |
| **llama.cpp** | `http://127.0.0.1:8080` or `:8003` | both | Native Anthropic and OpenAI on recent `llama-server` builds. |
| **LM Studio** | `http://127.0.0.1:1234` | OpenAI | Start the local server in LM Studio, then `hydra add lmstudio`. |
| **vLLM** | `http://127.0.0.1:8000/v1` | OpenAI | Pass `--api-key-env VLLM_API_KEY` if your server requires a key. |
| **LiteLLM** | `http://127.0.0.1:4000` | both | One endpoint in front of many providers. |
| **Jan** | `http://127.0.0.1:1337` | OpenAI | Detected by `hydra discover`. |
| **KoboldCpp / text-generation-webui** | `:5001` / `:5000` | OpenAI | Detected by `hydra discover`. |
| **OpenRouter** | `https://openrouter.ai/api/v1` | OpenAI | `hydra add openrouter`, then set `OPENROUTER_API_KEY`. |
| **OpenAI / Anthropic** | official APIs | both / Anthropic | Presets available; keys come from the standard environment variables. |
| **Any custom server** | your URL | choose | `hydra add my-server --url ... --protocol openai|anthropic|both` |

Discovery is a convenience, not a limit. If a server runs on a non-standard port
or another host, add it directly with `hydra add`.

> **Mixed protocols?** You do not need a separate proxy. `hydra claude`,
> `hydra codex`, `hydra agy`, and every other launcher start Hydra's gateway on
> `127.0.0.1` automatically. For a persistent URL, run
> `hydra gateway --port 8787`; it serves Anthropic, OpenAI Chat, OpenAI
> Responses, Gemini API, `/v1/models`, `/health`, and `/stats`.

See [docs/backends.md](docs/backends.md) for recipes and protocol details.

## Supported clients

| Client | Command | How Hydra connects it | Bypass flag |
|---|---|---|---|
| **Claude Code** | `hydra claude` | Gateway Anthropic URL, adaptive context/output env, isolated config directory, emulated server-side web search. | `--permission-mode bypassPermissions` |
| **Codex CLI** | `hydra codex` | Gateway Responses URL, generated live model catalog for `/model` and `apply_patch`, `--search` web search, custom `hydra` provider. | `--dangerously-bypass-approvals-and-sandbox` |
| **Agy CLI** | `hydra agy` | Gemini API compatibility at the gateway; merges live models into `~/.gemini/antigravity-cli/settings.json`. | `--dangerously-skip-permissions` |
| **Pi** | `hydra pi` | Registers every live model under `hydra-<provider>` in `~/.pi/agent/models.json`; gateway base URL. | `--approve` |
| **Oh My Pi (omp)** | `hydra omp` | Merges every live model into `~/.omp/agent/models.yml`; pins subagent roles. | `--approval-mode yolo` |
| **OpenCode** | `hydra opencode` | Merges every live model and limits into the project's `opencode.json`; launches in `--project DIR`. | Permission allow block |
| **Aider** | `hydra aider` | LiteLLM env vars and route-prefixed model id through the gateway. | `--yes-always` |
| **Goose** | `hydra goose` | `GOOSE_PROVIDER`, gateway host/path, model, and key env vars. | `GOOSE_MODE=auto` |
| **Qwen Code** | `hydra qwen` | OpenAI-compatible gateway environment variables. | `--yolo` |
| **Anything else** | `hydra run -- cmd` | Exports both gateway URLs (`OPENAI_BASE_URL` and `ANTHROPIC_BASE_URL`) for the command. | your tool's flag |
| **Interactive shell** | `hydra shell` | Same gateway environment inside a fresh shell. | n/a |

Common launch options work on every client:

```bash
hydra pi --provider ollama --model qwen3-coder:30b
hydra opencode --project ~/src/my-app --bypass
hydra claude --dry-run
hydra run --provider crucible -- my-tool --flag value
```

Client-specific details and the exact files Hydra touches are in
[docs/clients.md](docs/clients.md).

## Commands

| Command | What it does |
|---|---|
| `hydra` | Dashboard in a terminal; quick menu when interactive |
| `hydra init [--yes]` | Discover servers and CLIs, create config, choose an active provider |
| `hydra discover [--add] [--json] [--all]` | Scan local ports and list reachable model servers |
| `hydra add <name> [options]` | Add or update any provider endpoint |
| `hydra providers` | List configured providers and the active one |
| `hydra use <provider>` | Switch the active provider |
| `hydra remove <provider>` | Remove a provider from config |
| `hydra models [provider] [--json]` | List served models with detected context and output limits |
| `hydra model [ID]` | Show live models and limits, or set the saved default model |
| `hydra usage [--json] [--reset]` | Show requests, tokens, compactions, and context utilization |
| `hydra test [provider] [--tools]` | Check model list, chat completion, and optional tool calling |
| `hydra doctor [--full]` | Check Python, config, provider, models, and installed CLIs |
| `hydra status [--offline]` | Show active provider, endpoint, model, limits, and CLI availability |
| `hydra env [--provider ID] [--redact]` | Print shell exports for the active provider |
| `hydra gateway [--port 8787]` | Run a persistent gateway with Anthropic, OpenAI Chat, OpenAI Responses, and Gemini APIs |
| `hydra completion bash\|zsh\|fish` | Print a shell completion script |
| `hydra install [--bin-dir DIR]` | Link `hydra` into `~/.local/bin` |
| `hydra version` | Print the version |

Full option reference: [docs/cli-reference.md](docs/cli-reference.md).

## Configuration

Hydra stores configuration at `~/.config/hydra/config.json` with mode `600`.
Override the location with `HYDRA_HOME` (directory) or `HYDRA_CONFIG` (file).

```json
{
  "version": 1,
  "active": "crucible",
  "providers": {
    "crucible": {
      "label": "Crucible",
      "url": "http://127.0.0.1:8731",
      "protocol": "both",
      "model": "crucible",
      "context_window": 524288,
      "max_output": 32000,
      "auth": "none"
    },
    "vllm": {
      "label": "vLLM",
      "url": "http://127.0.0.1:8000/v1",
      "protocol": "openai",
      "model": "Qwen/Qwen3-Coder-30B",
      "api_key_env": "VLLM_API_KEY",
      "auth": "bearer"
    }
  },
  "settings": {
    "request_timeout_s": 30,
    "isolate_claude": true
  }
}
```

- `url` is the endpoint root. Hydra derives `/v1` for OpenAI and the root for
  Anthropic. Use `openai_url` / `anthropic_url` for unusual layouts.
- API keys can be literal, `${ENV_VAR}`, `env:ENV_VAR`, or referenced with
  `api_key_env` (recommended). `hydra env --redact` hides them in output.
- `context_window` and `max_output` are optional; Hydra reads `/v1/models` when
  the server reports them. Add `"models": {"id": {"context": ..., "max_output": ...}}`
  for per-model overrides when a server omits limits. If a model has no limit
  metadata, Hydra uses `default_context_window` / `default_max_output` or the
  built-in safe fallback.
- Live catalog snapshots are cached under `~/.config/hydra/catalogs/`, and
  utilization counters live in `~/.config/hydra/usage.json`.
- A complete multi-provider example lives in
  [examples/config.json](examples/config.json).

## Demo

Run the self-contained demo. It starts a mock OpenAI-compatible server, creates
a throwaway Hydra config, and runs the real CLI through discovery, model
probing, chat and tool checks, dry-run, the protocol bridge, and doctor. No GPU,
model weights, or network access are needed.

```bash
python3 demo/demo.py
```

Walkthroughs with real servers: [docs/walkthroughs.md](docs/walkthroughs.md).
Demo notes: [docs/demo.md](docs/demo.md).

## Requirements

- **Python 3.9 or newer** on Linux or macOS. (Windows has not been tested yet.)
- `bash`, `curl`, and `tar` for the one-line installer.
- Any OpenAI-compatible or Anthropic-compatible model server you want to use.
- One or more agent CLIs of your choice. Hydra installs a missing CLI per-user
  on first launch (no sudo).

## Documentation

| Document | Contents |
|---|---|
| [Quick start](docs/quickstart.md) | Install, connect, verify, and launch step by step |
| [Backends](docs/backends.md) | Every supported server, protocol rules, discovery catalog, remote hosts |
| [Clients](docs/clients.md) | Adapter behavior, env variables, config files, bypass flags, caveats |
| [CLI reference](docs/cli-reference.md) | Every command, option, environment variable, and config field |
| [Architecture](docs/architecture.md) | Components, request flow, bridge protocol mapping, safety model |
| [Walkthroughs](docs/walkthroughs.md) | Crucible, Ollama, vLLM, llama.cpp, remote GPU, OpenAI-only + Claude Code |
| [Troubleshooting](docs/troubleshooting.md) | Common errors and how to diagnose them |
| [Demo](docs/demo.md) | Self-contained demo and screenshot regeneration |
| [Branding](docs/branding.md) | Logo, colors, typography, voice, and asset usage |
| [Contributing](CONTRIBUTING.md) | Development setup, design rules, adding providers and clients |
| [Security](SECURITY.md) | Reporting and security model |
| [Roadmap](ROADMAP.md) | What comes next |
| [Changelog](CHANGELOG.md) | Release history |

## Project layout

```text
hydra/
├── hydra                     executable launcher
├── hydra_cli/
│   ├── cli.py                commands and dashboard
│   ├── config.py             config, URL rules, HTTP helpers, model parsing
│   ├── discovery.py          port catalog, presets, auto-add
│   ├── catalog.py            live model catalog, per-model limits, resolution, cache
│   ├── bridge.py             unified gateway: routing, limits, compaction, counters, web search
│   ├── translate.py          bidirectional Anthropic <-> OpenAI Chat/Responses translation
│   ├── gemini.py             Gemini API <-> OpenAI/Anthropic translation and streaming
│   ├── web_search.py         keyless DuckDuckGo search for emulated server tools
│   ├── usage.py              persistent utilization counters with file locking
│   ├── clients.py            adapters for agents, run, shell
│   ├── health.py             test and doctor checks
│   └── ui.py                 terminal presentation
├── tests/                    65 unit and integration tests, mock model server
├── demo/                     self-contained demo
├── examples/                 full example config
├── assets/brand/             SVG mark, logo, banner, badges, architecture, social
├── docs/                     guides, docs site, screenshots, brand assets
├── install.sh / uninstall.sh
└── pyproject.toml
```

## Verification status

Hydra 0.1.0 was tested on Linux with Python 3.13. The automated suite has 65
tests, including live gateway checks for model switching, output clamping,
automatic compaction, tool-list adaptation, persistent counters, Gemini API
conversion and streaming, Anthropic server-side web-search emulation, Codex
Responses web-search loops, custom/freeform tool translation, Anthropic native
passthrough, and OpenAI Chat/Responses translation in both directions.

Live checks against Crucible on `127.0.0.1:8731` passed for `hydra test --tools`,
Claude Code (including built-in WebSearch), Codex CLI in interactive and
non-interactive mode (including `--search` and `apply_patch`), Agy CLI in
interactive and non-interactive mode (including live tool calls), Pi, and
OpenCode. Interactive `/model` switching was verified in Pi and Claude Code
against a multi-model OpenAI-compatible server: the model changed, context and
output limits adapted, and utilization counters updated. Other servers and
client versions may differ; report issues with the exact provider and client
versions.

## License

MIT © 2026 Sean McRae. See [LICENSE](LICENSE).
