# Troubleshooting

Start with these three commands. They answer most questions:

```bash
hydra status
hydra doctor
hydra test <provider> --tools
```

Use `hydra claude --dry-run` (or any client) to see the exact command and
environment without launching anything.

## `hydra: command not found`

The install directory is not on your `PATH`.

```bash
export PATH="$HOME/.local/bin:$PATH"
# persist it:
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
```

If you installed somewhere else, use that directory or run the installed file
directly: `~/.local/share/hydra/hydra --help`.

## `No provider selected` or `No providers configured`

Run setup:

```bash
hydra init
```

If nothing is discovered:

```bash
hydra discover --all
```

Then add the server manually:

```bash
hydra add my-server --url http://127.0.0.1:PORT --model MODEL_ID
```

## `endpoint not reachable` / `HTTP 000`

Causes:

- The model server is not running, or is still loading.
- The port is wrong.
- The server bound only to a different interface (for example `127.0.0.1`
  inside a container that is not sharing the host network).

Check the server directly:

```bash
curl -s http://127.0.0.1:PORT/v1/models
```

If that fails, fix the server first. If it works, run `hydra add` with the
correct URL. Test a URL from another machine with `curl` before pointing Hydra
at it.

## `HTTP 401` or `HTTP 403`

The server requires an API key, or the key is wrong.

```bash
hydra add my-server --url ... --model ... --api-key-env MY_SERVER_KEY --auth bearer
export MY_SERVER_KEY="your-key"
hydra test my-server --tools
```

- Use `--auth x-api-key` for native Anthropic endpoints.
- Use `--auth bearer` for most gateways, vLLM with `--api-key`, and OpenRouter.
- Check that the variable is exported in the same shell that runs Hydra.
- `hydra providers` shows `missing $VAR` when the referenced variable is empty.

If you stored a literal key with `--api-key`, it lives in
`~/.config/hydra/config.json` (mode 600). Prefer `--api-key-env` for shared
machines.

## `HTTP 404` on `/chat/completions` or `/v1/messages`

The URL and protocol do not match.

- OpenAI base normally ends in `/v1` (for example `http://host:8000/v1`). Hydra
  adds `/v1` when you pass the root, but if your server serves `/api/v1`, pass
  the full base with `--url http://host:PORT/api/v1`.
- Anthropic base must NOT end in `/v1`; Hydra appends `/v1/messages`.
- Some servers expose Anthropic at the root and OpenAI at `/v1` (Crucible bridge,
  Ollama, recent llama.cpp). `protocol: both` handles that.

