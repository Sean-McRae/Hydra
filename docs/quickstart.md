# Quick start

This guide takes you from a fresh machine to a coding agent running on your
chosen local model in about two minutes.

## 1. Install Hydra

```bash
curl -fsSL https://raw.githubusercontent.com/Sean-McRae/Hydra/main/install.sh | bash
```

The installer:

- checks for Python 3.9 or newer,
- copies Hydra to `~/.local/share/hydra`,
- links `~/.local/bin/hydra`,
- leaves existing config and other tools alone.

If `hydra` is not found afterward, add the binary directory to your path:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

For a source checkout, run `./install.sh` from the repository, or use
`./hydra` directly without installing. `pipx install .` also works.

## 2. Find your model server

```bash
hydra discover
```

Hydra probes standard local ports for Crucible, Ollama, llama.cpp, LM Studio,
vLLM, LiteLLM, Jan, KoboldCpp, text-generation servers, and generic OpenAI
servers. Example output:

```text
Local model servers on 127.0.0.1

  ✓ Crucible bridge (crucible)  http://127.0.0.1:8731
      protocol=both  models=crucible
  ! Crucible engine (crucible-engine)  http://127.0.0.1:8745  — HTTP 401 (API key required)
```

Add every reachable keyless server and pick the best default:

```bash
hydra discover --add
```

Or run the guided setup:

```bash
hydra init
```

`hydra init` runs discovery, adds providers, selects an active one (asking if
there are several and you are at a terminal), and prints the installed agent
CLIs.

No server found? Start one and retry, or add it manually:

```bash
hydra add my-server --url http://127.0.0.1:PORT --model MODEL_ID
```

## 3. Add a server manually (optional)

`hydra add` understands presets and full options.

```bash
# Crucible (recommended path: its multi-protocol bridge on :8731)
hydra add crucible --url http://127.0.0.1:8731

# Ollama on the default port
hydra add ollama

# vLLM with an API key from the environment
hydra add vllm \
  --url http://127.0.0.1:8000/v1 \
  --model Qwen/Qwen3-Coder-30B \
  --protocol openai \
  --api-key-env VLLM_API_KEY

# A server on another machine
hydra add gpu-box \
  --url http://192.168.1.50:11434 \
  --model qwen3-coder:30b \
  --protocol openai
```

When a model is omitted, Hydra asks `/v1/models` and selects the first model.
It stores every served model with its own context window and output limit when
the server reports them. Add per-model overrides with `"models"` in the config,
or set a default with `--context` and `--max-output` when a server omits limits.
See [examples/config.json](../examples/config.json) for a full config.

## 4. Verify the provider

```bash
hydra doctor
hydra test --tools
```

`hydra doctor` checks Python, config, the active provider, endpoint
reachability, the model id, and which agent CLIs are installed.

`hydra test --tools` sends one small chat request and one tool-call request.
It prints latency and the reply so you can confirm the model works before an
agent talks to it.

## 5. Launch an agent

If the agent CLI is not installed yet, Hydra installs it per-user (no sudo) on
first launch and continues automatically. Use `--no-install` to disable this.
Run `hydra update` to get the latest Hydra (`hydra update --check` only checks).
To control a live session from your phone, run `hydra remote` in a second
terminal and open Hydra Android. Download the APK from the
[Hydra Android 0.3.0 release](https://github.com/Sean-McRae/Hydra/releases/tag/android-v0.3.0).
See [Hydra Remote](remote.md) (including
[WSL networking](remote.md#wsl-windows-subsystem-for-linux)). When an interactive session exits, Hydra prints a
runnable `hydra <agent>`
resume command with the session id (or `--continue` when the CLI has no id).

```bash
# Claude Code (Anthropic API through the Hydra gateway)
hydra claude --bypass

# Codex CLI (Responses API through the Hydra gateway)
hydra codex

# Agy CLI (Gemini API through the Hydra gateway)
hydra agy

# Pi, Oh My Pi, OpenCode, Aider, Goose, Qwen Code
hydra pi
hydra omp
hydra opencode
hydra aider
hydra goose
hydra qwen
```

Notes:

- `--bypass` skips approval prompts. Use it only for trusted local models and
  workspaces. Omit it if you want to approve tool calls.
- `--dry-run` prints the exact command and environment without running or
  writing config. Secrets are redacted.
- `--provider ID` launches against a different configured provider for one run:
  `hydra pi --provider ollama --model qwen3-coder:30b`.
- Arguments for the client itself go after the Hydra options, or after `--`:
  `hydra claude -- -p "summarize this repo"`.
- Built-in web search works in every CLI. Claude Code's `WebSearch` and Codex's
  `--search` are emulated by the Hydra gateway, so no extra search key or
  configuration is needed.
- Inside the CLI, `/model` lists every model served by the provider. Switching
  adapts context and output limits, compaction thresholds, and counters on the
  next request. No restart is needed.
- Hydra prints one clean summary line at launch. Set `HYDRA_VERBOSE=1` to see
  setup notes, or use `--dry-run` to inspect the exact command.

## 6. Keep it working

```bash
hydra status                  # active provider, endpoint, model, limits, CLIs
hydra providers               # all configured providers
hydra use ollama              # switch active provider
hydra models                  # every model served, with context and output limits
hydra model                   # active model and live catalog
hydra model <id>              # set the saved default model
hydra usage                   # requests, tokens, compactions, context utilization
hydra remove old-server       # remove a provider
hydra gateway --port 8787     # persistent gateway: Anthropic + OpenAI + Responses + Gemini
```

## Optional: shell completion

```bash
# bash
hydra completion bash | sudo tee /etc/bash_completion.d/hydra >/dev/null
# or add to ~/.bashrc:
eval "$(hydra completion bash)"

# zsh
hydra completion zsh > "${fpath[1]}/_hydra"

# fish
hydra completion fish > ~/.config/fish/completions/hydra.fish
```

## Optional: environment for your own scripts

```bash
hydra env                     # exports with real values, for eval
eval "$(hydra env)"
hydra shell                   # or start a fresh shell with the variables set
hydra run -- my-agent --flag  # or run one command with the variables set
```

`hydra run` and `hydra shell` start the Hydra gateway and point both
`OPENAI_BASE_URL` and `ANTHROPIC_BASE_URL` at it, so either API works with any
provider.

## Next steps

- Choose your backend: [backends.md](backends.md)
- Read the adapter details: [clients.md](clients.md)
- Copy a full setup: [walkthroughs.md](walkthroughs.md)
- Fix a problem: [troubleshooting.md](troubleshooting.md)
