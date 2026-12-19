# Clients

Hydra has one adapter per agent. Each adapter reads the active provider (or
`--provider ID`), resolves the selected model from the live catalog, and
launches the agent through Hydra's local gateway. That gives every client the
same `/model` switching, per-model limits, compaction, output clamping,
utilization counters, and working tools — including web search.

## Common launch options

```text
hydra <agent> [--provider ID] [--model ID] [--small ID] [--bypass]
              [--project DIR] [--no-isolate] [--no-install] [--dry-run]
              [-- agent args...]
```

- `--provider ID` — use a configured provider other than the active one.
- `--model ID` — override the provider model for this launch.
- `--small ID` — override the small/fast model.
- `--bypass` — skip approval prompts, mapped to each agent's own flag.
- `--project DIR` — project directory for OpenCode (default: current directory).
- `--no-isolate` — do not isolate Claude Code's settings directory.
- `--no-install` — do not auto-install a missing agent CLI (also
  `HYDRA_NO_AUTO_INSTALL=1`). Missing CLIs install per-user, without sudo, on
  first launch.
- `--dry-run` — print the command and redacted environment. No config writes,
  no bridge started, no agent launched.
- Everything after the first unknown argument or after `--` goes to the agent.
  Put Hydra options before the agent's own arguments:
  `hydra claude --bypass -- -p "explain this repo"`.

`hydra launch <agent>` is the same as `hydra <agent>`. Run
`hydra <command> --help` or `hydra help <command>` for command-specific help.

## Resume after exit

When an interactive agent exits, Hydra prints a runnable resume command to
stderr. It keeps the same provider and `--bypass` choice, and uses the real
session id when the CLI saves one. Set `HYDRA_NO_RESUME_HINT=1` to hide it.

| Agent | Resume hint |
|---|---|
| Claude Code | `hydra claude [--bypass] --resume <session-id>` (or `--continue`) |
| Codex CLI | `hydra codex [--bypass] resume <session-id>` (or `resume --last`) |
| Agy CLI | `hydra agy [--bypass] --conversation <id>` (or `--continue`) |
| Pi / OMP / OpenCode | `hydra <agent> [--bypass] --continue` |
| Aider | `hydra aider [--bypass] --restore-chat-history` (same folder) |
| Goose | `hydra goose [--bypass] session --resume` |
| Qwen Code | `hydra qwen [--bypass] --resume <session-id>` (or `--continue`) |

## Claude Code — `hydra claude`

**Protocol:** Anthropic Messages through the gateway. `ANTHROPIC_BASE_URL`
points at Hydra's local gateway, which uses native Anthropic passthrough or
translates to an OpenAI-only provider.

**Environment Hydra sets:**

