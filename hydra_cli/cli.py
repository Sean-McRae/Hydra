"""Hydra command-line interface."""
from __future__ import annotations

import json
import os
import stat
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import __version__, ui
from .bridge import BridgeServer
from .catalog import get_catalog, limits_for, resolve_model
from .clients import (
    CLIENTS,
    LaunchOptions,
    _resolve_model,
    format_env,
    launch_client,
    resolve_target,
    shell_env,
)
from .config import (
    HydraError,
    ProviderError,
    anthropic_base,
    config_path,
    fetch_models,
    find_model_info,
    get_provider,
    has_anthropic,
    has_openai,
    load_config,
    mask_key,
    models_url,
    openai_base,
    protocol_of,
    resolve_key,
    save_config,
)
from .discovery import PRESETS, add_discovered, discover, slugify
from .health import run_doctor, run_test
from .remote import (
    DEFAULT_DISCOVERY_PORT,
    DEFAULT_PORT,
    WSL_VMCREATOR_ID,
    configure_wsl_mirrored,
    disable_session_remote,
    enable_session_remote,
    ensure_wsl_firewall,
    format_pairing_code,
    is_wsl,
    list_live_sessions,
    wsl_network_status,
    wsl_remote_guidance,
)
from .update import update_hydra
from .usage import read_usage, reset_usage

COMMAND_ALIASES = {
    "list": "providers",
    "ls": "providers",
    "rm": "remove",
    "serve": "gateway",
}

COMMAND_HELP: Dict[str, Tuple[str, str, List[str]]] = {
    "init": (
        "Usage: hydra init [--yes] [--host HOST] [--provider ID]",
        "Find local model servers and agent CLIs, then save the best provider.",
        ["--yes       accept the detected provider without asking", "--host HOST scan one host instead of 127.0.0.1", "--provider ID make an existing provider active"],
    ),
    "discover": (
        "Usage: hydra discover [--host HOST] [--add] [--json] [--all] [--url URL]",
        "Scan common local LLM ports and show what is reachable.",
        ["--add       add reachable servers as providers", "--json      print machine-readable JSON", "--all       show non-LLM services too", "--url URL   probe an extra endpoint (repeatable)"],
    ),
    "add": (
        "Usage: hydra add <name> [--url URL] [--model ID] [--protocol openai|anthropic|both]",
        "Add or update an OpenAI- or Anthropic-compatible provider.",
        ["--url URL            endpoint root or /v1 URL", "--model ID           model id (auto-detected when omitted)", "--small-model ID     small/fast model id", "--api-key KEY        API key (prefer --api-key-env)", "--api-key-env VAR    environment variable holding the key", "--auth STYLE         none | bearer | x-api-key", "--context N          context window override", "--max-output N       max output override", "--no-probe           skip /v1/models while adding", "--no-activate        keep the current active provider"],
    ),
    "providers": (
        "Usage: hydra providers",
        "List configured providers and show which one is active.",
        [],
    ),
    "use": (
        "Usage: hydra use <provider>",
        "Switch the active provider. Probes the endpoint and detects a missing model.",
        [],
    ),
    "remove": (
        "Usage: hydra remove <provider>",
        "Remove a provider from the config.",
        [],
    ),
    "models": (
        "Usage: hydra models [provider] [--timeout SECONDS] [--json]",
        "List every live model and its context/output limits.",
        ["--provider ID  choose a provider", "--json         print machine-readable JSON"],
    ),
    "model": (
        "Usage: hydra model [ID] [--provider ID] [--json]",
        "Show the active model or save a new default model.",
        ["ID             model id to select", "--provider ID  choose a provider", "--json         print machine-readable JSON"],
    ),
    "usage": (
        "Usage: hydra usage [--json] [--reset]",
        "Show observed request, token, and compaction counters.",
        ["--reset        clear the counters"],
    ),
    "test": (
        "Usage: hydra test [provider] [--tools]",
        "Check endpoint reachability, a chat completion, and optional tool calling.",
        ["--provider ID  choose a provider", "--tools        also send a tool-call probe"],
    ),
    "doctor": (
        "Usage: hydra doctor [provider] [--full]",
        "Check Python, config, provider, model, and installed agent CLIs.",
        ["--provider ID  choose a provider", "--full         also test chat and tool calling"],
    ),
    "status": (
        "Usage: hydra status [--offline]",
        "Show the active provider, usage, and installed agent CLIs.",
        ["--offline      skip live endpoint checks"],
    ),
    "env": (
        "Usage: hydra env [--provider ID] [--redact]",
        "Print static native environment exports for the active provider.",
        ["--provider ID  choose a provider", "--redact       hide key and token values"],
    ),
    "gateway": (
        "Usage: hydra gateway [--provider ID] [--model ID] [--host HOST] [--port PORT]",
        "Run a persistent local gateway for Anthropic, OpenAI, Responses, and Gemini clients.",
        ["--provider ID  choose a provider", "--model ID     override the default model", "--host HOST    bind address (default 127.0.0.1)", "--port PORT    listen port (default 8787)"],
    ),
    "completion": (
        "Usage: hydra completion bash|zsh|fish",
        "Print shell completion for the Hydra command.",
        [],
    ),
    "update": (
        "Usage: hydra update [--check]",
        "Update Hydra to the latest version from GitHub.",
        ["--check       report whether an update is available without installing it"],
    ),
    "remote": (
        "Usage: hydra remote [session-id] [--list] [--off] [--port PORT] [--discovery-port PORT] [--no-pairing] [--wsl-mirrored]",
        "Expose a live Hydra-launched session to Hydra Android on the local network.",
        [
            "session-id         session to enable (pick from a menu when omitted)",
            "--list             list active Hydra sessions",
            "--off              disable remote access for the selected session",
            "--port PORT        HTTP/WebSocket port (default 8765; increments if busy)",
            "--discovery-port N UDP discovery port (default 8766)",
            "--bind ADDR        bind address (default 0.0.0.0)",
            "--no-pairing       do not require a 6-digit pairing code",
            "--wsl-mirrored     configure WSL mirrored networking for LAN access (run inside WSL)",
        ],
    ),
    "install": (
        "Usage: hydra install [--bin-dir DIR]",
        "Link the hydra command into ~/.local/bin (or DIR).",
        ["--bin-dir DIR  folder for the hydra link"],
    ),
    "launch": (
        "Usage: hydra launch <claude|codex|agy|pi|omp|opencode|aider|goose|qwen|run|shell> [options] [-- args]",
        "Launch an agent CLI, or run a command with Hydra's gateway environment.",
        ["--provider ID  override the active provider", "--model ID     override the model", "--bypass       skip tool approval prompts", "--dry-run      show the command and environment only"],
    ),
}

COMMANDS = [
    "init",
    "discover",
    "add",
    "providers",
    "use",
    "remove",
    "models",
    "model",
    "usage",
    "test",
    "doctor",
    "status",
    "claude",
    "codex",
    "agy",
    "pi",
    "omp",
    "opencode",
    "aider",
    "goose",
    "qwen",
    "run",
    "shell",
    "env",
    "gateway",
    "completion",
    "install",
    "update",
    "remote",
    "version",
    "help",
]


def print_command_help(command: str) -> bool:
    name = COMMAND_ALIASES.get(command, command)
    entry = COMMAND_HELP.get(name)
    if not entry:
        return False
    usage, summary, options = entry
    print(ui.cyan(f"hydra {name}") + " — " + summary)
    print()
    print(usage)
    if options:
        print()
        ui.heading("Options")
        for line in options:
            print("  " + line)
    return True


