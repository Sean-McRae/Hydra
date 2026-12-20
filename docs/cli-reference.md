# CLI reference

Run `hydra --help` for the built-in summary. This page lists every command,
option, environment variable, and config field.

## Global behavior

- Exit code `0` on success, `1` on a user-facing error, `130` on Ctrl+C.
- Color is enabled only on a terminal and is disabled by `NO_COLOR=1`.
- No command contacts a network service except the provider endpoints you
  configured (or local discovery probes).
- `--help` works at the top level, on every command (`hydra init --help`),
  and on each client (`hydra claude --help`). `hydra help <command>` works too.

## Environment variables

| Variable | Effect |
|---|---|
| `HYDRA_HOME` | Config directory. Default: `$XDG_CONFIG_HOME/hydra` or `~/.config/hydra` |
| `HYDRA_CONFIG` | Exact config file path. Overrides `HYDRA_HOME` |
| `XDG_CONFIG_HOME` | Used to compute the default config directory |
| `NO_COLOR` | Disable ANSI color when set |
| `HYDRA_VERBOSE` | Print detailed launch notes (normal launches print one summary line) |
| `HYDRA_NO_AUTO_INSTALL` | Disable automatic per-user install of missing agent CLIs |
| `HYDRA_INSTALL_TIMEOUT` | Seconds before one CLI installer attempt times out (default 300) |
| `HYDRA_NO_RESUME_HINT` | Hide the post-exit resume command |
| `HYDRA_DEBUG_DIR` | Dump incoming gateway request bodies as JSON in this folder |
| `SHELL` | Shell used by `hydra shell` (default `/bin/bash`) |
| `<api_key_env>` | Any provider's referenced API key variable |
| `CLAUDE_CONFIG_DIR` | Existing Claude config directory; disables Claude isolation when set |
| `GEMINI_API_KEY`, `GOOGLE_GEMINI_BASE_URL`, `GEMINI_MODEL` | Set by `hydra agy` for the Gemini-compatible gateway |

Client launchers also honor the usual variables for their tool if you set them
before launch: `CLAUDE_CODE_MAX_OUTPUT_TOKENS`, `ANTHROPIC_BASE_URL`,
`OPENAI_BASE_URL`, and so on. Hydra's provider routing takes precedence for the
variables it sets.

## Commands

### `hydra` / `hydra status [--offline]`

With no arguments, prints the banner and a status summary. On an interactive
terminal with a configured provider, offers a short menu: launch an agent,
switch provider, test, discover, or doctor.

`hydra status` prints the active provider, protocol, endpoints, model, small
model, context window, max output, API key state, reachability (unless
`--offline`), usage totals, and which supported CLIs are installed.

### `hydra init [--yes] [--host HOST] [--provider ID]`

1. Scans local ports on `127.0.0.1` (or `--host`).
2. Adds every reachable keyless server that is not already configured.
3. Selects the highest-priority provider if none is active. If several servers
   are found and you are at a terminal (and did not pass `--yes`), asks which
   one should be active.
4. `--provider ID` forces the active provider.
5. Prints installed agent CLIs and next steps.

No config is created if no provider is found and no config exists yet.

### `hydra discover [options]`

| Option | Meaning |
|---|---|
| `--host HOST` | Host to probe (default `127.0.0.1`) |
| `--add` | Add every reachable server not already configured |
| `--json` | Print JSON. With `--add`, prints `{ "results": [...], "added": [...] }` |
| `--all` | Include ports where no service answered |
| `--url URL` | Probe an extra base URL (repeatable) |
| `--timeout SECONDS` | Per-probe timeout (default `1.5`) |

### `hydra add <name> [options]`

Adds or replaces a provider named `<name>`. Names may contain letters, numbers,
`-`, and `_`. The first argument may match a preset (`crucible`, `ollama`,
`llamacpp`, `lmstudio`, `vllm`, `litellm`, `openrouter`, `openai`, `anthropic`);
preset values are used as defaults and explicit options override them.

