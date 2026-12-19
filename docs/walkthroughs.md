# Walkthroughs

Copy-paste recipes for common setups. All commands assume Hydra is installed
and on `PATH`.

## 1. Crucible to Claude Code (and Codex, Agy)

Crucible's recommended client endpoint is its multi-protocol bridge on port
8731. It speaks Anthropic Messages, OpenAI Chat Completions, and OpenAI
Responses directly.

```bash
hydra add crucible --url http://127.0.0.1:8731
hydra test crucible --tools
hydra claude --bypass
```

For Codex (Responses API), Agy (Gemini API), or another agent:

```bash
hydra codex
hydra agy
hydra pi
hydra opencode --project ~/src/my-app
```

Check which route each launch will take:

```bash
hydra claude --dry-run   # ANTHROPIC_BASE_URL=http://127.0.0.1:8731
hydra codex --dry-run    # model_providers.hydra.base_url=http://127.0.0.1:8731/v1
```

## 2. Ollama to Claude Code through the adaptive gateway

Ollama typically exposes OpenAI Chat Completions. Hydra does not ask you to
install another proxy.

```bash
ollama serve
ollama pull qwen3-coder:30b

hydra init
# or explicitly:
hydra add ollama --model qwen3-coder:30b
hydra test ollama --tools
hydra claude --bypass --dry-run   # shows the Hydra gateway and translated route
hydra claude --bypass
```

What happens at launch: Hydra starts its gateway on an ephemeral local port,
translates Claude Code's Anthropic Messages and tool calls to Ollama's OpenAI
Chat Completions, streams the result back, records counters, and stops the
gateway when Claude Code exits. Inside Claude Code, `/model` lists every model
Ollama serves.

To use a different Ollama model for one session:

```bash
hydra pi --provider ollama --model qwen3:14b
```

To use Ollama with other agents (all through the same gateway):

```bash
hydra pi
hydra omp
hydra opencode
hydra codex
```

## 3. vLLM on another machine with an API key

The vLLM box is at `192.168.1.50`, serving `Qwen/Qwen3-Coder-30B` on port 8000
with API key auth.

```bash
export VLLM_API_KEY="your-secret"
hydra add vllm-box \
  --url http://192.168.1.50:8000/v1 \
  --protocol openai \
  --model Qwen/Qwen3-Coder-30B \
  --api-key-env VLLM_API_KEY \
  --auth bearer \
  --context 131072 \
  --max-output 32768
hydra test vllm-box --tools
hydra claude --provider vllm-box --bypass    # adaptive gateway
hydra claude --provider vllm-box --dry-run   # inspect before running
```

The key is not stored in the config; only the variable name is. To keep a local
provider active afterward, add `--no-activate` to the `add` command.

## 4. llama.cpp on port 8080 (dual protocol)

```bash
llama-server -m ~/models/qwen3-coder.gguf --port 8080 -ngl 99 -c 32768 --jinja
hydra add llamacpp --url http://127.0.0.1:8080 --protocol both
hydra models llamacpp
hydra test llamacpp --tools
hydra claude --bypass
```

If your llama.cpp build exposes only OpenAI, change to `--protocol openai`.
The Hydra gateway translates automatically for any client.

## 5. LM Studio

```bash
# Start the server in LM Studio's Developer tab first.
hydra add lmstudio --model qwen/qwen3-coder-30b
hydra test lmstudio --tools
hydra omp
hydra claude --bypass
```

## 6. LiteLLM in front of many providers

```bash
export LITELLM_MASTER_KEY="sk-local-proxy"
hydra add litellm \
  --url http://127.0.0.1:4000 \
  --protocol both \
  --model local-coder \
  --api-key-env LITELLM_MASTER_KEY \
  --auth bearer
hydra test litellm --tools
```

Use the exact model name configured in LiteLLM. If your proxy is keyless, use
`--auth none`.

## 7. One provider, several agents, no config sprawl

```bash
hydra use ollama
hydra claude --bypass
hydra pi -- -p "summarize this repo"
hydra omp --bypass
hydra opencode --project ~/src/my-app
```

Switch providers with one command and keep the same launch habits:

```bash
hydra use crucible
hydra claude --bypass
hydra use vllm-box
hydra pi
```

## 8. Use your own tool with any provider

```bash
hydra run --provider ollama -- my-agent --config ./agent.yaml
```

Inside `my-agent`:

- `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL` point at the provider.
- `ANTHROPIC_BASE_URL` points at the native Anthropic endpoint, or at Hydra's
  bridge when the provider is OpenAI-only.
- `ANTHROPIC_AUTH_TOKEN` (or `ANTHROPIC_API_KEY` for `x-api-key` providers) is set.
- `HYDRA_PROVIDER`, `HYDRA_MODEL`, `HYDRA_CONTEXT_WINDOW`, and
  `HYDRA_MAX_OUTPUT` describe the choice.

For an interactive session with the same environment:

```bash
hydra shell --provider crucible
```

## 9. Persistent local gateway

If several tools cannot be launched through Hydra, point them all at one local
gateway:

```bash
hydra gateway --provider ollama --port 8787
```

Then configure those tools with:

```text
Anthropic base URL:  http://127.0.0.1:8787
OpenAI base URL:     http://127.0.0.1:11434/v1     (native provider)
```

Any client can call `http://127.0.0.1:8787` on any of the four APIs:
`/v1/messages`, `/v1/chat/completions`, `/v1/responses`, and Gemini
`/v1beta/models/...`. Hydra translates to the provider's native endpoint when
needed, including built-in web search. The gateway has no authentication and
binds loopback by default.

## 10. OpenAI-only server + Claude Code, step by step

Start with an OpenAI-compatible server on port 1234 and confirm its models.

```bash
hydra add local-openai --url http://127.0.0.1:1234/v1 --protocol openai
hydra models
hydra test local-openai --tools
hydra claude --dry-run
```

The dry run shows:

```text
# Hydra gateway: http://127.0.0.1:8787 -> http://127.0.0.1:1234/v1 (OpenAI upstream; Anthropic translated) · model switching, limits, compaction, usage
export ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
```

`8787` in the dry run is a placeholder. At real launch, Hydra picks a free
ephemeral port, starts the gateway, points Claude Code at it, and shows the
clean launch summary (`→ Hydra · Provider / model · X context · Y max output`).
Set `HYDRA_VERBOSE=1` to see setup notes on stderr.
