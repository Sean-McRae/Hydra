# Changelog

All notable changes to Hydra are recorded here.

## [Unreleased]

### Added

- Automatic per-user installation of missing agent CLIs on first launch
  (`hydra claude`, `hydra codex`, and the other agent commands). Hydra uses the
  official installer into the home directory, never sudo or a global npm
  prefix, adds the installed folder to the launch PATH, and falls back to a
  user-local npm prefix when available. Disable with `--no-install` or
  `HYDRA_NO_AUTO_INSTALL=1`.
- `hydra use <provider>` now probes the endpoint and auto-detects/saves a model
  when none is set. The home menu also offers to install a CLI when none is
  present.
- Post-exit resume hints for every agent: Hydra prints a runnable
  `hydra <agent>` resume command to stderr when an interactive session ends,
  with the real session id for Claude Code, Codex, Agy, and Qwen Code, and
  `--continue`/resume syntax for Pi, OMP, OpenCode, Aider, and Goose. Hide with
  `HYDRA_NO_RESUME_HINT=1`.
- Command-specific help: `hydra <command> --help` and `hydra help <command>`
  cover every command instead of only `add` and launch commands.
- `HYDRA_DEBUG_DIR` dumps incoming gateway request bodies as JSON to help debug
  agent tool behavior.
- `hydra update [--check]` updates an installed Hydra copy from GitHub main in
  place, or pulls a git checkout, without touching config or sessions. `--check`
  reports whether an update is available.
- `hydra remote` and Hydra Android support: interactive `hydra <agent>` launches
  run under a local PTY host with a scrollback buffer and Unix control socket.
  `hydra remote` selects a live session, starts a local HTTP/WebSocket server
  and UDP discovery on port 8766, and prints a pairing code. The Android app
  attaches to the full terminal stream, sends messages and shortcut keys, and
  keeps the session usable locally. Remote access stops with the session.
- `docs/remote.md` documents the remote protocol, security model, Android app,
  and troubleshooting.
- Universal live session transcript for Hydra Remote: the gateway records
  conversations from every supported protocol (Anthropic, OpenAI Chat, OpenAI
  Responses, Gemini) into one transcript of messages, thinking, tool calls,
  tool results, and changed files. Remote WebSocket clients can request it with
  `terminal=0`, and Hydra Android 0.2.0 uses it for its native Chat tab.
- Hydra Android 0.2.0 adds a native remote-session Chat tab with streaming
  transcript updates, plus Direct Chat: standalone chat against any
  OpenAI-compatible endpoint with saved chats, long-term memory, streaming
  replies, and web search with sources.
- Hydra Android 0.3.0 overhauls the app into a chat-first experience: the app
  opens straight into chat and finds a local model server on Wi-Fi by itself
  (Hydra gateway, Hydra proxy, llama.cpp, Ollama, Crucible, LM Studio, and
  local OpenAI servers), picks a model, and saves it. A history drawer, model
  picker, simpler settings, and a dedicated Remote tab replace the old home
  screen.
- Hydra Android 0.3.1 keeps long chats usable: token-aware context budgets,
  automatic and manual compaction with an expandable summary card, restored
  active chats and interrupted-reply drafts, and retry for failed replies.
- Hydra Android 0.3.2 uses the model's full context window (it reads `/health`
  too; Crucible's 524,288 window gives a 471,860-token budget) and gives the
  model automatic web tools: `web_search` and `fetch_url` run on their own when
  needed, return readable page text instead of only links, fall back from
  DuckDuckGo to Bing to Wikipedia, and save sources with the reply.


### Changed

- Doctor shows missing CLIs as auto-installed on launch and points a missing
  model at `hydra use <provider>`. Init's "Try it" suggests `hydra claude`
  when no CLI is installed.
- Aider launches suppress unknown-model warnings and update checks; Qwen Code
  suppresses its YOLO-without-sandbox warning when `--bypass` is used.
- CLI installer downloads use curl connect and maximum time limits so a stalled
  installer fails quickly and falls back instead of hanging.

### Fixed