| Variable | Value |
|---|---|
| `ANTHROPIC_BASE_URL` | Hydra gateway URL |
| `ANTHROPIC_AUTH_TOKEN` | Provider key, or `local` for keyless providers (non-`x-api-key`) |
| `ANTHROPIC_API_KEY` | Provider key (only for `auth: x-api-key`) |
| `ANTHROPIC_MODEL` | Selected model |
| `ANTHROPIC_SMALL_FAST_MODEL` | Small model (defaults to selected model) |
| `ANTHROPIC_DEFAULT_HAIKU_MODEL` | Small model |
| `ANTHROPIC_DEFAULT_SONNET_MODEL` / `ANTHROPIC_DEFAULT_OPUS_MODEL` | Selected model |
| `CLAUDE_CODE_SUBAGENT_MODEL` | Selected model |
| `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY` | `1` |
| `CLAUDE_CODE_MAX_CONTEXT_TOKENS` | Selected model's context window |
| `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | Context window when it is at least 100,000 tokens (Claude Code ignores smaller values) |
| `CLAUDE_CODE_MAX_OUTPUT_TOKENS` | Provider `max_output`, when known (existing value respected) |
| `API_TIMEOUT_MS` | `900000` default |
| `CLAUDE_STREAM_IDLE_TIMEOUT_MS` / `CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS` | `900000` default |
| `CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS` | `1800000` default |
| `API_FORCE_IDLE_TIMEOUT` | `0` |
| `CLAUDE_CODE_ATTRIBUTION_HEADER` | `0` |
| `CLAUDE_CODE_ENABLE_FINE_GRAINED_TOOL_STREAMING` | `1` |
| `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL` | `1h` |

Hydra removes inherited `CLAUDE_CODE_CHILD_SESSION`, `CLAUDE_CODE_SESSION_ID`,
`CLAUDE_CODE_ENTRYPOINT`, messaging/session-attended markers, `CLAUDE_PID`, and
`CLAUDECODE` so every launch is a clean top-level session. It also removes
Bedrock/Vertex switches and flags that disable auto-compaction or unknown-model
window enforcement.

**Config isolation:** Claude Code persists the active model in
`~/.claude/settings.json`. Hydra creates `~/.config/hydra/claude/`, symlinks
your skills, agents, commands, plugins, projects, history, and credentials from
`~/.claude`, and gives the isolated directory its own `settings.json` copied
without the `model` key. `CLAUDE_CONFIG_DIR` points there, so launching against
a local model never changes your plain `claude` defaults. Set
`--no-isolate` or `CLAUDE_CONFIG_DIR` to opt out.

**Built-in web search:** Claude Code's `WebSearch` uses Anthropic's server-side
`web_search_20250305` tool. The gateway intercepts that sub-request, runs a
keyless DuckDuckGo search, and returns standard `server_tool_use`,
`web_search_tool_result`, and summary text blocks, so search works against any
provider instead of failing on a local model. No extra configuration or API key
is needed. `WebFetch` stays client-side and works normally.

**Bypass:** `--bypass` adds `--permission-mode bypassPermissions`.

**Files touched:** only the isolated config directory above (created at launch,
not during `--dry-run`).

## Codex CLI — `hydra codex`

**Protocol:** OpenAI Responses API through the gateway. Hydra exposes
`/v1/responses` for every provider and translates to Anthropic or OpenAI Chat
when the provider does not serve Responses natively. Hydra passes a complete
custom provider on the command line, so it does not edit
`~/.codex/config.toml`.

```text
codex -m MODEL
  -c model_provider="hydra"
  -c model_providers.hydra.name="Hydra"
  -c model_providers.hydra.base_url="http://.../v1"
  -c model_providers.hydra.env_key="HYDRA_PROVIDER_KEY"
  -c model_providers.hydra.wire_api="responses"
