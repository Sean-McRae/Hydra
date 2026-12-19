# Architecture

Hydra is a single Python package with no runtime dependencies. It has six core
parts: configuration and provider helpers, discovery, a live model catalog,
client adapters, a unified local gateway with protocol translation, and health
checks. The CLI composes them.

<p align="center">
  <img src="../assets/brand/hydra-architecture.svg" alt="Hydra architecture diagram" width="100%">
</p>

## Request flow

### Setup flow

```text
hydra init / discover
        |
        v
probe standard ports in parallel (GET /v1/models, Ollama /api/tags fallback)
        |
        v
parse model ids + context/output limits into the live catalog
        |
        v
write provider entries to ~/.config/hydra/config.json (mode 600)
```

Discovery runs one short request per candidate port in a thread pool. A server
is listed only when the response parses as a model list. An auth-required
response (401/403) is reported but not added automatically.

### Launch flow

```text
hydra claude / codex / pi / ... [options]
        |
        v
load config -> resolve provider -> read live catalog -> resolve model + limits
        |
        v
start the Hydra gateway on 127.0.0.1 (ephemeral port)
        |
        v
point the client (and any config file it uses) at the gateway
        |
        v
dry-run? print and exit; otherwise run the client subprocess
        |
        v
requests resolve the active model, adapt limits, compact, and count usage
        |
        v
when the client exits, stop the gateway
```

The CLI uses `subprocess.run` for agents rather than `exec`, so the in-process
gateway can be stopped deterministically when the session ends. Ctrl+C reaches
both processes because they share the terminal process group.

Every launch uses the gateway, not just mismatched protocols. That gives every
client the same model switching, per-model limits, compaction, tool-list
adaptation, and utilization counters.

### Gateway flow

```text
Client (Anthropic / OpenAI Chat / OpenAI Responses / Gemini)
        |  POST /v1/messages | /v1/chat/completions | /v1/responses
        |  POST /v1beta/models/{id}:generateContent | :streamGenerateContent | :countTokens
        v
Hydra gateway (127.0.0.1, ephemeral or --port)
        |  resolve requested model -> live catalog -> limits
        |  compact history if needed -> fit output tokens
        |  trim tool list if the upstream rejects it, then retry once
        |  emulate built-in web_search tools when present
        v
upstream provider
        |  native passthrough when the protocol is available
        |  or translated request when the protocol is missing
        v
response / SSE stream translated back to the client's protocol
        |
        v
usage counters updated in ~/.config/hydra/usage.json
```

## Components

### `hydra_cli/config.py`

- Config paths and load/save with atomic replace and mode `600`.
- URL normalization: `openai_base`, `anthropic_base`.
- Provider resolution, secret lookup, auth header construction.
- HTTP JSON helper using `urllib.request`.
- Model list parsing for OpenAI, Anthropic, Ollama, and generic payloads.
- Limit extraction from model metadata.

### `hydra_cli/discovery.py`

- `CATALOG`: ports, labels, protocol hints, and priority.
- `PRESETS`: named defaults for `hydra add <name>`.
- Parallel probe with short timeouts.
- `add_discovered`: adds new reachable servers and chooses the first active
  provider when none is set. Never overwrites an existing provider id.

### `hydra_cli/catalog.py`

- Fetches every model from `/v1/models`; falls back to a saved snapshot under
  `~/.config/hydra/catalogs/` when the endpoint is offline.
- Applies per-model config overrides and provider defaults only where needed.
- Resolves client model names: full ids, provider-prefixed ids, short names,
  `:thinking` suffixes, and common aliases.
- Exposes `limits_for` and `model_entry` so request handling always reads the
  selected model's context and output limits.
- Models without limit metadata use configurable defaults or safe fallbacks;
  no model list or context size is compiled into request logic.

### `hydra_cli/translate.py` and `hydra_cli/gemini.py`

Bidirectional translation used when the provider lacks a protocol:

- Anthropic `/v1/messages` <-> OpenAI Chat Completions.
- OpenAI Responses <-> OpenAI Chat / Anthropic `/v1/messages` for Codex,
  including freeform/custom tools such as `apply_patch` and tool history.