def print_help() -> None:
    ui.banner()
    text = """Usage:
  hydra                              Open the dashboard / quick menu
  hydra init [--yes]                 Detect local models and CLIs, create config
  hydra discover [--add] [--json]    Find local LLM servers on common ports
  hydra add <name> [options]         Add any OpenAI or Anthropic compatible endpoint
  hydra providers                    List configured providers
  hydra use <provider>               Switch the active provider
  hydra remove <provider>            Remove a provider
  hydra models [provider]            List every model and its limits
  hydra model [ID]                   Show or set the active model (adaptive limits)
  hydra usage [--json] [--reset]     Show observed token and compaction counters
  hydra test [provider] [--tools]    Check reachability, chat, and optional tools
  hydra doctor [--full]              Check Python, config, provider, and installed CLIs
  hydra status                       Show the active provider, models, usage, and CLIs
  hydra env [--provider ID]          Print shell exports for the active provider
  hydra gateway [--port 8787]        Run the Hydra gateway (Anthropic + OpenAI + Responses + Gemini)
  hydra install [--bin-dir DIR]      Link the hydra command into ~/.local/bin
  hydra update [--check]             Update Hydra to the latest version
  hydra remote [session-id]          Share a live session with Hydra Android
  hydra version                      Print the version

Agents:
  hydra claude [options] [-- args]   Launch Claude Code
  hydra codex  [options] [-- args]   Launch Codex CLI (OpenAI Responses API)
  hydra agy    [options] [-- args]   Launch Agy CLI (Gemini API)
  hydra pi     [options] [-- args]   Launch Pi
  hydra omp    [options] [-- args]   Launch Oh My Pi
  hydra opencode [options] [-- args] Launch OpenCode
  hydra aider  [options] [-- args]   Launch Aider
  hydra goose  [options] [-- args]   Launch Goose
  hydra qwen   [options] [-- args]   Launch Qwen Code
  hydra run    [options] -- <cmd>    Run any command with provider env vars
  hydra shell  [options]             Start a shell with provider env vars

Agent options:
  --provider ID      Override the active provider
  --model ID         Override the provider's model
  --small ID         Override the small/fast model
  --bypass           Skip tool approval prompts (trusted local models)
  --project DIR      Project directory for OpenCode (default: current directory)
  --no-isolate       Do not isolate Claude Code's settings
  --no-install       Do not auto-install a missing agent CLI
  --dry-run          Show the command and environment without running it

Every agent launch starts the Hydra gateway. Inside the CLI, `/model` lists the
provider's live models with their own context and output limits. Requests adapt
automatically when a model changes, clamp output tokens, compact overflowing
history, keep tools and built-in web search working, and add to the utilization
counters (`hydra usage`).

Add options:
  --url URL              Endpoint root (for example http://127.0.0.1:11434)
  --protocol PROTOCOL    openai | anthropic | both (default: openai, or preset)
  --model ID             Model id (auto-detected from /v1/models when omitted)
  --small-model ID       Small/fast model id
  --api-key KEY          API key (prefer --api-key-env or the environment)
  --api-key-env VAR      Environment variable that holds the API key
  --auth STYLE           none | bearer | x-api-key
  --context N            Context window in tokens (auto-detected when possible)
  --max-output N         Maximum output tokens
  --anthropic-url URL    Explicit Anthropic base URL
  --openai-url URL       Explicit OpenAI base URL (may end in /v1)
  --header 'K: V'        Extra HTTP header (repeatable)
  --no-activate          Do not make the new provider active
  --no-probe             Do not call /v1/models while adding

Presets for `hydra add <name>`: crucible, ollama, llamacpp, lmstudio, vllm,
litellm, openrouter, openai, anthropic.

Examples:
  hydra init
  hydra add crucible --url http://127.0.0.1:8731
  hydra add vllm --url http://127.0.0.1:8000/v1 --model Qwen/Qwen3-Coder-30B --api-key-env VLLM_API_KEY
  hydra test crucible --tools
  hydra claude --bypass
  hydra pi -- --help
  hydra opencode --project ~/src/my-app
  hydra run --provider ollama -- my-agent --flag
  hydra gateway --port 8787

Docs: https://github.com/Sean-McRae/Hydra
"""
    print(text)


def print_client_help(client: str) -> None:
    if client in CLIENTS:
        meta = CLIENTS[client]
        print(f"hydra {client} — launch {meta['label']} ({meta['help']})")
    elif client == "run":
        print("hydra run — run any command with Hydra's provider environment")
    elif client == "shell":
        print("hydra shell — start an interactive shell with Hydra's provider environment")
    else:
        print(f"hydra {client}")
    print()
    print("Usage: hydra " + client + " [--provider ID] [--model ID] [--small ID] [--bypass]")
    print("       [--dry-run] [--project DIR] [--no-isolate] [--no-install] [-- client args...]")
    print()
    print("Hydra starts the local gateway for every launched CLI. Use `/model` inside")
    print("the CLI to switch between the provider's live models. Limits, output tokens,")
    print("compaction, and utilization counters adapt to the selected model.")
    if client in ("run", "shell"):
        print()
        print("Both ANTHROPIC_BASE_URL and OPENAI_BASE_URL point at the gateway, so any")
        print("Anthropic- or OpenAI-compatible command in the session works.")


# ---------------------------------------------------------------------------
# Argument helpers
# ---------------------------------------------------------------------------