```

`HYDRA_PROVIDER_KEY` holds the key or `local`. `OPENAI_BASE_URL`,
`OPENAI_API_KEY`, and `OPENAI_MODEL` are also exported for tools Codex spawns.

**Live model catalog:** at launch Hydra reads the installed Codex's own bundled
catalog (`codex debug models --bundled`) and writes
`~/.config/hydra/codex/<provider>-models.json`. Every model in Hydra's live
catalog is registered with its real context window, and Codex starts with
`-c model_catalog_json=...`. This removes Codex's unknown-model warning, keeps
Codex's freeform `apply_patch` tool available, and makes Codex's own `/model`
picker list only the provider's live models. If the installed Codex has no
`debug models` command, Hydra falls back to `-c model_context_window=...` and
`-c model_auto_compact_token_limit=...` as before.

**Built-in web search:** Hydra adds `--search` to every Codex launch. Codex's
Responses `web_search` tool is emulated by the gateway with keyless DuckDuckGo
results and `web_search_call` items, so search works through any provider.

**Tool compatibility:** Responses freeform tools such as `apply_patch` are
translated as normal function tools for Chat/Anthropic backends and converted
back to `custom_tool_call` items, including multi-turn history and streaming.

Hydra also passes `--no-daemon` so Codex runs embedded for that launch; this
avoids the shared-background-server warning that `-c` overrides trigger in the
interactive TUI.

**Bypass:** `--bypass` adds `--dangerously-bypass-approvals-and-sandbox`.

Codex works with any configured provider through Hydra's gateway, including
OpenAI-only servers such as Ollama and Anthropic-only endpoints.

## Agy CLI — `hydra agy`

**Protocol:** Gemini API through the gateway. Hydra serves
`POST /v1beta/models/<id>:generateContent`,
`POST /v1beta/models/<id>:streamGenerateContent?alt=sse`, and
`POST /v1beta/models/<id>:countTokens`, translating to OpenAI Chat or Anthropic
Messages as needed. Agy (Google Antigravity CLI) uses these routes directly.

**Config file:** `~/.gemini/antigravity-cli/settings.json`. Hydra merges its
models and preserves unrelated keys and user custom models:

- `modelProvider: "gemini"` and `model: <selected model>`.
- `customModelsConfig.customModels["hydra:<id>"]` for every live model, with
  `maxTokens` (context) and `maxOutputTokens` from Hydra's live catalog.
- `hydra:`-managed entries are refreshed on each launch; your own entries stay.
- A one-time backup is saved as `settings.json.hydra-bak`.

**Environment Hydra sets:**

| Variable | Value |
|---|---|
| `GEMINI_API_KEY` | Provider key, or `local` for keyless providers |
| `GOOGLE_GEMINI_BASE_URL` | Hydra gateway root |
| `GEMINI_MODEL` | Selected model |

**Launch:** `agy --model <model>` plus arguments. Agy's `/model` picker lists
all of Hydra's live models.
**Bypass:** `--bypass` adds `--dangerously-skip-permissions`.

## Pi — `hydra pi`

**Config file:** `~/.pi/agent/models.json` (mode `600`). Hydra creates the
directory if needed and merges a provider named `hydra-<provider-id>`, leaving
other providers untouched.

```json
{
  "providers": {
    "hydra-ollama": {
      "baseUrl": "http://127.0.0.1:8787/v1",
      "api": "openai-completions",
      "apiKey": "none",
      "models": [
        { "id": "qwen3-coder:30b", "contextWindow": 32768, "maxTokens": 8192 },
        { "id": "other-model", "contextWindow": 131072, "maxTokens": 4096 }
      ]
    }
  }
}
```

- `baseUrl` is the Hydra gateway URL. The gateway handles the upstream protocol.
- Every live catalog model is registered with its own `contextWindow` and
  `maxTokens`, so Pi's `/model` picker and `/compact` use the selected model's
  limits.
- `~/.pi/agent/settings.json` gets `subagents.defaultModel = "hydra-<id>/<model>"`
  so subagents start on the same model.

Hydra backs up each existing file once to `<name>.hydra-bak` before the first
modification. A models file that is not valid JSON is left alone and Hydra
stops with an error.

**Launch:** `pi --provider hydra-<id> --model <model>`.
**Bypass:** `--approve`.

## Oh My Pi — `hydra omp`

**Config file:** `~/.omp/agent/models.yml`. The same provider shape and gateway
URL as Pi, with every live model registered. Hydra writes JSON (a valid YAML
subset) after reading the existing file. It accepts existing JSON, or YAML if
PyYAML is installed. If the file has content Hydra cannot parse, it refuses to
modify it.

**Launch:** `omp --model hydra-<id>/<model>`.
**Env:** `PI_SMOL_MODEL` and `PI_PLAN_MODEL` are set to `hydra-<id>/<model>` so
subagent roles stay on the selected model.
**Bypass:** `--approval-mode yolo`.
**Backup:** one-time `models.yml.hydra-bak`.

## OpenCode — `hydra opencode`

**Config file:** `opencode.json` in the current directory, or in `--project DIR`.
Hydra merges a provider block named `hydra-<provider-id>` into the existing
file, with every live model and its limits. It preserves unrelated top-level
keys and other providers. It refuses to edit invalid JSON. A one-time backup
is saved as `opencode.json.hydra-bak`. Hydra launches OpenCode in the project
directory so the project config is always loaded.

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "hydra-ollama": {
      "name": "Ollama",
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://127.0.0.1:8787/v1",
        "apiKey": "local"
      },
      "models": {
        "qwen3-coder:30b": {
          "name": "qwen3-coder:30b",
          "limit": { "context": 32768, "output": 8192 }
        },
        "other-model": {
          "name": "other-model",
          "limit": { "context": 131072, "output": 4096 }
        }
      }
    }
  }
}
```

- The base URL is always the Hydra gateway. OpenAI-capable upstreams use
  `@ai-sdk/openai-compatible`; Anthropic-only upstreams use
  `@ai-sdk/anthropic`.
- `limit` comes from each model in the live catalog, so OpenCode's model picker
  and UI show real context and output limits.
- Large tool lists are trimmed safely by the gateway when an upstream server
  has a tool-count cap.