- Gemini `generateContent` / `streamGenerateContent` / `countTokens` <->
  OpenAI Chat / Anthropic, including tool calls and tool results.
- Streaming SSE translation in both directions.
- Tool calls, tool results, images, thinking, usage, and stop reasons.

### `hydra_cli/web_search.py`

Keyless DuckDuckGo Lite/HTML search used by the gateway. Claude Code's
Anthropic server tool `web_search_20250305` and Codex's Responses `web_search`
tool are emulated server-side with standard result blocks and `web_search_call`
items, so search works on every provider without extra keys.

### `hydra_cli/usage.py`

- Thread- and process-safe counters with file locking.
- Totals: requests, errors, input/output/cached tokens, compactions.
- Per-model breakdown and last-request context utilization.
- Used by `/stats`, `/usage`, `hydra usage`, and `hydra status`.

### `hydra_cli/clients.py`

One `plan_<client>` function per client. A plan is a command, environment,
notes, working directory, and metadata. Plans are pure when `write=False`
(used by `--dry-run`). When `write=True`, Pi, OMP, OpenCode, and Agy plans merge
config files safely and register every live model with its own limits. Codex
receives a generated catalog (`~/.config/hydra/codex/<provider>-models.json`)
built from the installed Codex's own bundled metadata plus Hydra's live model
context windows.

`launch_client` resolves the target, starts the gateway, calls the right plan
function, runs the subprocess, and stops the gateway. Normal launches print one
clean summary line. Set `HYDRA_VERBOSE=1` to see every note, or use
`--dry-run` to inspect the full command and redacted environment.

### `hydra_cli/bridge.py`

A `ThreadingHTTPServer` bound to `127.0.0.1` by default. It exposes:

- `GET /health`
- `GET /stats` and `GET /usage`
- `GET /v1/models` and `GET /v1/models/{id}` with per-model limits
- `GET /v1beta/models` and `GET /v1beta/models/{id}`
- `POST /v1/messages` and `POST /v1/messages/count_tokens`
- `POST /v1/chat/completions`
- `POST /v1/responses`
- `POST /v1beta/models/{id}:generateContent`, `:streamGenerateContent`, `:countTokens`

Request handling resolves the model, checks the live catalog, clamps output
tokens, compacts oversized histories, trims tool lists when the provider returns
a tool-count limit, and records counters. Native protocol passthrough is used
when the provider supports it; otherwise translation runs in the needed
direction.

### `hydra_cli/health.py`

- `fetch_models` wrapper with clear reachability results.
- `chat_probe`: one tiny completion against the native protocol.
- `tool_probe`: one trivial tool call against the native protocol.
- `run_test` and `run_doctor` presentation and exit codes.

### `hydra_cli/cli.py` and `ui.py`

Manual command dispatch (no argparse subparser quirks with pass-through client
arguments), output helpers, banner, tables, and the interactive home menu.

## Gateway behavior

### Limits and compaction

- Every request resolves its requested model against the live catalog.
- Output tokens are clamped to the model's `max_output` and available context.
- If a prompt leaves no room for a useful answer (after compaction when needed),
  Hydra returns a clear 400 error instead of forwarding a 1-token stub.
- Oversized histories are summarized by the same provider/model in chunks.
  Tool-call and tool-result pairs are preserved. Compaction uses the model's
  own context window rather than a fixed budget.
- Provider tool caps (for example "at most 128 functions") are detected from
  the upstream error. Hydra keeps core coding tools first, fills the remainder
  in original order, and retries transparently.

### Protocol translation