| Option | Meaning |
|---|---|
| `--url URL` | Endpoint root |
| `--protocol PROTOCOL` | `openai` (default), `anthropic`, or `both` |
| `--model ID` | Model id. If omitted, Hydra queries `/v1/models` and uses the first |
| `--small-model ID` | Small/fast model id |
| `--api-key KEY` | Literal key. Stored in the mode-600 config; prefer the next option |
| `--api-key-env VAR` | Environment variable holding the key |
| `--auth STYLE` | `none`, `bearer`, or `x-api-key` |
| `--context N` | Context window in tokens |
| `--max-output N` | Maximum output tokens |
| `--anthropic-url URL` | Explicit Anthropic base URL |
| `--openai-url URL` | Explicit OpenAI base URL (may end in `/v1`) |
| `--header 'Name: Value'` | Extra HTTP header (repeatable) |
| `--no-activate` | Do not make this provider active |
| `--no-probe` | Do not query `/v1/models` while adding |
| `--label TEXT` | Human-readable label |

If the endpoint is unreachable, `hydra add` still saves the provider and warns
you, so you can add configs before starting a server. Without `--model`, a
provider with no model cannot launch until you set one.

### `hydra providers` (aliases: `list`, `ls`)

Lists providers with the active marker, id, label, protocol, endpoint, model,
and auth state.

### `hydra use <provider>`

Sets the active provider. Hydra probes the endpoint and saves the first live
model when none is set, and warns if the saved model is not listed. Use
`hydra add ...` again to edit a provider's model or endpoint.

### `hydra remove <provider>` (alias: `rm`)

Removes a provider. If it was active, the first remaining provider becomes
active, or the active value is cleared.

### `hydra models [provider] [--provider ID] [--json] [--timeout SECONDS]`

Lists every model from the endpoint with its context and output limits. Marks
the current model with `*`. If the provider has no model selected, selects the
first and saves it. Also saves detected limits when missing.

### `hydra model [ID] [--provider ID] [--json]`

With no ID, shows the active model and the live catalog with each model's
limits. With an ID, resolves it against the live catalog and saves it as the
provider's default model together with that model's context window and max
output. Inside a launched CLI, `/model` switches models without changing the
saved default.

### `hydra update [--check]`

Updates Hydra from the `main` branch on GitHub. For the standalone install
(`~/.local/share/hydra`), it downloads the latest files, checks whether they
differ, and replaces them in place. Your config and sessions are untouched.
For a git checkout, it runs `git pull --ff-only`. `--check` reports whether an
update is available without changing files.

If Hydra was installed with pip or pipx, update it with that tool instead.
Hydra prints an error and does not overwrite package-managed files.

### `hydra remote [session-id] [--list] [--off] [options]`

Shares a live Hydra-launched session with Hydra Android on the local network.
Interactive `hydra <agent>` launches run the agent under a local PTY and register
a session host. `hydra remote` selects a live session, starts the remote
HTTP/WebSocket server, and prints the address and a 6-digit pairing code.

| Option | Meaning |
|---|---|
| `session-id` | Session to enable; omit to pick from a menu |
| `--list` | List active sessions and their remote state |
| `--off` | Disable remote access |
| `--port PORT` | HTTP/WebSocket port (default `8765`) |
| `--discovery-port PORT` | UDP discovery port (default `8766`) |
| `--bind ADDR` | Bind address (default `0.0.0.0`) |
| `--no-pairing` | Skip the pairing code |
| `--wsl-mirrored` | Inside WSL: enable mirrored networking in the Windows `.wslconfig` for LAN access, then restart WSL |