**Launch:** `opencode --model hydra-<id>/<model>` plus your arguments, from the
project directory.
**Env:** `PARITY_PROVIDER_ID`, `PARITY_MODEL`.
**Bypass:** sets `permission` entries `edit`, `bash`, and `webfetch` to `allow`.
**Note:** the config file is project-local. Commit it only if you intend to
share the endpoint and model choice with the repository. The API key in it is
for keyed providers; the file is written mode `600`.

## Aider — `hydra aider`

No config file. Hydra uses LiteLLM environment variables pointed at the gateway:

- Anthropic route: `ANTHROPIC_API_BASE`, `ANTHROPIC_API_KEY`, model reference
  `anthropic/<model>`.
- OpenAI route: `OPENAI_API_BASE`, `OPENAI_API_KEY`, model reference
  `openai/<model>`.

Both routes work with any provider through the gateway. Keys default to `local`
for keyless servers.

**Launch:** `aider --model <ref> --no-gitignore --no-show-model-warnings`
`--no-check-update` plus arguments.
**Bypass:** `--yes-always`.

## Goose — `hydra goose`

No config file. Hydra sets:

- Anthropic route: `GOOSE_PROVIDER=anthropic`, gateway `ANTHROPIC_HOST`,
  `ANTHROPIC_API_KEY`.
- OpenAI route: `GOOSE_PROVIDER=openai`, gateway `OPENAI_HOST`,
  `OPENAI_BASE_PATH`, `OPENAI_API_KEY`.
- Always: `GOOSE_MODEL`.

Both routes work with any provider through the gateway.

**Launch:** `goose session` by default, or your arguments after `--`
(for example `hydra goose -- run --text "hello"`).
**Bypass:** `GOOSE_MODE=auto`.

## Qwen Code — `hydra qwen`

**Protocol:** OpenAI Chat through the gateway. Hydra sets `OPENAI_BASE_URL`,
`OPENAI_API_KEY`, and `OPENAI_MODEL`; Anthropic-only upstreams are translated
by the gateway.

**Launch:** `qwen` plus arguments.
**Bypass:** `--yolo` (also sets `QWEN_CODE_SUPPRESS_YOLO_WARNING=1`).

## Any command — `hydra run` and `hydra shell`

```bash
hydra run --provider ollama -- my-agent --flag value
hydra shell --provider vllm
```

These adapters export a consistent environment:

| Variable | Meaning |
|---|---|
| `HYDRA_PROVIDER` / `HYDRA_MODEL` / `HYDRA_SMALL_MODEL` | Selected provider and models |
| `HYDRA_CONTEXT_WINDOW` / `HYDRA_MAX_OUTPUT` | Detected limits, when known |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | OpenAI-compatible connection |
| `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY` / `ANTHROPIC_MODEL` | Anthropic connection |
| `ANTHROPIC_SMALL_FAST_MODEL`, HAIKU/SONNET/OPUS defaults, `CLAUDE_CODE_SUBAGENT_MODEL` | Claude-style model tier variables |

For `run` and `shell`, both `OPENAI_BASE_URL` and `ANTHROPIC_BASE_URL` point at
the Hydra gateway for the duration of the command or shell. Either API works
with any provider. `hydra env` prints the native provider environment only (it
cannot keep a gateway alive); use `hydra claude`, `hydra shell`, `hydra run`, or
a persistent `hydra gateway` when you need the gateway.

## Table of files and side effects

| Client | Writes at launch | Backup |
|---|---|---|
| Claude Code | `~/.config/hydra/claude/` (isolated settings + symlinks) | n/a |
| Codex CLI | `~/.config/hydra/codex/<provider>-models.json` | overwritten each launch |
| Agy CLI | `~/.gemini/antigravity-cli/settings.json` | `.hydra-bak` once |
| Pi | `~/.pi/agent/models.json`, `~/.pi/agent/settings.json` | `.hydra-bak` once each |
| OMP | `~/.omp/agent/models.yml` | `.hydra-bak` once |
| OpenCode | `<project>/opencode.json` | `.hydra-bak` once |
| Aider, Goose, Qwen Code | nothing | n/a |
| `run`, `shell` | nothing | n/a |
| `gateway` | nothing | n/a |

`--dry-run` writes nothing.
