# Backends

Hydra does not bundle a model server. It connects to one you already run. Any
server that speaks **OpenAI Chat Completions** or **Anthropic Messages** works.

## Protocol rules

| Protocol | Endpoint Hydra uses | Typical servers |
|---|---|---|
| `openai` | `POST <openai_base>/chat/completions`, `GET <openai_base>/models` | Ollama, LM Studio, vLLM, Jan, KoboldCpp, llama.cpp, OpenRouter, OpenAI |
| `anthropic` | `POST <anthropic_base>/v1/messages` | Anthropic API, recent llama.cpp, some gateways |
| `both` | Anthropic Messages and OpenAI Chat are both native; Responses through the gateway | Crucible bridge, llama.cpp, LiteLLM |

`<openai_base>` is `url` plus `/v1` unless `url` already ends in `/v1` or you
set `openai_url`. `<anthropic_base>` is `url` without a trailing `/v1`.

Every client launch goes through Hydra's local gateway, whatever the provider's
native protocol is. The gateway exposes Anthropic Messages, OpenAI Chat
Completions, OpenAI Responses, and Gemini `generateContent` /
`streamGenerateContent` / `countTokens`. It passes through requests natively
when the provider supports that protocol and translates the missing direction
otherwise. You never need to change the provider protocol to make a client work.
Server-side web search tools used by Claude Code and Codex are emulated by the
gateway with keyless DuckDuckGo results, so search works on every backend.

Translation covers:

- system prompts, user/assistant messages, text, images, tool calls, and tool results,
- tool definitions and tool choice,
- streaming text and reasoning deltas,
- streaming tool-call argument fragments,
- stop reasons and token usage.

It also serves `/v1/messages/count_tokens` with a local estimate. See
[architecture.md](architecture.md) for the exact mapping.

## Discovery catalog

`hydra discover` probes these base URLs in parallel. It lists a server only when
it returns a valid JSON model list.

| Port | Label | Provider id | Protocol | Priority |
|---|---|---|---|---|
| 8731 | Crucible bridge | `crucible` | both | 1 (highest) |
| 11434 | Ollama | `ollama` | openai | 2 |
| 8003 | llama.cpp | `llamacpp` | both | 3 |
| 1234 | LM Studio | `lmstudio` | openai | 4 |
| 8000 | vLLM / compatible | `vllm` | openai | 5 |
| 4000 | LiteLLM | `litellm` | both | 6 |
| 1337 | Jan | `jan` | openai | 8 |
| 5000 | Text generation server | `textgen` | openai | 9 |
| 8080 | Local OpenAI server | `local-8080` | openai | 11 |
| 8002 | llama.cpp / proxy | `llamacpp-8002` | both | 12 |
| 8745 | Crucible engine | `crucible-engine` | openai | 13 (normally key-gated) |

Discovery also accepts `--host HOST` and repeated `--url URL` for non-standard
endpoints. `--all` shows ports where nothing answered. `--json` gives machine
readable output.

`--add` creates a provider for every reachable server that does not already
exist. It does not overwrite existing providers. An auth-required server
(HTTP 401/403) is shown, but not added automatically, because Hydra has no key
for it yet.

## Recipes

### Crucible

Crucible runs as an EXL3 model engine on `127.0.0.1:8745` and is normally
fronted by its multi-protocol bridge on `127.0.0.1:8731`. Use the bridge: it
speaks OpenAI Chat Completions, OpenAI Responses, and Anthropic Messages.

```bash
hydra add crucible --url http://127.0.0.1:8731
hydra test crucible --tools
hydra claude --bypass
hydra codex
```

The `crucible` preset sets protocol `both`, context `524288`, max output
`32000`, auth `none`, and model `crucible` after probing. Adjust
`--context` or `--max-output` if your deployment differs.

If your bridge requires a key, add `--api-key-env CRUCIBLE_BRIDGE_KEY --auth bearer`.

Talking directly to the engine on `:8745` is possible but not the default path:
use the engine's API key, and remember that many advanced features (Responses,
Anthropic translation, image-cap handling) live in the bridge.

```bash
hydra add crucible-engine --url http://127.0.0.1:8745/v1 --model crucible \
  --protocol openai --api-key-env CRUCIBLE_API_KEY
```

### Ollama

Modern Ollama exposes an OpenAI-compatible API on port 11434. Some versions
also expose Anthropic Messages. Hydra deliberately treats Ollama as `openai`
and uses its own bridge for Claude Code, which works across versions.

```bash
ollama serve
ollama pull qwen3-coder:30b
hydra add ollama --model qwen3-coder:30b
hydra test ollama --tools
hydra claude --bypass
```

If Ollama runs elsewhere, pass `--url http://HOST:11434`. If you use an API key
on a proxy in front of Ollama, add `--api-key-env OLLAMA_API_KEY --auth bearer`.

To list models from the native tag endpoint, Hydra falls back to `/api/tags` if
`/v1/models` is unavailable.

### llama.cpp

Recent `llama-server` builds expose both OpenAI and Anthropic routes. Use
`--protocol both` so Claude Code takes the native Anthropic route.

```bash
llama-server -m /path/to/model.gguf --port 8080 -ngl 99 -c 32768 --jinja
hydra add llamacpp --url http://127.0.0.1:8080
hydra test llamacpp --tools
```

The model id comes from `/v1/models`. Use `--model ID` if the server does not
report one. If your build only serves OpenAI, use `--protocol openai`; Claude
Code will still work through the bridge.

### LM Studio

Start the local server in LM Studio (Developer tab), then:

