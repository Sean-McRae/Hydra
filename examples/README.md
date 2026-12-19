# Examples

`config.json` shows a full Hydra configuration with several kinds of providers:

- **Crucible** through its dual-protocol local bridge.
- **Ollama**, **LM Studio**, and **llama.cpp** with keyless local servers.
- **vLLM** and **LiteLLM** with API keys read from environment variables.
- **OpenRouter** as a cloud OpenAI-compatible provider.
- **A remote GPU box** with a custom header.

The fastest way to create a real config is still `hydra init` or `hydra add`.
Use these files as a reference for field names.

## Copy the example

```bash
mkdir -p ~/.config/hydra
cp examples/config.json ~/.config/hydra/config.json
chmod 600 ~/.config/hydra/config.json
hydra providers
```

The keys are **not** stored in the file. Export the ones you use:

```bash
export VLLM_API_KEY="..."
export LITELLM_MASTER_KEY="..."
export OPENROUTER_API_KEY="..."
export REMOTE_LLM_KEY="..."
```

## Provider fields

| Field | Meaning |
|---|---|
| `label` | Human-readable name shown in tables and messages |
| `url` | Endpoint root. Hydra derives `/v1` for OpenAI and the root for Anthropic |
| `openai_url` | Optional explicit OpenAI base URL (may end in `/v1`) |
| `anthropic_url` | Optional explicit Anthropic base URL (no `/v1`) |
| `protocol` | `openai`, `anthropic`, or `both` |
| `model` | Model id exactly as the endpoint expects it |
| `small_model` | Optional fast/background model; defaults to `model` |
| `context_window` | Optional context size in tokens; auto-detected when omitted |
| `max_output` | Optional output token limit; auto-detected when omitted |
| `api_key` | Literal key, `${ENV_VAR}`, or `env:ENV_VAR` (prefer the next field) |
| `api_key_env` | Environment variable that holds the key |
| `auth` | `none`, `bearer`, or `x-api-key` |
| `headers` | Extra HTTP headers sent to the provider |
| `codex_wire_api` | Optional Codex override (`responses` by default) |

## Add a provider without editing JSON

```bash
hydra add my-vllm \
  --url http://127.0.0.1:8000/v1 \
  --protocol openai \
  --model Qwen/Qwen3-Coder-30B \
  --api-key-env VLLM_API_KEY \
  --auth bearer \
  --context 131072 \
  --max-output 32768
```