def parse_options(
    argv: Sequence[str],
    value: Sequence[str] = (),
    boolean: Sequence[str] = (),
    multi: Sequence[str] = (),
) -> Tuple[Dict[str, Any], List[str]]:
    value_set, bool_set, multi_set = set(value), set(boolean), set(multi)
    opts: Dict[str, Any] = {}
    positional: List[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            positional.extend(argv[i + 1 :])
            break
        name, inline = (arg.split("=", 1) if arg.startswith("--") and "=" in arg else (arg, None))
        if name in bool_set:
            opts[name] = True
            i += 1
        elif name in multi_set or name in value_set:
            if inline is not None:
                val = inline
            else:
                if i + 1 >= len(argv):
                    raise HydraError(f"Option {name} needs a value")
                val = argv[i + 1]
                i += 1
            if name in multi_set:
                opts.setdefault(name, []).append(val)
            else:
                opts[name] = val
            i += 1
        elif arg.startswith("-"):
            raise HydraError(f"Unknown option: {arg}")
        else:
            positional.append(arg)
            i += 1
    return opts, positional


def _has_help(argv: Sequence[str]) -> bool:
    for arg in argv:
        if arg == "--":
            return False
        if arg in ("-h", "--help"):
            return True
    return False


def parse_launch(argv: Sequence[str]) -> LaunchOptions:
    opts = LaunchOptions()
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            opts.passthrough = list(argv[i + 1 :])
            break
        if arg in ("--provider", "--model", "--small", "--project"):
            if i + 1 >= len(argv):
                raise HydraError(f"Option {arg} needs a value")
            setattr(opts, arg[2:].replace("-", "_"), argv[i + 1])
            i += 2
            continue
        if arg.startswith("--provider="):
            opts.provider = arg.split("=", 1)[1]
            i += 1
            continue
        if arg.startswith("--model="):
            opts.model = arg.split("=", 1)[1]
            i += 1
            continue
        if arg.startswith("--small="):
            opts.small = arg.split("=", 1)[1]
            i += 1
            continue
        if arg.startswith("--project="):
            opts.project = arg.split("=", 1)[1]
            i += 1
            continue
        if arg == "--bypass":
            opts.bypass = True
            i += 1
            continue
        if arg == "--dry-run":
            opts.dry_run = True
            i += 1
            continue
        if arg == "--no-isolate":
            opts.isolate = False
            i += 1
            continue
        if arg == "--no-install":
            opts.no_install = True
            i += 1
            continue
        # First unknown argument starts the client's own arguments.
        opts.passthrough = list(argv[i:])
        break
    return opts


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_launch(client: str, args: Sequence[str]) -> int:
    if _has_help(args):
        print_client_help(client)
        return 0
    opts = parse_launch(args)
    cfg = load_config()
    return launch_client(client, cfg, opts)


def _status_block(cfg: Dict[str, Any], offline: bool = False) -> None:
    providers = cfg.get("providers", {})
    if not providers:
        ui.warn("No providers configured yet.")
        print("    Start with:  hydra init")
        print("    Or add one:  hydra add crucible --url http://127.0.0.1:8731")
        return
    pid = cfg.get("active") if cfg.get("active") in providers else next(iter(providers))
    p = providers[pid]
    model = p.get("model") or "(not set)"
    proto = protocol_of(p)
    if has_openai(p) and has_anthropic(p):
        endpoints = f"{openai_base(p)} (OpenAI)  |  {anthropic_base(p)} (Anthropic)"
    elif has_openai(p):
        endpoints = f"{openai_base(p)} (OpenAI; Anthropic via Hydra gateway)"
    else:
        endpoints = f"{anthropic_base(p)} (Anthropic; OpenAI + Responses via Hydra gateway)"
    key = resolve_key(p)
    auth_text = f"{mask_key(key)} ({p.get('api_key_env') or 'stored'})" if key else ("keyless" if (p.get("auth") == "none" or p.get("api_key_env")) else "not set")
    ui.table(
        ["Setting", "Value"],
        [
            ["Active provider", f"{pid} — {p.get('label', pid)}"],
            ["Protocol", proto],
            ["Endpoint", endpoints],
            ["Model", model],
            ["Small model", p.get("small_model") or model],
            ["Context", f"{int(p['context_window']):,} tokens" if str(p.get("context_window", "")).isdigit() else "auto-detect"],
            ["Max output", f"{int(p['max_output']):,} tokens" if str(p.get("max_output", "")).isdigit() else "auto-detect"],
            ["API key", auth_text],
        ],
    )
    print()
    if not offline and models_url(p):
        try:
            models = fetch_models(p, timeout=3)
            ui.ok(f"endpoint reachable — {len(models)} model{'s' if len(models) != 1 else ''} listed")
        except ProviderError as exc:
            ui.warn(f"endpoint not reachable right now — {exc}")
    usage = read_usage()
    if usage.get("requests"):
        last = usage.get("last") or {}
        context_note = ""
        if last.get("context_utilization_pct") is not None:
            context_note = f" · last context {last['context_utilization_pct']}%"
        ui.info(
            f"usage: {int(usage.get('requests') or 0):,} requests · "
            f"{int(usage.get('input_tokens') or 0):,} in / {int(usage.get('output_tokens') or 0):,} out tokens · "
            f"{int(usage.get('compactions') or 0):,} compactions{context_note}"
        )
    installed = [m["label"] for m in CLIENTS.values() if ui.which(m["binary"])]
    if installed:
        ui.info("CLI clients installed: " + ", ".join(installed))
    else:
        ui.info("No agent CLI installed yet — run `hydra claude` (or codex, agy, pi, omp, opencode, aider, goose, qwen) to install one.")


def cmd_status(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, boolean={"--offline"})
    if positional:
        raise HydraError("Usage: hydra status [--offline]")
    cfg = load_config()
    ui.banner()
    ui.heading("Hydra status")
    print()
    _status_block(cfg, offline=bool(opts.get("--offline")))
    return 0


def cmd_providers(args: Sequence[str]) -> int:
    if args:
        raise HydraError("Usage: hydra providers")
    cfg = load_config()
    providers = cfg.get("providers", {})
    if not providers:
        ui.warn("No providers configured. Run `hydra init` or `hydra discover --add`.")
        return 0
    ui.heading("Providers")
    print()
    rows = []
    for pid, p in providers.items():
        active = "*" if cfg.get("active") == pid else " "
        key = resolve_key(p)
        if key:
            auth = f"key {mask_key(key)}"
        elif p.get("api_key_env"):
            auth = f"missing ${p['api_key_env']}"
        else:
            auth = "keyless"
        rows.append([active, pid, p.get("label", pid), protocol_of(p), p.get("url") or p.get("openai_url") or p.get("anthropic_url") or "", p.get("model") or "(auto)", auth])
    ui.table(["", "ID", "Label", "Protocol", "Endpoint", "Model", "Auth"], rows)
    print()
    print(ui.dim("  * = active. Switch with `hydra use <provider>`, test with `hydra test <provider>`."))
    return 0


def cmd_use(args: Sequence[str]) -> int:
    if len(args) != 1:
        raise HydraError("Usage: hydra use <provider>")
    pid = args[0]
    cfg = load_config()
    if pid not in cfg.get("providers", {}):
        names = ", ".join(cfg.get("providers", {})) or "none configured"
        raise HydraError(f"Unknown provider '{pid}'. Available: {names}.")
    cfg["active"] = pid
    p = cfg["providers"][pid]
    endpoint = openai_base(p) if has_openai(p) else anthropic_base(p)
    reachable = True
    try:
        models = fetch_models(p, timeout=6)
    except ProviderError as exc:
        reachable = False
        models = []
        ui.warn(f"could not reach the endpoint yet: {exc}")
    if models:
        if not p.get("model"):
            p["model"] = models[0]["id"]
            info = find_model_info(models, p["model"])
            if info:
                if not p.get("context_window") and info.get("context"):
                    p["context_window"] = int(info["context"])
                if not p.get("max_output") and info.get("max_output"):
                    p["max_output"] = int(info["max_output"])
            ui.info(f"detected model: {p['model']}")
        elif not find_model_info(models, p["model"]):
            ui.warn(f"saved model '{p['model']}' is not listed by the endpoint; run `hydra model ID` to pick one")
    elif reachable:
        ui.warn("endpoint is reachable but listed no models; set one with `hydra add " + pid + " --model ID`")
    save_config(cfg)
    ui.ok(f"active provider: {pid} — {p.get('label', pid)}")
    ui.info(f"model: {p.get('model') or '(not set)'}")
    ui.info(f"endpoint: {endpoint}")
    if not reachable and not p.get("model"):
        ui.warn(f"start the server, then run `hydra use {pid}` again to detect its model")
    return 0


def cmd_remove(args: Sequence[str]) -> int:
    if len(args) != 1:
        raise HydraError("Usage: hydra remove <provider>")
    pid = args[0]
    cfg = load_config()
    providers = cfg.get("providers", {})
    if pid not in providers:
        raise HydraError(f"Unknown provider '{pid}'.")
    del providers[pid]
    if cfg.get("active") == pid:
        cfg["active"] = next(iter(providers), None)
    save_config(cfg)
    ui.ok(f"removed provider '{pid}'")
    if cfg.get("active"):
        ui.info(f"active provider is now: {cfg['active']}")
    return 0


def cmd_add(args: Sequence[str]) -> int:
    if _has_help(args):
        print_help()
        return 0
    opts, positional = parse_options(
        args,
        value={
            "--url",
            "--label",
            "--protocol",
            "--model",
            "--small-model",
            "--api-key",
            "--api-key-env",
            "--auth",
            "--context",
            "--max-output",
            "--anthropic-url",
            "--openai-url",
        },
        boolean={"--no-activate", "--no-probe"},
        multi={"--header"},
    )
    if not positional:
        raise HydraError("Usage: hydra add <name> --url URL [--model ID] [--protocol openai|anthropic|both]")
    if len(positional) > 1:
        raise HydraError(f"Unexpected argument: {positional[1]}")
    pid = positional[0]
    if not pid.replace("-", "").replace("_", "").isalnum():
        raise HydraError("Provider name must contain only letters, numbers, '-' or '_'.")

    preset = PRESETS.get(pid, {})
    p: Dict[str, Any] = {}
    for key in ("label", "url", "protocol", "auth", "api_key_env", "context_window", "max_output"):
        if key in preset:
            p[key] = preset[key]
    p.setdefault("label", pid)
    p["protocol"] = p.get("protocol") or "openai"

    if opts.get("--url"):
        p["url"] = opts["--url"].strip().rstrip("/")
    if opts.get("--label"):
        p["label"] = opts["--label"]
    if opts.get("--protocol"):
        proto = str(opts["--protocol"]).lower()
        if proto not in ("openai", "anthropic", "both"):
            raise HydraError("--protocol must be one of: openai, anthropic, both")
        p["protocol"] = proto
    if opts.get("--auth"):
        style = str(opts["--auth"]).lower()
        if style not in ("none", "bearer", "x-api-key"):
            raise HydraError("--auth must be one of: none, bearer, x-api-key")
        p["auth"] = style
    if opts.get("--model"):
        p["model"] = opts["--model"]
    if opts.get("--small-model"):
        p["small_model"] = opts["--small-model"]
    if opts.get("--api-key"):
        p["api_key"] = opts["--api-key"]
    if opts.get("--api-key-env"):
        p["api_key_env"] = opts["--api-key-env"]
    if opts.get("--anthropic-url"):
        p["anthropic_url"] = opts["--anthropic-url"].strip().rstrip("/")
    if opts.get("--openai-url"):
        p["openai_url"] = opts["--openai-url"].strip().rstrip("/")
    for key in ("--context", "--max-output"):
        if opts.get(key):
            try:
                number = int(opts[key])
                if number <= 0:
                    raise ValueError
            except ValueError as exc:
                raise HydraError(f"{key} must be a positive integer") from exc
            p["context_window" if key == "--context" else "max_output"] = number
    if opts.get("--header"):
        headers: Dict[str, str] = {}
        for raw in opts["--header"]:
            if ":" not in raw:
                raise HydraError(f"--header must look like 'Name: Value', got: {raw}")
            k, v = raw.split(":", 1)
            headers[k.strip()] = v.strip()
        if headers:
            p["headers"] = headers

    if not p.get("url") and not (p.get("anthropic_url") or p.get("openai_url")):
        raise HydraError("An endpoint URL is required: pass --url URL (or use a preset name with a default URL).")

    if not opts.get("--no-probe"):
        try:
            models = fetch_models(p, timeout=6)
        except ProviderError as exc:
            ui.warn(f"could not query the endpoint yet: {exc}")
            models = []
        if models:
            ui.ok(f"endpoint reachable — {len(models)} model{'s' if len(models) != 1 else ''} found")
            if not p.get("model"):
                p["model"] = models[0]["id"]
                ui.info(f"selected model: {p['model']} (override with --model or `hydra add {pid} --model ID`)")
            info = find_model_info(models, p.get("model", ""))
            if info:
                if not p.get("context_window") and info.get("context"):
                    p["context_window"] = int(info["context"])
                if not p.get("max_output") and info.get("max_output"):
                    p["max_output"] = int(info["max_output"])
        elif not p.get("model"):
            ui.warn(f"no model selected yet. Start the server, then run `hydra use {pid}` to detect its model.")

    cfg = load_config()
    existed = pid in cfg.setdefault("providers", {})
    cfg["providers"][pid] = p
    if not opts.get("--no-activate") and (cfg.get("active") is None or cfg.get("active") not in cfg["providers"]):
        cfg["active"] = pid
    save_config(cfg)

    ui.ok(("updated" if existed else "added") + f" provider '{pid}' — {p.get('label', pid)}")
    ui.info(f"protocol: {protocol_of(p)}")
    if has_openai(p):
        ui.info(f"openai:   {openai_base(p)}")
    if has_anthropic(p):
        ui.info(f"anthropic: {anthropic_base(p)}")
    ui.info(f"model:    {p.get('model') or '(not set)'}")
    if p.get("context_window"):
        ui.info(f"context:  {int(p['context_window']):,} tokens")
    if p.get("max_output"):
        ui.info(f"max out:  {int(p['max_output']):,} tokens")
    if p.get("api_key"):
        ui.warn("the API key is stored in the config file (mode 600). Prefer --api-key-env for shared machines.")
    if cfg.get("active") == pid:
        print()
        print("  Next:  " + ui.cyan(f"hydra test {pid} --tools"))
        print("         " + ui.cyan("hydra claude --bypass") + "   (or codex, agy, pi, omp, opencode, aider, goose, qwen)")
    return 0


def cmd_discover(args: Sequence[str]) -> int:
    opts, positional = parse_options(
        args,
        value={"--host", "--timeout"},
        boolean={"--add", "--json", "--all"},
        multi={"--url"},
    )
    if positional:
        raise HydraError("Usage: hydra discover [--host HOST] [--add] [--json] [--all] [--url URL]")
    host = opts.get("--host") or "127.0.0.1"
    try:
        timeout = float(opts.get("--timeout") or 1.5)
    except ValueError as exc:
        raise HydraError("--timeout must be a number of seconds") from exc
    results = discover(host=host, timeout=timeout, extra_urls=opts.get("--url"))

    added: List[str] = []
    if opts.get("--add"):
        cfg = load_config()
        added = add_discovered(cfg, results)
        if cfg.get("active") not in cfg.get("providers", {}):
            cfg["active"] = next(iter(cfg.get("providers", {})), None)
        save_config(cfg)

    if opts.get("--json"):
        if opts.get("--add"):
            print(json.dumps({"results": results, "added": added}, indent=2, ensure_ascii=False))
        else:
            print(json.dumps(results, indent=2, ensure_ascii=False))
        return 0

    ui.heading(f"Local model servers on {host}")
    print()
    candidates = [r for r in results if r["status"] != "unreachable" or opts.get("--all")]
    if not candidates:
        ui.warn("No local model servers found on the standard ports.")
        print()
        print("  Start one (Ollama, llama.cpp, LM Studio, vLLM, Crucible...) and run this again,")
        print("  or add any endpoint manually:")
        print("     " + ui.cyan("hydra add my-server --url http://127.0.0.1:PORT/v1 --model MODEL"))
        if opts.get("--add"):
            print()
            ui.info("no providers were added")
        return 0

    for result in candidates:
        label = f"{result['label']} ({result['id']})"
        if result["status"] == "ok":
            models = result.get("models") or []
            names = [m["id"] for m in models]
            shown = ", ".join(names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else "")
            ui.ok(f"{label}  {ui.dim(result['url'])}")
            print(f"      protocol={result['protocol']}  models={shown}")
        elif result["status"] == "auth":
            ui.warn(f"{label}  {ui.dim(result['url'])}  — {result['error']}")
        elif result["status"] == "empty":
            ui.warn(f"{label}  {ui.dim(result['url'])}  — {result['error']}")
        else:
            ui.info(f"{label}  {ui.dim(result['url'])}  — {result['error']}")

    print()
    if opts.get("--add"):
        if added:
            cfg = load_config()
            ui.ok(f"added: {', '.join(added)}")
            if cfg.get("active"):
                ui.info(f"active provider: {cfg['active']}")
            print("  Next:  " + ui.cyan("hydra doctor") + "   then   " + ui.cyan("hydra claude"))
        else:
            ui.info("nothing new to add — every reachable server is already configured")
    else:
        print("  Add every reachable server:  " + ui.cyan("hydra discover --add"))
        print("  Add one manually:            " + ui.cyan("hydra add <name> --url URL"))
    return 0


def cmd_init(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, value={"--host", "--provider"}, boolean={"--yes"})
    if positional:
        raise HydraError("Usage: hydra init [--yes] [--host HOST] [--provider ID]")
    host = opts.get("--host") or "127.0.0.1"
    ui.banner()
    print("  Let's find your models and set up Hydra.")
    print()
    results = discover(host=host, timeout=1.5)
    reachable = [r for r in results if r["status"] == "ok"]

    cfg = load_config()
    existed_before = bool(cfg.get("providers"))
    added = add_discovered(cfg, results)
    providers = cfg.get("providers", {})

    if opts.get("--provider"):
        wanted = opts["--provider"]
        if wanted not in providers:
            raise HydraError(f"Provider '{wanted}' is not configured. Run `hydra discover` and `hydra add {wanted} ...` first.")
        cfg["active"] = wanted
    elif opts.get("--yes") or not sys.stdin.isatty():
        pass  # add_discovered already chose the highest-priority new provider
    elif len(reachable) > 1:
        print("  Which provider should be active?")
        for index, result in enumerate(reachable, 1):
            current = "  (current)" if cfg.get("active") == result["id"] else ""
            print(f"    {index:>2}) {result['label']} ({result['id']}){current}")
        try:
            answer = input("  Choose [1]: ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            print()
            answer = "1"
        if answer.isdigit() and 1 <= int(answer) <= len(reachable):
            cfg["active"] = reachable[int(answer) - 1]["id"]

    if cfg.get("active") not in providers:
        cfg["active"] = next(iter(providers), None)

    if providers or config_path().exists() or added:
        save_config(cfg)

    print()
    if reachable:
        ui.ok(f"found {len(reachable)} local model server{'s' if len(reachable) != 1 else ''}")
        for result in reachable:
            names = ", ".join(m["id"] for m in (result.get("models") or [])[:3])
            ui.info(f"{result['label']} ({result['id']}) at {result['url']} — {names}")
    else:
        ui.warn("no local model server found on the standard ports")
    if added:
        ui.ok(f"added providers: {', '.join(added)}")

    print()
    installed = [m["label"] for m in CLIENTS.values() if ui.which(m["binary"])]
    if installed:
        ui.ok("agent CLIs found: " + ", ".join(installed))
    else:
        ui.warn("no agent CLI installed yet — run `hydra claude` (or another agent) to install one automatically")

    print()
    if providers and cfg.get("active"):
        pid = cfg["active"]
        p = providers[pid]
        ui.heading("Ready")
        print(f"  Active provider:  {pid} — {p.get('label', pid)}")
        print(f"  Endpoint:         {openai_base(p) if has_openai(p) else anthropic_base(p)}")
        print(f"  Model:            {p.get('model') or '(not set)'}")
        print()
        print("  Try it:")
        print("    " + ui.cyan(f"hydra test {pid} --tools"))
        if installed:
            client = next((name for name in CLIENTS if ui.which(CLIENTS[name]["binary"])), "claude")
            print("    " + ui.cyan(f"hydra {client}") + "   # or --dry-run first")
        else:
            print("    " + ui.cyan("hydra claude") + "   # installs Claude Code on first launch")
            print("    " + ui.cyan("hydra doctor"))
        print("    " + ui.cyan("hydra discover") + "   # re-scan anytime")
    else:
        ui.heading("Next step")
        print("  No provider is configured yet. Add one in seconds:")
        print("    " + ui.cyan("hydra add ollama") + "        # if Ollama is on :11434")
        print("    " + ui.cyan("hydra add crucible --url http://127.0.0.1:8731"))
        print("    " + ui.cyan("hydra add my-vllm --url http://127.0.0.1:8000/v1 --model MODEL --api-key-env VLLM_API_KEY"))
        print("  Then run " + ui.cyan("hydra claude") + " (or codex, agy, pi, omp, opencode, aider, goose, qwen).")
    return 0


def cmd_models(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, value={"--provider", "--timeout"}, boolean={"--json"})
    if len(positional) > 1:
        raise HydraError("Usage: hydra models [provider] [--json]")
    cfg = load_config()
    pid, p = resolve_target(cfg, opts.get("--provider") or (positional[0] if positional else None))
    timeout = 10.0
    if opts.get("--timeout"):
        try:
            timeout = float(opts["--timeout"])
        except ValueError as exc:
            raise HydraError("--timeout must be a number of seconds") from exc
    models = get_catalog(p, timeout=timeout)
    changed = False
    current = p.get("model") or ""
    if models and not current:
        current = models[0]["id"]
        cfg["providers"][pid]["model"] = current
        changed = True
    info = find_model_info(models, current) if current else {}
    if info:
        if info.get("context") and not cfg["providers"][pid].get("context_window"):
            cfg["providers"][pid]["context_window"] = int(info["context"])
            changed = True
        if info.get("max_output") and not cfg["providers"][pid].get("max_output"):
            cfg["providers"][pid]["max_output"] = int(info["max_output"])
            changed = True
    if changed:
        save_config(cfg)

    if opts.get("--json"):
        print(json.dumps({"provider": pid, "model": current, "models": models}, indent=2, ensure_ascii=False))
        return 0

    ui.heading(f"Models served by {p.get('label', pid)} ({pid})")
    print()
    if not models:
        ui.warn("the endpoint returned no models")
        return 0
    rows = []
    for m in models:
        mark = "*" if m["id"] == current else " "
        rows.append([
            mark,
            m["id"],
            f"{int(m['context']):,}" if m.get("context") else "—",
            f"{int(m['max_output']):,}" if m.get("max_output") else "—",
        ])
    ui.table(["", "Model", "Context", "Max output"], rows)
    print()
    print(ui.dim("  * = selected. Set another with `hydra model ID`, `hydra claude --model ID`, or `/model` inside a launched CLI."))
    return 0


def cmd_model(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, value={"--provider"}, boolean={"--json"})
    if len(positional) > 1:
        raise HydraError("Usage: hydra model [ID] [--provider ID] [--json]")
    cfg = load_config()
    pid, p = resolve_target(cfg, opts.get("--provider"))
    p["_catalog"] = get_catalog(p)
    catalog = p["_catalog"]
    requested = positional[0] if positional else (p.get("model") or "")
    try:
        model = resolve_model(p, requested, catalog)
    except HydraError as exc:
        raise HydraError(str(exc)) from exc
    ctx, out = limits_for(p, model, catalog)
    changed = False
    if positional:
        old = p.get("model")
        cfg["providers"][pid]["model"] = model
        cfg["providers"][pid]["context_window"] = ctx
        cfg["providers"][pid]["max_output"] = out
        if p.get("small_model") == old:
            cfg["providers"][pid]["small_model"] = model
        save_config(cfg)
        changed = True
    if opts.get("--json"):
        print(json.dumps({"provider": pid, "model": model, "context": ctx, "max_output": out, "changed": changed, "models": catalog}, indent=2, ensure_ascii=False))
        return 0
    if changed:
        ui.ok(f"active model: {model}")
        ui.info(f"context: {ctx:,} tokens · max output: {out:,} tokens")
    else:
        ui.heading(f"Active model for {p.get('label', pid)} ({pid})")
        print()
        ui.info(f"{model} — context {ctx:,} · max output {out:,}")
        print()
        rows = []
        for row in catalog:
            mark = "*" if row["id"] == model else " "
            rows.append([mark, row["id"], f"{int(row['context']):,}", f"{int(row['max_output']):,}"])
        ui.table(["", "Model", "Context", "Max output"], rows)
        print()
        print(ui.dim("  Set another with `hydra model ID`, or switch live with `/model` inside a launched CLI."))
    return 0


def cmd_usage(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, boolean={"--json", "--reset"})
    if positional:
        raise HydraError("Usage: hydra usage [--json] [--reset]")
    if opts.get("--reset"):
        reset_usage()
        if opts.get("--json"):
            print(json.dumps(read_usage(), indent=2, ensure_ascii=False))
        else:
            ui.ok("usage counters reset")
        return 0
    data = read_usage()
    if opts.get("--json"):
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    ui.heading("Hydra utilization")
    print()
    if not data.get("requests") and not data.get("errors"):
        ui.info("no requests recorded yet. Launch a CLI through Hydra, then check again.")
        return 0
    ui.table(
        ["Counter", "Value"],
        [
            ["Requests", f"{int(data.get('requests') or 0):,}"],
            ["Errors", f"{int(data.get('errors') or 0):,}"],
            ["Input tokens", f"{int(data.get('input_tokens') or 0):,}"],
            ["Output tokens", f"{int(data.get('output_tokens') or 0):,}"],
            ["Cached input tokens", f"{int(data.get('cached_tokens') or 0):,}"],
            ["Compactions", f"{int(data.get('compactions') or 0):,}"],
        ],
    )
    models = data.get("models") or {}
    if models:
        print()
        ui.heading("Models")
        rows = []
        for mid, row in sorted(models.items(), key=lambda item: -(int(item[1].get("input_tokens") or 0) + int(item[1].get("output_tokens") or 0))):
            rows.append([
                mid,
                f"{int(row.get('requests') or 0):,}",
                f"{int(row.get('input_tokens') or 0):,}",
                f"{int(row.get('output_tokens') or 0):,}",
                f"{int(row.get('compactions') or 0):,}",
            ])
        ui.table(["Model", "Req", "Input", "Output", "Compact"], rows)
    last = data.get("last") or {}
    if last:
        print()
        context_note = ""
        if last.get("context_utilization_pct") is not None:
            context_note = f" · utilization {last['context_utilization_pct']}%"
        ui.info(
            f"last request: {last.get('provider') or '?'} / {last.get('model') or '?'} "
            f"({last.get('input_tokens', 0):,} in / {last.get('output_tokens', 0):,} out)"
            + (f"{context_note}" if context_note else "")
            + (" · compacted" if last.get("compacted") else "")
        )
    return 0


def cmd_test(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, value={"--provider"}, boolean={"--tools"})
    if len(positional) > 1:
        raise HydraError("Usage: hydra test [provider] [--tools]")
    cfg = load_config()
    return run_test(cfg, provider_id=opts.get("--provider") or (positional[0] if positional else None), tools=bool(opts.get("--tools")))


def cmd_doctor(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, value={"--provider"}, boolean={"--full"})
    if positional:
        raise HydraError("Usage: hydra doctor [provider] [--full]")
    cfg = load_config()
    return run_doctor(cfg, provider_id=opts.get("--provider") or (positional[0] if positional else None), full=bool(opts.get("--full")))


def cmd_env(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, value={"--provider"}, boolean={"--redact"})
    if positional:
        raise HydraError("Usage: hydra env [--provider ID] [--redact]")
    cfg = load_config()
    pid, p = resolve_target(cfg, opts.get("--provider"))
    env = shell_env("env", cfg, pid)
    if opts.get("--redact"):
        secret_words = ("KEY", "TOKEN", "SECRET", "PASSWORD")
        for key in list(env):
            if any(word in key.upper() for word in secret_words) and env[key]:
                env[key] = "***"
    print(f"# Hydra environment for provider '{pid}' ({p.get('label', pid)})")
    print(f"# model: {env.get('HYDRA_MODEL', '')}")
    if not has_anthropic(p) and has_openai(p):
        print("# This provider is OpenAI-only. For Anthropic clients (Claude Code), use `hydra claude`,")
        print("# `hydra shell`, `hydra run`, or `hydra gateway` — the Hydra gateway translates automatically.")
        print("# `hydra env` prints static native exports only and cannot keep a gateway alive.")
    print(format_env(env))
    return 0


def cmd_update(args: Sequence[str]) -> int:
    if _has_help(args):
        print_command_help("update")
        return 0
    opts, positional = parse_options(args, boolean={"--check"})
    if positional:
        raise HydraError("Usage: hydra update [--check]")
    update_hydra(check_only=bool(opts.get("--check")))
    return 0


def _remote_session_name(record: Dict[str, Any]) -> str:
    project = Path(str(record.get("project") or "")).name or "session"
    return f"{record.get('agent_label') or record.get('agent')} · {project} ({record.get('id')})"


def _print_remote_sessions(sessions: List[Dict[str, Any]]) -> None:
    rows: List[List[str]] = []
    for index, record in enumerate(sessions, 1):
        status = record.get("status") or {}
        remote = status.get("remote")
        project = Path(str(record.get("project") or "")).name or "session"
        if isinstance(remote, dict):
            state = f"remote :{remote.get('port')}"
        else:
            state = "local"
        rows.append(
            [
                str(index),
                str(record.get("id") or ""),
                str(record.get("agent_label") or record.get("agent") or "agent"),
                project,
                state,
            ]
        )
    ui.table(["#", "Session", "Agent", "Project", "State"], rows)


def _pick_remote_session(sessions: List[Dict[str, Any]], action: str) -> Optional[Dict[str, Any]]:
    if not sessions:
        return None
    interactive = sys.stdin.isatty()
    if len(sessions) == 1:
        record = sessions[0]
        if interactive:
            try:
                answer = input(f"{action} for {_remote_session_name(record)}? [Y/n] ").strip().lower()
            except EOFError:
                return None
            if answer not in ("", "y", "yes"):
                return None
        return record
    if not interactive:
        ids = ", ".join(str(record.get("id")) for record in sessions)
        raise HydraError(f"Several sessions are active. Pass a session id: hydra remote <id> ({ids})")
    ui.heading("Active Hydra sessions")
    _print_remote_sessions(sessions)
    print()
    while True:
        try:
            choice = input(f"Select a session [1-{len(sessions)}]: ").strip()
        except EOFError:
            return None
        if not choice:
            return None
        if choice.isdigit():
            index = int(choice)
            if 1 <= index <= len(sessions):
                return sessions[index - 1]
        ui.warn("Enter a session number from the list.")


def cmd_remote(args: Sequence[str]) -> int:
    if _has_help(args):
        print_command_help("remote")
        return 0
    opts, positional = parse_options(
        args,
        value={"--port", "--discovery-port", "--bind"},
        boolean={"--list", "--off", "--no-pairing", "--wsl-mirrored"},
    )
    if len(positional) > 1:
        raise HydraError("Usage: hydra remote [session-id] [--list] [--off]")
    if opts.get("--wsl-mirrored"):
        if not is_wsl():
            raise HydraError("--wsl-mirrored is only available inside WSL.")
        try:
            wsl_port = int(opts.get("--port", DEFAULT_PORT))
            wsl_discovery_port = int(opts.get("--discovery-port", DEFAULT_DISCOVERY_PORT))
        except (TypeError, ValueError) as exc:
            raise HydraError("--port and --discovery-port must be numbers.") from exc
        info = configure_wsl_mirrored()
        print()
        if info.get("changed"):
            ui.ok(f"WSL mirrored networking enabled in {info.get('path')}")
            if info.get("backup"):
                ui.info(f"Previous config backed up to {info.get('backup')}")
        else:
            ui.info(f"WSL mirrored networking is already set in {info.get('path')}")
        firewall = ensure_wsl_firewall(
            wsl_port,
            wsl_discovery_port,
            announce=lambda: ui.info("Opening Windows firewall for Hydra Remote — approve the Windows prompt once."),
        )
        if firewall.get("ok") and firewall.get("changed"):
            ui.ok(f"Windows firewall opened for TCP {wsl_port} and UDP {wsl_discovery_port}")
        elif firewall.get("ok"):
            ui.ok("Windows firewall already allows Hydra Remote")
        else:
            ui.warn("Windows firewall was not updated (permission prompt dismissed?). Run as Admin PowerShell:")
            print(f'    New-NetFirewallRule -DisplayName "Hydra Remote" -Direction Inbound -Action Allow -Protocol TCP -LocalPort {wsl_port} -Profile Any')
            print(f'    New-NetFirewallRule -DisplayName "Hydra Remote Discovery" -Direction Inbound -Action Allow -Protocol UDP -LocalPort {wsl_discovery_port} -Profile Any')
            print(f"    New-NetFirewallHyperVRule -Name 'Hydra Remote WSL TCP' -DisplayName 'Hydra Remote' -Direction Inbound -Action Allow -VMCreatorId '{WSL_VMCREATOR_ID}' -Protocol TCP -LocalPorts {wsl_port}")
            print(f"    New-NetFirewallHyperVRule -Name 'Hydra Remote WSL UDP' -DisplayName 'Hydra Remote Discovery' -Direction Inbound -Action Allow -VMCreatorId '{WSL_VMCREATOR_ID}' -Protocol UDP -LocalPorts {wsl_discovery_port}")
        needs_restart = bool(info.get("changed")) or wsl_network_status().get("is_nat")
        if needs_restart:
            ui.info("Restart WSL from Windows PowerShell: wsl --shutdown")
            ui.info("Then reopen WSL, start your Hydra session, and run `hydra remote` again.")
        else:
            ui.info("Run `hydra remote` in your session terminal, then open Hydra Android → Local Network.")
        print()
        return 0
    sessions = list_live_sessions()
    if opts.get("--list"):
        if not sessions:
            ui.warn("No active Hydra sessions. Start one with `hydra claude` (or another agent), then run `hydra remote` in another terminal.")
            return 0
        _print_remote_sessions(sessions)
        return 0
    if not sessions:
        ui.warn("No active Hydra sessions found.")
        ui.info("Start a session in one terminal: hydra claude (or codex, agy, pi, opencode, aider, goose, qwen)")
        ui.info("Then run hydra remote in another terminal to make it available to Hydra Android.")
        return 0
    session_id = positional[0] if positional else None
    if session_id:
        matches = [record for record in sessions if str(record.get("id")).startswith(session_id)]
        if not matches:
            available = ", ".join(str(record.get("id")) for record in sessions)
            raise HydraError(f"No active session matches '{session_id}'. Active: {available}.")
        if len(matches) > 1:
            raise HydraError(f"Session id '{session_id}' is ambiguous.")
        record = matches[0]
    else:
        record = _pick_remote_session(sessions, "Disable remote" if opts.get("--off") else "Enable remote")
        if record is None:
            return 0
    if opts.get("--off"):
        disable_session_remote(record)
        ui.ok(f"Remote access disabled for {_remote_session_name(record)}")
        return 0
    for other in sessions:
        if other.get("id") == record.get("id"):
            continue
        if isinstance((other.get("status") or {}).get("remote"), dict):
            raise HydraError(
                f"Another session is already remote: {_remote_session_name(other)}. "
                f"Disable it first with `hydra remote --off {other.get('id')}`."
            )
    try:
        port = int(opts.get("--port", DEFAULT_PORT))
        discovery_port = int(opts.get("--discovery-port", DEFAULT_DISCOVERY_PORT))
    except (TypeError, ValueError) as exc:
        raise HydraError("--port and --discovery-port must be numbers.") from exc
    if not (1 <= port <= 65535) or not (1 <= discovery_port <= 65535):
        raise HydraError("Ports must be between 1 and 65535.")
    was_remote = isinstance((record.get("status") or {}).get("remote"), dict)
    response = enable_session_remote(
        record,
        port=port,
        discovery_port=discovery_port,
        bind=str(opts.get("--bind") or "0.0.0.0"),
        pairing=not bool(opts.get("--no-pairing")),
    )
    remote = response.get("remote") or {}
    print()
    if was_remote:
        ui.info("Remote access is already enabled")
    else:
        ui.ok("Remote access enabled")
    print(f"    Session       {_remote_session_name(record)}")
    print(f"    Address       {remote.get('url')}")
    if remote.get("pairing"):
        print(f"    Pairing code  {format_pairing_code(remote.get('pairing_code'))}")
    else:
        ui.info("Pairing is off for this session (--no-pairing).")
    print(f"    Discovery     UDP {remote.get('discovery_port')} — Hydra Android finds it with Local Network")
    print(f"    Stop remote   hydra remote --off {record.get('id')}")
    print()
    status = wsl_network_status()
    if status.get("is_wsl") and status.get("is_nat"):
        wsl_host = urllib.parse.urlparse(str(remote.get("url") or "")).hostname or None
        for line in wsl_remote_guidance(
            port=port,
            discovery_port=discovery_port,
            wsl_host=wsl_host,
            windows_lan_ips=status.get("windows_lan_ips") or [],
        ):
            print(line)
        print()
    elif status.get("is_wsl"):
        bind = str(opts.get("--bind") or "0.0.0.0")
        if bind not in ("127.0.0.1", "localhost", "::1"):
            firewall = ensure_wsl_firewall(
                port,
                discovery_port,
                announce=lambda: ui.info("Opening Windows firewall for Hydra Remote — approve the Windows prompt once."),
            )
            if firewall.get("ok") and firewall.get("changed"):
                ui.ok(f"Windows firewall opened for TCP {port} and UDP {discovery_port}")
                print()
            elif not firewall.get("ok"):
                ui.warn("Windows firewall may block the phone. Allow Hydra Remote in Admin PowerShell:")
                print(f'    New-NetFirewallRule -DisplayName "Hydra Remote" -Direction Inbound -Action Allow -Protocol TCP -LocalPort {port} -Profile Any')
                print(f'    New-NetFirewallRule -DisplayName "Hydra Remote Discovery" -Direction Inbound -Action Allow -Protocol UDP -LocalPort {discovery_port} -Profile Any')
                print(f"    New-NetFirewallHyperVRule -Name 'Hydra Remote WSL TCP' -DisplayName 'Hydra Remote' -Direction Inbound -Action Allow -VMCreatorId '{WSL_VMCREATOR_ID}' -Protocol TCP -LocalPorts {port}")
                print(f"    New-NetFirewallHyperVRule -Name 'Hydra Remote WSL UDP' -DisplayName 'Hydra Remote Discovery' -Direction Inbound -Action Allow -VMCreatorId '{WSL_VMCREATOR_ID}' -Protocol UDP -LocalPorts {discovery_port}")
                print()
    return 0


def cmd_gateway(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, value={"--provider", "--model", "--host", "--port", "--timeout"})
    if positional:
        raise HydraError("Usage: hydra gateway [--provider ID] [--model ID] [--port 8787] [--host 127.0.0.1]")
    cfg = load_config()
    pid, p = resolve_target(cfg, opts.get("--provider"))
    p["id"] = pid
    catalog = get_catalog(p)
    p["_catalog"] = catalog
    try:
        p["model"] = resolve_model(p, opts.get("--model") or p.get("model"), catalog)
    except HydraError:
        p["model"] = opts.get("--model") or _resolve_model(p, None)
    try:
        port = int(opts.get("--port") or 8787)
        timeout = float(opts.get("--timeout") or cfg.get("settings", {}).get("request_timeout_s", 30) * 30)
    except ValueError as exc:
        raise HydraError("--port and --timeout must be numbers") from exc
    host = opts.get("--host") or "127.0.0.1"
    try:
        bridge = BridgeServer(p, host=host, port=port, timeout=timeout, quiet=False, catalog=catalog)
    except OSError as exc:
        raise HydraError(f"Cannot listen on {host}:{port}: {exc}") from exc
    ui.banner()
    ui.ok(f"Hydra gateway listening on {bridge.url}")
    ui.info(f"Provider: {pid} — {p.get('label', pid)} | model: {p['model']} | {len(catalog)} model{'s' if len(catalog) != 1 else ''}")
    ui.info(f"Anthropic: {bridge.url}/v1/messages")
    ui.info(f"OpenAI:    {bridge.url}/v1/chat/completions")
    ui.info(f"Responses: {bridge.url}/v1/responses")
    ui.info(f"Models: {bridge.url}/v1/models · Stats: {bridge.url}/stats")
    ui.info("Model switching, per-model limits, compaction, and usage counters are active on every request.")
    ui.info("Press Ctrl+C to stop.")
    try:
        bridge.serve_forever()
    except KeyboardInterrupt:
        print()
        ui.info("stopping gateway")
    finally:
        bridge.stop()
    return 0


def cmd_completion(args: Sequence[str]) -> int:
    if len(args) != 1 or args[0] not in ("bash", "zsh", "fish"):
        raise HydraError("Usage: hydra completion bash|zsh|fish")
    shell = args[0]
    words = " ".join(COMMANDS)
    if shell == "bash":
        print(f"# hydra bash completion\n_hydra_complete() {{\n  COMPREPLY=( $(compgen -W \"{words}\" -- \"${{COMP_WORDS[COMP_CWORD]}}\") )\n}}\ncomplete -F _hydra_complete hydra")
    elif shell == "zsh":
        print(f"#compdef hydra\n_hydra() {{\n  _arguments '1:command:({words})'\n}}\ncompdef _hydra hydra")
    else:
        print(f"# hydra fish completion\ncomplete -c hydra -f -a \"{words}\"")
    return 0


def cmd_install(args: Sequence[str]) -> int:
    opts, positional = parse_options(args, value={"--bin-dir"})
    if positional:
        raise HydraError("Usage: hydra install [--bin-dir DIR]")
    bin_dir = Path(opts.get("--bin-dir") or (Path.home() / ".local" / "bin")).expanduser()
    bin_dir.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parent.parent
    source = root / "hydra"
    if not source.exists():
        raise HydraError(f"Cannot find the hydra launcher at {source}")
    try:
        mode = source.stat().st_mode
        os.chmod(source, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    target = bin_dir / "hydra"
    resolved_source = source.resolve()
    if target.exists() or target.is_symlink():
        try:
            if target.resolve() == resolved_source:
                ui.ok(f"already installed: {target} -> {source}")
                return 0
        except OSError:
            pass
        backup = target.with_name(f"hydra.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            target.rename(backup)
            ui.warn(f"backed up existing {target} to {backup}")
        except OSError:
            target.unlink()
    target.symlink_to(resolved_source)
    ui.ok(f"installed {target} -> {source}")
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    if str(bin_dir) not in path_parts:
        ui.warn(f"{bin_dir} is not in PATH. Add: export PATH=\"{bin_dir}:$PATH\"")
    else:
        ui.info("run `hydra init` to get started")
    return 0


def cmd_home(args: Sequence[str]) -> int:
    if args:
        print_help()
        return 0
    cfg = load_config()
    ui.banner()
    _status_block(cfg, offline=True)
    if not cfg.get("providers"):
        print()
        print("  Quick start:")
        print("    " + ui.cyan("hydra init") + "                 find local models and CLIs")
        print("    " + ui.cyan("hydra discover --add") + "     scan local ports and add providers")
        print("    " + ui.cyan("hydra add <name> --url URL"))
        print("    " + ui.cyan("hydra --help") + "             every command and option")
        return 0
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print()
        print("  Next: " + ui.cyan("hydra status") + "  |  " + ui.cyan("hydra --help"))
        return 0

    print()
    ui.heading("What next?")
    print("   1) Launch an agent CLI")
    print("   2) Switch provider")
    print("   3) Test the active provider")
    print("   4) Discover local model servers")
    print("   5) Doctor")
    print("   q) Quit")
    try:
        choice = input("  Choose [q]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return 0
    if choice in ("q", ""):
        return 0
    if choice == "1":
        available = [name for name, meta in CLIENTS.items() if ui.which(meta["binary"])]
        auto_install = False
        if not available:
            auto_install = True
            available = list(CLIENTS)
            ui.info("No agent CLI installed yet — pick one and Hydra will install it now.")
        print()
        for index, name in enumerate(available, 1):
            suffix = "  (install on launch)" if auto_install else ""
            print(f"   {index:>2}) {CLIENTS[name]['label']:<12} ({name}){suffix}")
        try:
            pick = input("  Which CLI? [1]: ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if pick.isdigit() and 1 <= int(pick) <= len(available):
            return cmd_launch(available[int(pick) - 1], [])
        ui.warn("invalid choice")
        return 1
    if choice == "2":
        providers = list(cfg.get("providers", {}).keys())
        print()
        for index, pid in enumerate(providers, 1):
            p = cfg["providers"][pid]
            mark = "  (active)" if cfg.get("active") == pid else ""
            print(f"   {index:>2}) {pid:<16} {p.get('label', pid)} — {p.get('model') or '(not set)'}{mark}")
        try:
            pick = input("  Which provider? [1]: ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if pick.isdigit() and 1 <= int(pick) <= len(providers):
            return cmd_use([providers[int(pick) - 1]])
        ui.warn("invalid choice")
        return 1
    if choice == "3":
        return cmd_test(["--tools"])
    if choice == "4":
        return cmd_discover(["--add"])
    if choice == "5":
        return cmd_doctor([])
    ui.warn("unknown choice")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args:
            return cmd_home([])
        first, rest = args[0], args[1:]
        if first in ("-h", "--help", "help"):
            if first == "help" and rest:
                target = rest[0]
                if target in CLIENTS or target in ("run", "shell"):
                    print_client_help(target)
                elif not print_command_help(target):
                    print_help()
            else:
                print_help()
            return 0
        command_name = COMMAND_ALIASES.get(first, first)
        before_passthrough = rest[: rest.index("--")] if "--" in rest else rest
        if command_name in COMMAND_HELP and any(arg in ("-h", "--help") for arg in before_passthrough):
            print_command_help(command_name)
            return 0
        if first in ("-v", "--version", "version"):
            print(f"hydra {__version__}")
            return 0
        if first in CLIENTS or first in ("run", "shell"):
            return cmd_launch(first, rest)
        if first == "launch":
            if not rest or rest[0] in ("-h", "--help"):
                print("Usage: hydra launch <claude|codex|agy|pi|omp|opencode|aider|goose|qwen|run|shell> [options] [-- args]")
                return 0
            return cmd_launch(rest[0], rest[1:])
        if first == "init":
            return cmd_init(rest)
        if first == "discover":
            return cmd_discover(rest)
        if first == "add":
            return cmd_add(rest)
        if first in ("providers", "list", "ls"):
            return cmd_providers(rest)
        if first == "use":
            return cmd_use(rest)
        if first in ("remove", "rm"):
            return cmd_remove(rest)
        if first == "models":
            return cmd_models(rest)
        if first == "model":
            return cmd_model(rest)
        if first == "usage":
            return cmd_usage(rest)
        if first == "test":
            return cmd_test(rest)
        if first == "doctor":
            return cmd_doctor(rest)
        if first == "status":
            return cmd_status(rest)
        if first == "env":
            return cmd_env(rest)
        if first in ("gateway", "serve"):
            return cmd_gateway(rest)
        if first == "completion":
            return cmd_completion(rest)
        if first == "install":
            return cmd_install(rest)
        if first == "update":
            return cmd_update(rest)
        if first == "remote":
            return cmd_remote(rest)
        raise HydraError(f"Unknown command: {first}. Run `hydra --help` to see all commands.")
    except HydraError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0