```bash
hydra add lmstudio
hydra test lmstudio --tools
```

Default port is 1234. Use `--url` if changed. LM Studio is OpenAI-compatible;
Claude Code uses the automatic bridge.

### vLLM

vLLM's OpenAI server usually runs on port 8000 and may require an API key.

```bash
vllm serve Qwen/Qwen3-Coder-30B --port 8000
hydra add vllm \
  --url http://127.0.0.1:8000/v1 \
  --model Qwen/Qwen3-Coder-30B \
  --protocol openai \
  --api-key-env VLLM_API_KEY
export VLLM_API_KEY="your-key"   # if your server uses one
hydra test vllm --tools
```

Set `--context` and `--max-output` if the model list does not report your
`--max-model-len` and served limits. Claude Code uses the bridge; Pi, OMP,
OpenCode, Codex, and others use the native OpenAI route.

### LiteLLM

LiteLLM's proxy runs on port 4000 and exposes both API styles.

```bash
hydra add litellm --url http://127.0.0.1:4000 --model local-coder \
  --api-key-env LITELLM_MASTER_KEY
```

Use the exact model name configured in LiteLLM. If LiteLLM is keyless, set
`--auth none`.

### OpenRouter and cloud APIs

Hydra is local-first, but cloud endpoints are just providers.

```bash
hydra add openrouter --model qwen/qwen3-coder
export OPENROUTER_API_KEY="..."
hydra test openrouter --tools

hydra add openai --model gpt-5-codex
export OPENAI_API_KEY="..."
hydra add anthropic --model claude-sonnet-4-5
export ANTHROPIC_API_KEY="..."
```

Use `--no-activate` after `add` to keep your local provider active.

### A remote GPU box on your LAN

No SSH tunnel is required if the server is reachable from your machine.

```bash
hydra add gpu-box \
  --url http://192.168.1.50:11434 \
  --model qwen3-coder:30b \
  --protocol openai
hydra test gpu-box --tools
```

Hydra does not hardcode any LAN address. If the remote server uses a key, add
`--api-key-env GPU_BOX_KEY --auth bearer`. For a secured tunnel, point `--url`
at your local forwarded port instead.

### Any custom server

```bash
hydra add my-server \
  --url http://127.0.0.1:9000 \
  --protocol openai \
  --model my-model \
  --api-key-env MY_SERVER_KEY \
  --auth bearer \
  --context 65536 \
  --max-output 8192 \
  --header 'X-Workspace: team-a'
```

If the server speaks native Anthropic Messages instead:

```bash
hydra add my-anthropic-proxy --url http://127.0.0.1:9000 \
  --protocol anthropic --model my-model --auth x-api-key --api-key-env MY_KEY
```

If it speaks both natively:

```bash
hydra add my-gateway --url http://127.0.0.1:9000 --protocol both --model my-model
```

## Auth styles

| Style | Header sent | When |
|---|---|---|
| `none` | No key (keyless local) | Ollama, llama.cpp, LM Studio, Crucible bridge |
| `bearer` | `Authorization: Bearer KEY` | Most gateways, vLLM with `--api-key`, OpenRouter, OpenAI |
| `x-api-key` | `x-api-key: KEY` | Native Anthropic API |

When `auth` is omitted, Hydra uses `x-api-key` for `anthropic` providers and
`bearer` for everything else. A provider with no key and `auth` unset still
sends no key. Anthropic requests always include `anthropic-version: 2023-06-01`.

Keys are resolved in this order: literal `api_key` (including `${VAR}` or
`env:VAR`), then the environment variable named by `api_key_env`.

## Auto-detected limits

Hydra reads `/v1/models` and looks for these fields in the model object, its
`meta`, `metadata`, `details`, or `limits` object:

- Context: `context_window`, `context_length`, `max_context_tokens`,
  `max_model_len`, `n_ctx`, `contextWindow`, `context`.
- Output: `max_output_tokens`, `max_tokens`, `maxOutputTokens`,
  `max_completion_tokens`, `max_output`, `n_predict`.

If the endpoint reports nothing, Hydra uses the provider's configured hint or
the configurable safe fallback (`default_context_window` / `default_max_output`),
and lets you override limits per model with `"models"` in the config. Set
`--context N` and `--max-output N` on `hydra add`, or edit the config, when you
know the real limits. Nothing is hardcoded to a model name or fixed context size.

## When the protocol does not match

| Server speaks | Client needs | What Hydra does |
|---|---|---|
| OpenAI only | Anthropic (Claude Code, Aider, Goose) | Gateway translates Anthropic Messages to OpenAI Chat |
| OpenAI only | OpenAI Responses (Codex) | Gateway translates Responses to OpenAI Chat, including custom tools and web search |
| OpenAI only | Gemini (Agy) | Gateway translates Gemini to OpenAI Chat |
| Anthropic only | OpenAI Chat (Pi, OMP, OpenCode, Aider, Goose, Qwen, `hydra run`) | Gateway translates OpenAI Chat to Anthropic Messages |
| Anthropic only | OpenAI Responses (Codex) | Gateway translates Responses to Anthropic Messages |
| Anthropic only | Gemini (Agy) | Gateway translates Gemini to Anthropic Messages |
| Both | Any client | Native passthrough for Anthropic and OpenAI Chat; Responses and Gemini through the gateway |

Every combination works. Codex does not need a server with a native
`/v1/responses` endpoint, Agy does not need a native Gemini endpoint, and
Claude Code does not need a native Anthropic endpoint. Web search also works on
every combination through the gateway.