Inspect with:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:PORT/v1/models
```

## Provider is unreachable or the model shows `(not set)`

Hydra detects the model when the provider answers. If you added a provider
while its server was down, start the server and run:

```bash
hydra use <provider>
```

This probes the endpoint, saves the first live model, and activates the
provider. If the endpoint is still unreachable, `hydra <agent>` now stops with
a clear error instead of launching an agent with an empty model.

## Agent CLI auto-install failed

Hydra installs missing agent CLIs in your home directory without `sudo`. If the
install fails (for example, no network or no `curl`), the error prints the
official manual command. Run `hydra <agent> --no-install` to skip automatic
installation, or set `HYDRA_NO_AUTO_INSTALL=1`.

## See what the gateway sent and received

Set `HYDRA_DEBUG_DIR=/tmp/hydra-debug` before a launch or `hydra gateway`. Hydra
writes each incoming client request body as JSON in that folder. Use it to
check tool lists, model names, and conversation history when an agent acts
unexpectedly. No responses or secrets are written by this dump.

To hide the post-exit resume hint, set `HYDRA_NO_RESUME_HINT=1`.

## Hydra Android cannot find or reach a session

Start the agent in an interactive terminal with `hydra <agent>`, keep it open,
and run `hydra remote` in another terminal. Phone and computer must share one
Wi-Fi network. Allow UDP `8766` and TCP `8765` if a firewall is active. Guest
Wi-Fi often blocks device-to-device traffic. If discovery still fails, run
`hydra remote --list`, or use **Connect by address** in the app with the address
printed by `hydra remote`. Full guide: [Hydra Remote](remote.md).

## Claude Code says it is using the wrong model or refuses to start

1. Check the provider and model in `hydra status`.
2. Run `hydra claude --dry-run` and confirm `ANTHROPIC_MODEL`,
   `ANTHROPIC_BASE_URL`, and the auth variable.
3. Claude Code is launched with an isolated config at
   `~/.config/hydra/claude/` by default. Your global `~/.claude/settings.json`
   is not used for the model pin. If you want the global config anyway, pass
   `--no-isolate` or set `CLAUDE_CONFIG_DIR` yourself.
4. If you switched providers in an existing session, exit and relaunch; the
   environment is set at launch time. To switch models inside a running session,
   use `/model` (lists the live catalog) or `/model <id>`.

Every client talks to Hydra's local gateway. Use `hydra claude --dry-run` to
see the gateway route and environment, or set `HYDRA_VERBOSE=1` at launch to
print the gateway notes. If the agent still fails, run
`hydra test <provider> --tools` and `hydra doctor` to check the upstream.

## Agent hangs, stops early, or returns an empty answer

- **Slow first token is normal on large prompts.** Local servers process the
  whole prompt before emitting anything. Hydra sets generous Claude Code idle
  and stall timeouts by default (15 to 30 minutes). A genuinely stuck request
  still needs server-side diagnosis.
- **Check the server's own logs** for context overflow, slot contention, or
  out-of-memory errors. Hydra cannot fix a server that is out of memory.
- **Verify the model can call tools:** `hydra test <provider> --tools`. If the
  tool probe fails, the agent's tool loop will also struggle.
- **Context window mismatch:** if you set `--context` too high, requests
  overflow near the end of a long session. Run `hydra models` and compare with
  the server launch flags. Remove `context_window` from the config to let Hydra
  auto-detect it again.
- **Codex gives a Responses error:** Codex calls Hydra's `/v1/responses`,
  which translates to OpenAI Chat or Anthropic when needed. Check that the
  provider still answers `hydra test <provider> --tools` and that the server
  did not reject a tool schema or context size.
- **Codex shows a model-metadata warning:** Hydra generates a model catalog
  from the installed Codex (`codex debug models --bundled`) and passes it with
  `-c model_catalog_json=...`. If the warning still appears, your Codex version
  may not support `debug models` or the catalog could not be written; update
  Codex or check that `~/.config/hydra/codex/` is writable.
- **Codex `apply_patch` or tool calls fail:** freeform tools are translated by
  the gateway. Confirm Codex is launched with `hydra codex` (which points at
  the gateway) and that the upstream accepts function tools.

## Web search fails or is unavailable in a CLI

Claude Code's built-in `WebSearch` and Codex's `--search` rely on hosted
Anthropic/OpenAI tools that local model servers do not implement. When launched
through Hydra, the gateway emulates both with keyless DuckDuckGo results:

- Launch through `hydra claude` or `hydra codex`; a plain `claude` or `codex`
  pointing directly at a local server bypasses the emulation.
- The gateway host needs outbound HTTPS access to `lite.duckduckgo.com` (or
  `html.duckduckgo.com`). Test from the same machine with
  `curl -sI https://lite.duckduckgo.com/lite/?q=test`.
- If a global Claude Code `PreToolUse` hook or plugin blocks `WebSearch`, that
  policy still applies; remove or adjust the hook if you want the built-in tool.
- `WebFetch` is client-side, so it follows Claude Code's own network and
  sandbox rules.

## Agy does not list Hydra models or exits at startup

