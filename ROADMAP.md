# Hydra roadmap

Hydra 0.1.0 connects local models to coding agents through one adaptive gateway
with a live model catalog, model switching, limits, compaction, and usage
counters. The next rounds focus on making setup even shorter and the gateway
broader.

## Next

- **Managed local servers:** optional provider `start` commands so `hydra up`
  can start a configured Ollama, llama.cpp, vLLM, or Crucible bridge before launch.
- **Multi-provider gateway:** route `/v1/models` across several configured
  providers from one local URL, so one port serves every provider's models.
- **Import and export:** `hydra config export/import` for sharing provider
  profiles without secrets.
- **More adapters:** Crush, Continue, Cline, Zed, and generic `hydra env` recipes.
- **Richer usage views:** optional per-day history and latency summaries in
  `hydra usage`.

## Later

- Windows installation and PowerShell completion.
- Optional TUI dashboard with live endpoint health and model lists.
- Shell prompt integration and session cost/latency summaries.
- Plugin hooks for custom provider probing and custom protocol bridges.

## Non-goals

- Bundling model weights or a GPU runtime.
- Owning a cloud account or storing user prompts.
- Requiring a specific model server or a specific coding agent.

Ideas and pull requests are welcome in GitHub Discussions or Issues.