| Capability | Anthropic -> OpenAI | OpenAI Chat/Responses -> Anthropic |
|---|---|---|
| System / instructions | leading system message | `system` string |
| User text and images | content string or `image_url` parts | text and `image` blocks |
| Assistant text and tools | `content` + `tool_calls` | text and `tool_use` blocks |
| Tool results | `role: "tool"` messages | `tool_result` blocks |
| Thinking | `thinking` block / reasoning delta | reasoning content / delta |
| Tools and choice | `tools[].function` | `tools[].input_schema` |
| Custom/freeform tools | function with `input` string | `custom_tool_call` / `tool_use` round-trip |
| Built-in web search | emulated with DuckDuckGo results | emulated with DuckDuckGo results |
| Usage and stop reason | mapped fields | mapped fields |
| Streaming | Anthropic SSE -> OpenAI chunks | OpenAI chunks / Responses / Gemini events -> Anthropic SSE |

If an upstream claims streaming but returns plain JSON, the gateway converts the
complete response into a terminated SSE stream.

### Error handling

- Upstream HTTP errors are returned in the client's native error envelope with
  the upstream status where available.
- Unreachable upstreams return HTTP 502.
- Streaming errors after headers are sent produce an error event in the active
  protocol.
- Unknown models return HTTP 400 with the available model list.
- Context overflow that cannot fit a useful answer returns a clear 400 with
  next steps instead of a truncated reply.

### Token count estimation

`/v1/messages/count_tokens` serializes `system`, `messages`, and `tools`, then
estimates tokens as `(characters + 3) // 4`. This is local and fast; it is an
estimate, not a tokenizer-exact count. It gives clients a stable number for
compaction decisions without another model call.

### Images

Anthropic base64 images become OpenAI `image_url` data URLs and vice versa;
URL images pass through. Tool result content that mixes text and images stays
as content blocks in the client's protocol. Client-specific image limits still
apply at the provider.

## Safety model

- **Bind address:** the gateway defaults to `127.0.0.1`. `--host` can change
  this, but the gateway has no authentication; put your own access control in
  front of any non-loopback bind.
- **Secrets:** config is mode `600`. Secret headers are never printed in
  `--dry-run`; `hydra env --redact` hides them. `hydra env` without redaction
  prints real values for `eval`.
- **Existing config files:** Pi, OMP, OpenCode, and Agy edits merge into the
  parsed document, preserve unrelated keys, make a one-time `.hydra-bak`
  backup, and abort if the file cannot be parsed.
- **Claude Code:** an isolated config directory prevents a local model pin from
  changing the user's global `claude` settings.
- **Bypass:** never enabled implicitly. `--bypass` is the user's explicit choice.
- **No telemetry:** Hydra sends data only to configured providers and local
  discovery probes.
- **Atomic config writes:** config is written to a temporary file, permissions
  set, then replaced.

## Failure modes and limits

- **Request bodies** must include `Content-Length` (normal for the supported
  clients and `urllib`). Chunked uploads are not specially handled by the
  gateway.
- **Windows** has not been tested. The installer is bash-based.
- **Unparseable Pi/OMP/OpenCode configs** cause Hydra to stop rather than
  overwrite them.
- **Counting** is local and approximate; provider-reported usage is used when
  it arrives.

## Testing strategy

- `tests/test_config.py`: config persistence, permissions, URL normalization,
  model parsing, keys and headers, discovery add logic.
- `tests/test_bridge.py`: request/response conversion plus a live gateway
  against a mock server: non-stream text, tools, streaming text/tools/thinking,
  token count, tool-result history, and upstream errors.
- `tests/test_gateway.py`: live catalog discovery, model resolution, per-model
  limits, output clamping, OpenAI/Anthropic/Responses routing in both
  directions, streaming, compaction, tool-list adaptation, context-full errors,
  persistent counters, and CLI `model`/`usage` commands.
- `tests/test_features.py`: Gemini routes and conversion, Anthropic/Codex
  server-side web-search emulation, and custom/freeform tool translation.
- `tests/test_clients.py`: every adapter plan including Agy, Codex catalog
  generation, all-model registration, config merging, backup files, Claude
  config isolation, auth styles, bypass flags.
- `tests/test_cli.py`: subprocess tests through the real `hydra` executable:
  add, models, providers, test with tools, use/remove, dry runs, `run` with a
  working gateway, env exports, doctor, completion, install.

Run all tests with:

```bash
python3 -m unittest discover -s tests -v
```