One session per computer can be remote at a time. Remote access stops when
that session exits. On WSL2, default NAT hides the session from the phone;
see [WSL networking](remote.md#wsl-windows-subsystem-for-linux). See
[Hydra Remote](remote.md) for the Android app and troubleshooting.

### `hydra usage [--json] [--reset]`

Shows local utilization counters from `~/.config/hydra/usage.json`: requests,
errors, input/output/cached tokens, compactions, per-model totals, and the last
request's context utilization. Counters are updated by the gateway on every
launch, including model switches. `--reset` clears them.

### `hydra test [provider] [--provider ID] [--tools]`

Runs three stages:

1. `GET` the model list and check that the selected model appears.
2. Send a tiny chat completion (`max_tokens: 64`, "Reply with exactly: HYDRA_OK").
3. With `--tools`, ask the model to call a trivial `echo` tool and check for a
   tool call.

Uses native Anthropic Messages if the provider supports it, otherwise OpenAI
Chat Completions. Each check prints pass/fail; exit code is non-zero if any fail.

### `hydra doctor [provider] [--provider ID] [--full]`

Checks:

- Python 3.9+.
- Config file existence and active provider.
- Which supported CLIs are installed.
- Provider endpoint reachability and model-list membership.

With `--full`, also runs the chat and tool probes for the selected provider.

### `hydra env [--provider ID] [--redact]`

Prints `export KEY="value"` lines for the active provider's native environment.
Use `eval "$(hydra env)"` or `hydra shell`. `--redact` replaces secret-looking
values with `***` for safe sharing.

`hydra env` prints static native exports only; it cannot keep a gateway alive.
Use `hydra claude`, `hydra codex`, `hydra shell`, `hydra run`, or
`hydra gateway` when you need the adaptive gateway and both API families.

### `hydra gateway [options]` (alias: `serve`)

Runs Hydra's persistent local gateway for one provider. The gateway exposes
Anthropic Messages, OpenAI Chat Completions, OpenAI Responses, and Gemini API at
one stable URL. It uses native passthrough when supported and translates the
missing direction otherwise, including streaming, tools, custom/freeform tools,
images, built-in web search, and usage.

| Option | Meaning |
|---|---|
| `--provider ID` | Provider to route to |
| `--model ID` | Override the default model for the gateway |
| `--host HOST` | Bind address (default `127.0.0.1`; no authentication) |
| `--port PORT` | Port (default `8787`; `0` picks a free port) |
| `--timeout SECONDS` | Upstream request timeout (default: 30 x `request_timeout_s`) |

Endpoints:

- `GET /health` — status, provider, model, limits, and counters.
- `GET /stats`, `GET /usage` — session and persistent utilization counters.
- `GET /v1/models`, `GET /v1/models/{id}` — every live model with its limits.
- `GET /v1beta/models`, `GET /v1beta/models/{id}` — Gemini model list.
- `POST /v1/messages` — Anthropic Messages, streaming or non-streaming.
- `POST /v1/messages/count_tokens` — local token estimate.
- `POST /v1/chat/completions` — OpenAI Chat, streaming or non-streaming.
- `POST /v1/responses` — OpenAI Responses, streaming or non-streaming.
- `POST /v1beta/models/{id}:generateContent` — Gemini generate.
- `POST /v1beta/models/{id}:streamGenerateContent` — Gemini SSE streaming.
- `POST /v1beta/models/{id}:countTokens` — Gemini token estimate.

Every request resolves its model against the live catalog. `/model` switching,
per-model limits, output clamping, automatic compaction, tool-list adaptation,
built-in web-search emulation, and utilization counters apply on every route.

### `hydra install [--bin-dir DIR]`

Links the current Hydra checkout/installation into `~/.local/bin` (or `DIR`).
If a non-symlink `hydra` already exists there, it is renamed to
`hydra.bak-YYYYMMDD-HHMMSS` first. Existing symlinks are replaced.

### `hydra completion bash|zsh|fish`

Prints a completion script for the top-level commands.

### `hydra version`

Prints `hydra <version>`.

## Agent launchers

`hydra claude`, `codex`, `agy`, `pi`, `omp`, `opencode`, `aider`, `goose`,
`qwen`, `run`, and `shell` share the launch parser:

```text
--provider ID   use this provider for the launch
--model ID      override the model
--small ID      override the small/fast model
--bypass        skip approval prompts (mapped per client)
--project DIR   OpenCode project directory (default: current directory)
--no-isolate    do not isolate Claude Code config
--dry-run       print command and redacted environment, then exit
--              everything after this goes to the client
```

The first argument that is not one of these Hydra options starts the client's
own arguments and ends Hydra option parsing. Put agent flags after Hydra flags,
or separate them with `--`.

`hydra launch <agent>` is equivalent to `hydra <agent>`. Every launch starts a
temporary gateway on `127.0.0.1`. Normal launches print one summary line; set
`HYDRA_VERBOSE=1` to print all setup notes, or use `--dry-run` to see the full
command and redacted environment.

## Config file

Default path: `~/.config/hydra/config.json`, mode `600`.

```json
{
  "version": 1,
  "active": "provider-id",
  "providers": {
    "provider-id": {
      "label": "Display Name",
      "url": "http://127.0.0.1:PORT",
      "openai_url": "optional explicit OpenAI base",
      "anthropic_url": "optional explicit Anthropic base",
      "protocol": "openai",
      "model": "model-id",
      "small_model": "optional-fast-model",
      "context_window": 32768,
      "max_output": 8192,
      "api_key": "optional literal or ${ENV_VAR} or env:ENV_VAR",
      "api_key_env": "OPTIONAL_ENV_VAR_NAME",
      "auth": "bearer",
      "headers": { "X-Custom": "value" },
      "codex_wire_api": "responses",
      "models": {
        "model-id": { "context": 32768, "max_output": 8192 }
      }
    }
  },
  "settings": {
    "request_timeout_s": 30,
    "isolate_claude": true
  }
}
```

### Settings

| Field | Default | Effect |
|---|---|---|
| `request_timeout_s` | `30` | Base timeout for probes and gateway calculations (gateway default timeout is 30x this value) |
| `isolate_claude` | `true` | Isolate Claude Code config when launching |

### Provider fields

| Field | Required | Meaning |
|---|---|---|
| `url` | yes (unless explicit URLs are set) | Endpoint root |
| `protocol` | no (`openai`) | `openai`, `anthropic`, or `both` |
| `model` | for launching | Model id sent to the provider |
| `small_model` | no | Small/fast model; defaults to `model` |
| `context_window` | no | Context size; auto-detected when missing |
| `max_output` | no | Output limit; auto-detected when missing |
| `auth` | no | Defaults to `x-api-key` for `anthropic`, otherwise `bearer` |
| `api_key` / `api_key_env` | no | Key literal or environment reference |
| `headers` | no | Extra headers on provider requests |
| `label` | no | Display name (defaults to provider id) |
| `codex_wire_api` | no | Wire API passed to Codex (default `responses`) |
| `models` | no | Per-model `context` / `max_output` overrides (map or list) |
| `default_context_window` / `default_max_output` | no | Fallback limits for catalog models that report no metadata |
| `allow_any_model` | no | Set `true` to forward unrecognized model ids instead of returning 400 |

## Common errors

| Message | Meaning and next step |
|---|---|
| `No provider selected` | Run `hydra init` or `hydra discover --add`, then `hydra use <id>` |
| `Unknown provider 'x'` | `hydra providers` lists valid ids |
| `No module named hydra_cli` | Run the installed `hydra` wrapper, not `python -m hydra_cli` from elsewhere |
| `Command not found: claude` | Install the agent CLI or use a client that is on `PATH` |
| `... -> HTTP 401` | Add `--api-key-env VAR` and export that variable |
| `... -> HTTP 404` | Check the URL and protocol. OpenAI bases normally end in `/v1`; Anthropic bases do not |
| `model 'x' is not in the endpoint's model list` | Run `hydra models` and set the exact id |
| `Cannot safely edit ...` | A Pi/OMP/OpenCode config file is invalid or unreadable; fix it, then retry |
