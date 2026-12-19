# Changelog

All notable changes to Hydra are recorded here.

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
  Messages, OpenAI Chat Completions, and OpenAI Responses work against either
  an OpenAI-only or an Anthropic-only provider, including streaming, tools,
  results, thinking, images, and token counting.
- Persistent utilization counters in `~/.config/hydra/usage.json`, exposed by
  `/stats`, `/usage`, and `hydra usage` (requests, errors, input/output/cached
  tokens, compactions, per-model breakdown, last-request context utilization).
- `hydra model [ID]` to inspect the live catalog and limits or set the saved
  default model, and `hydra usage [--json] [--reset]`.
- Client adapters for Claude Code, Codex CLI, Pi, Oh My Pi, OpenCode, Aider,
  Goose, and Qwen Code, plus `hydra run` and `hydra shell` for any other tool.
  Pi, OMP, and OpenCode register every live model with its own limits.
- Claude Code config isolation so local model pins do not change the global
  config.
- `hydra doctor`, `hydra test`, `hydra models`, `hydra status`, and
  `hydra discover`.
- Dry-run mode that prints the exact command and redacted environment.
- User-level installer with no sudo, uninstaller, shell completions, and project
  docs.
- Branding system, SVG logo/banner/architecture diagrams, docs site, and
  screenshots.