- Hydra Remote now works from WSL with mirrored networking. `hydra remote` and
  `hydra remote --wsl-mirrored` open both the Windows firewall and the WSL
  Hyper-V firewall (TCP `8765` and UDP `8766`) with one Windows permission
  prompt, and use a longer, more reliable Windows LAN address lookup.
- WSL NAT detection no longer mislabels a LAN-visible `192.168.x.x` address as
  NAT when the Windows host lookup fails.
- Hydra Android holds a Wi-Fi multicast lock while scanning, so local network
  discovery works on phones that filter broadcast traffic in sleep mode.
- Launching an agent against an unreachable provider with no saved model no
  longer continues with an empty model. Hydra now stops with a clear error and
  tells you to run `hydra use <provider>` once the server is up.
- Codex web search now works when the model requests a web search together with
  another tool call. Hydra runs the search itself, keeps the results for the
  next turn, and returns only the tool calls Codex can execute. Search-only
  turns also work live end to end.

## [0.1.0] — 2026-12-19

First public release.

### Added

- Zero-dependency Python CLI for configuring local or remote LLM providers and
  coding agents.
- Automatic local endpoint discovery for Crucible, Ollama, llama.cpp, LM Studio,
  vLLM, LiteLLM, Jan, KoboldCpp, text-generation servers, and generic OpenAI or
  Anthropic servers.
- Unified local gateway for every launch: one place for model resolution,
  per-model context/output limits, output clamping, automatic compaction, and
  utilization counters.
- Live model catalog from `/v1/models` with cached snapshots, per-model config
  overrides, short-name and provider-prefix resolution, and dynamic `/model`
  switching inside launched CLIs.
- Adaptive request handling: output tokens are clamped safely, oversized prompt
  histories are compacted automatically with tool-call/result pairs preserved,
  and providers with a tool-count cap receive a trimmed list that keeps core
  coding tools first.
- Native passthrough plus bidirectional protocol translation: Anthropic
  Messages, OpenAI Chat Completions, OpenAI Responses, and Gemini API work
  against either an OpenAI-only or an Anthropic-only provider, including
  streaming, tools, freeform/custom tools (Codex `apply_patch`), results,
  thinking, images, and token counting.
- Gemini API compatibility endpoints (`/v1beta/models`, `:generateContent`,
  `:streamGenerateContent`, `:countTokens`) for Google Antigravity CLI and
  other Gemini-compatible tools.
- Built-in web-search emulation for every CLI: Claude Code's server-side
  `web_search_20250305` and Codex's Responses `web_search` use keyless
  DuckDuckGo results through the gateway; `hydra codex` enables `--search` by
  default.
- Codex launches generate a live model catalog from the installed Codex's own
  bundled metadata plus Hydra's per-model limits, removing unknown-model
  warnings, exposing every live model in Codex's `/model` picker, and keeping
  the freeform `apply_patch` tool available.
- Agy CLI adapter (`hydra agy`): merges live models and limits into
  `~/.gemini/antigravity-cli/settings.json`, preserves user entries, and uses
  the Gemini-compatible gateway with `GEMINI_API_KEY` and
  `GOOGLE_GEMINI_BASE_URL`.
- Persistent utilization counters in `~/.config/hydra/usage.json`, exposed by
  `/stats`, `/usage`, and `hydra usage` (requests, errors, input/output/cached
  tokens, compactions, per-model breakdown, last-request context utilization).
- `hydra model [ID]` to inspect the live catalog and limits or set the saved
  default model, and `hydra usage [--json] [--reset]`.
- Client adapters for Claude Code, Codex CLI, Agy CLI, Pi, Oh My Pi, OpenCode,
  Aider, Goose, and Qwen Code, plus `hydra run` and `hydra shell` for any other
  tool. Pi, OMP, OpenCode, and Agy register every live model with its own
  limits; Codex gets a generated live catalog.
- Claude Code config isolation so local model pins do not change the global
  config.
- `hydra doctor`, `hydra test`, `hydra models`, `hydra status`, and
  `hydra discover`.
- Dry-run mode that prints the exact command and redacted environment.
- User-level installer with no sudo, uninstaller, shell completions, and project
  docs.
- Branding system, SVG logo/banner/architecture diagrams, docs site, and
  screenshots.