`hydra agy` merges Hydra models into `~/.gemini/antigravity-cli/settings.json`.
If that file is not valid JSON, Hydra stops without overwriting it; move or fix
the file, then rerun `hydra agy`. Hydra backs up the original once as
`settings.json.hydra-bak` and preserves unrelated keys and non-`hydra:` custom
models. Verify the file contains `modelProvider: "gemini"` and `hydra:<model>`
entries, then restart Agy.
- **Context full or compaction errors:** Hydra compacts long histories
  automatically and returns a clear 400 when a prompt leaves no room for an
  answer. Check `hydra model` for the real context and output limits, or lower
  the conversation size in the client. Run `hydra usage` to see the last
  request's context utilization and compaction count.
- **A provider rejects too many tools:** some providers cap the tool list
  (for example at 128 functions). Hydra detects that error, trims the list while
  keeping core coding tools first, and retries once automatically.

## `tool call emitted` passes but the agent still cannot use tools

The provider supports a trivial tool call, but the agent may send larger
schemas or parallel tool calls that the server rejects. Check the server log for
a 400 response and inspect the body with `hydra gateway` debug output. For
llama.cpp, `--jinja` is required for reliable tool templates.

## Pi, OMP, or OpenCode config errors

Hydra refuses to overwrite files it cannot parse. Example:

```text
error: Cannot safely edit /home/me/.pi/agent/models.json: Expecting property name...
```

Fix the JSON (or move the file aside), then run the launch again. Hydra keeps
one backup named `<file>.hydra-bak` on the first edit. It always preserves
other providers and unrelated keys.

For OMP, `models.yml` can be real YAML. Hydra reads YAML only if PyYAML is
installed (`pip install pyyaml`), and always writes JSON, which is valid YAML.
If PyYAML is missing and the file is real YAML, Hydra stops rather than risk
clobbering it. Install PyYAML or convert the file to JSON once.

For OpenCode, the config is written in the project directory (or `--project`),
and Hydra runs OpenCode in that directory so the project config is loaded. If
you do not want the file in that repository, add `opencode.json` to
`.gitignore` or use `hydra gateway` with a manual global config.

## `hydra gateway` fails with `Address already in use`

Pick another port:

```bash
hydra gateway --port 8788
```

Or find the process holding the port:

```bash
ss -ltnp | grep 8787
```

A previous gateway may still be running in another terminal.

## `hydra env` does not give Claude Code an Anthropic URL for an OpenAI-only provider

`hydra env` prints static native exports; it cannot keep a gateway alive. Use
one of:

```bash
hydra claude              # starts and stops the gateway automatically
hydra run -- my-tool      # starts the gateway for the command duration
hydra shell               # starts the gateway for the shell session
hydra gateway --port 8787 # persistent gateway; set ANTHROPIC_BASE_URL yourself
```

## Installer fails while downloading

Use a clone or override the source:

```bash
git clone https://github.com/Sean-McRae/Hydra.git
cd Hydra
./install.sh
```

Or set the source explicitly:

```bash
HYDRA_SOURCE_DIR=/path/to/hydra ./install.sh
```

Custom mirrors can set `HYDRA_REPO_URL` and `HYDRA_ARCHIVE_URL`.

## `hydra` stopped working after installing another tool named `hydra`

Another Python package (for example the Hydra configuration framework) also
provides a `hydra` command. Check which one is first:

```bash
type -a hydra
```

Run `~/.local/bin/hydra --version`. Put `~/.local/bin` earlier in `PATH`, or use
`pipx install --suffix=-llm .` and run `hydra-llm` (the console entry point name
depends on the installer suffix).

## Getting more diagnostic detail

```bash
hydra doctor --full
hydra status
hydra providers
hydra models --json
hydra claude --dry-run
```

For bridge issues, run the gateway in a terminal and watch its request logs:

```bash
hydra gateway --provider my-openai --port 8787
```

Then reproduce with a manual request:

```bash
curl -s http://127.0.0.1:8787/v1/messages \
  -H 'content-type: application/json' \
  -d '{"model":"YOUR_MODEL","max_tokens":32,"messages":[{"role":"user","content":"hello"}]}'
```

When filing an issue, include the Hydra version, OS, Python version, provider
type, the exact command, and redacted diagnostics. Never post API keys.
