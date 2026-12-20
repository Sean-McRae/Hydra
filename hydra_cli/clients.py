"""Client adapters: point coding agents at the active Hydra provider."""
from __future__ import annotations

import copy
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .bridge import BridgeServer
from .catalog import get_catalog, limits_for, resolve_model
from .install import augment_path, find_binary, install_cli, manual_install_command
from .remote import PtySession
from .transcript import TranscriptRecorder
from .resume import build_resume_hint
from .config import (
    HydraError,
    anthropic_base,
    auth_style,
    config_dir,
    fetch_models,
    find_model_info,
    has_anthropic,
    has_openai,
    openai_base,
    protocol_of,
    resolve_key,
)

CLIENTS: Dict[str, Dict[str, str]] = {
    "claude": {"label": "Claude Code", "binary": "claude", "help": "Anthropic-native coding agent"},
    "codex": {"label": "Codex CLI", "binary": "codex", "help": "OpenAI coding agent (Responses API)"},
    "agy": {"label": "Agy CLI", "binary": "agy", "help": "Google Antigravity CLI"},
    "pi": {"label": "Pi", "binary": "pi", "help": "Pi coding agent (pi.dev)"},
    "omp": {"label": "Oh My Pi", "binary": "omp", "help": "Oh My Pi agent"},
    "opencode": {"label": "OpenCode", "binary": "opencode", "help": "Open-source coding agent"},
    "aider": {"label": "Aider", "binary": "aider", "help": "AI pair programmer"},
    "goose": {"label": "Goose", "binary": "goose", "help": "Block's local agent"},
    "qwen": {"label": "Qwen Code", "binary": "qwen", "help": "Alibaba Qwen coding agent"},
}


@dataclass
class LaunchOptions:
    provider: Optional[str] = None
    model: Optional[str] = None
    small: Optional[str] = None
    bypass: bool = False
    dry_run: bool = False
    isolate: bool = True
    no_install: bool = False
    project: Optional[str] = None
    passthrough: List[str] = field(default_factory=list)


@dataclass
class Plan:
    client: str
    cmd: List[str]
    env: Dict[str, str]
    provider_id: str
    provider: Dict[str, Any]
    model: str
    notes: List[str] = field(default_factory=list)
    used_bridge: bool = False
    writes_config: bool = False
    cwd: Optional[str] = None


def _int_or_none(value: Any) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _catalog_rows(p: Dict[str, Any], model: str = "", small: str = "") -> List[Dict[str, Any]]:
    """Return every model plus its limits, without extra network calls.

    Launch builds the full live catalog once and attaches it as ``_catalog``.
    Direct plan_* calls (unit tests, dry runs) synthesize the configured models.
    """
    raw = p.get("_catalog")
    rows: List[Dict[str, Any]] = []
    seen = set()
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict) or not row.get("id") or row["id"] in seen:
                continue
            seen.add(row["id"])
            rows.append({"id": str(row["id"]), "context": _int_or_none(row.get("context")), "max_output": _int_or_none(row.get("max_output"))})
    pd_ctx = _int_or_none(p.get("context_window"))
    pd_out = _int_or_none(p.get("max_output"))
    for mid in [model, small, p.get("small_model"), p.get("model")]:
        if mid and str(mid) not in seen:
            seen.add(str(mid))
            rows.append({"id": str(mid), "context": pd_ctx, "max_output": pd_out})
    for row in rows:
        if row["id"] == model and (not row.get("context") or not row.get("max_output")):
            row["context"] = row.get("context") or pd_ctx
            row["max_output"] = row.get("max_output") or pd_out
        entry_ctx, entry_out = limits_for(p, row["id"], [{**r, "context": r.get("context") or 0, "max_output": r.get("max_output") or 0} for r in rows] if rows else None)
        row["context"] = row.get("context") or entry_ctx
        row["max_output"] = row.get("max_output") or entry_out
    return rows


def _model_context(p: Dict[str, Any], model: str) -> Tuple[Optional[int], Optional[int]]:
    ctx = _int_or_none(p.get("context_window"))
    out = _int_or_none(p.get("max_output"))
    rows = p.get("_catalog") if isinstance(p.get("_catalog"), list) else None
    if rows is not None:
        info = find_model_info(rows, model)
        if info:
            ctx = _int_or_none(info.get("context")) or ctx
            out = _int_or_none(info.get("max_output")) or out
    if ctx and out:
        return ctx, out
    try:
        models = fetch_models(p, timeout=4.0)
        info = find_model_info(models, model)
        if info:
            ctx = ctx or _int_or_none(info.get("context"))
            out = out or _int_or_none(info.get("max_output"))
    except Exception:
        pass
    return ctx, out


def _json_write(path: Path, data: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def _codex_model_catalog(p: Dict[str, Any], provider_id: str, model: str, small: str) -> Optional[Path]:
    """Write a Codex model catalog from the installed Codex plus live limits.

    Codex needs metadata for custom model ids to keep apply_patch and to show
    only Hydra's live models in /model. The shape comes from the installed
    Codex's own bundled catalog, so it adapts across Codex versions; every
    model's context window comes from Hydra's live catalog, never a constant.
    """
    codex = shutil.which("codex")
    if not codex:
        return None
    try:
        proc = subprocess.run(
            [codex, "debug", "models", "--bundled"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        bundled = json.loads(proc.stdout)
        templates = bundled.get("models") if isinstance(bundled, dict) else None
    except Exception:
        return None
    if not isinstance(templates, list) or not templates:
        return None
    usable = [m for m in templates if isinstance(m, dict) and m.get("slug") and m.get("apply_patch_tool_type")]
    if not usable:
        usable = [m for m in templates if isinstance(m, dict) and m.get("slug")]
    if not usable:
        return None
    # Prefer a standard Responses catalog entry (no lite/code-mode extension),
    # because Hydra translates the Responses API for every backend.
    template = next((m for m in usable if not m.get("use_responses_lite") and not m.get("tool_mode")), usable[0])
    rows = _catalog_rows(p, model, small)
    entries: List[Dict[str, Any]] = []
    seen = set()
    for index, row in enumerate(rows):
        mid = str(row.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        entry = copy.deepcopy(template)
        entry.update(
            {
                "slug": mid,
                "display_name": mid,
                "description": f"{p.get('label') or provider_id} via Hydra",
                "priority": index + 1,
                "visibility": "list",
                "supported_in_api": True,
                "use_responses_lite": False,
                "tool_mode": None,
                "additional_speed_tiers": [],
                "service_tiers": [],
                "availability_nux": None,
                "upgrade": None,
                "experimental_supported_tools": [],
                "input_modalities": ["text", "image"],
            }
        )
        ctx = _int_or_none(row.get("context"))
        if ctx:
            entry["context_window"] = ctx
            entry["max_context_window"] = ctx
        entries.append(entry)
    if not entries:
        return None
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in (provider_id or "provider"))
    path = config_dir() / "codex" / f"{safe}-models.json"
    try:
        _json_write(path, {"models": entries})
    except OSError:
        return None
    return path


def _backup_once(path: Path) -> None:
    if path.exists():
        backup = path.with_name(path.name + ".hydra-bak")
        if not backup.exists():
            shutil.copy2(path, backup)


def _base_env() -> Dict[str, str]:
    env = os.environ.copy()
    # Inherited session markers can disable transcript persistence or point at
    # a parent session. A fresh Hydra launch should be a clean top-level session.
    for key in (
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_BRIDGE_SESSION_ID",
        "CLAUDE_CODE_SESSION_ATTENDED",
        "CLAUDE_PID",
        "CLAUDECODE",
    ):
        env.pop(key, None)
    env["CLAUDE_CODE_FORCE_SESSION_PERSISTENCE"] = "1"
    return env


def _common_env(p: Dict[str, Any], provider_id: str, model: str, small: str) -> Dict[str, str]:
    return {
        "HYDRA_PROVIDER": provider_id,
        "HYDRA_MODEL": model,
        "HYDRA_SMALL_MODEL": small,
    }


def _openai_env(env: Dict[str, str], p: Dict[str, Any], model: str) -> None:
    key = resolve_key(p)
    env["OPENAI_BASE_URL"] = openai_base(p)
    env["OPENAI_API_KEY"] = key or "local"
    env["OPENAI_MODEL"] = model
    env.setdefault("OPENAI_API_KEY", key or "local")


def _anthropic_env(env: Dict[str, str], p: Dict[str, Any], base: str, model: str, small: str) -> None:
    key = resolve_key(p)
    env["ANTHROPIC_BASE_URL"] = base
    if auth_style(p) == "x-api-key":
        env["ANTHROPIC_API_KEY"] = key or "local"
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
    else:
        env["ANTHROPIC_AUTH_TOKEN"] = key or "local"
        env.pop("ANTHROPIC_API_KEY", None)
    env["ANTHROPIC_MODEL"] = model
    env["ANTHROPIC_SMALL_FAST_MODEL"] = small
    env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = small
    env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = model
    env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = model
    env["CLAUDE_CODE_SUBAGENT_MODEL"] = model


def _isolate_claude(env: Dict[str, str]) -> Optional[Path]:
    """Keep model pins out of the user's global ~/.claude/settings.json."""
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(env["CLAUDE_CONFIG_DIR"])
    src = Path.home() / ".claude"
    dst = config_dir() / "claude"
    try:
        dst.mkdir(parents=True, exist_ok=True)
        for item in (
            "skills",
            "agents",
            "commands",
            "plugins",
            "projects",
            "statsig",
            "todos",
            "shell-snapshots",
            "ide",
            ".credentials.json",
        ):
            source = src / item
            target = dst / item
            if source.exists() and not target.exists() and not target.is_symlink():
                target.symlink_to(source)
        settings = dst / "settings.json"
        if not settings.exists():
            data: Dict[str, Any] = {}
            src_settings = src / "settings.json"
            if src_settings.exists():
                try:
                    loaded = json.loads(src_settings.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except Exception:
                    data = {}
            data.pop("model", None)
            settings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        env["CLAUDE_CONFIG_DIR"] = str(dst)
        return dst
    except OSError:
        return None


def _resolve_model(p: Dict[str, Any], override: Optional[str]) -> str:
    model = override or p.get("model")
    if model:
        return str(model)
    try:
        models = fetch_models(p, timeout=5.0)
    except Exception as exc:
        raise HydraError(f"Provider '{p.get('id', '?')}' has no model set and its model list failed: {exc}") from exc
    if not models:
        raise HydraError("Provider lists no models. Set one with `--model` or pass `--model` to `hydra add`.")
    return models[0]["id"]


def _resolve_small(p: Dict[str, Any], override: Optional[str], model: str) -> str:
    return str(override or p.get("small_model") or model)


def _python_exe() -> str:
    return sys.executable


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

def plan_claude(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    anthropic_url: str,
    write: bool,
) -> Plan:
    cmd = ["claude"]
    if opts.bypass:
        cmd.append("--permission-mode")
        cmd.append("bypassPermissions")
    cmd.extend(opts.passthrough)

    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    _anthropic_env(env, p, anthropic_url, model, small)

    ctx, out = _model_context(p, model)
    if ctx:
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(ctx)
        # Claude Code clamps auto-compact windows below 100k and warns; only
        # pin it when the model's context is at least that large.
        if ctx >= 100000:
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(ctx)
        else:
            env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
    if out:
        env.setdefault("CLAUDE_CODE_MAX_OUTPUT_TOKENS", str(out))
    env.setdefault("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", "1")
    env.setdefault("API_TIMEOUT_MS", "900000")
    env.setdefault("CLAUDE_STREAM_IDLE_TIMEOUT_MS", "900000")
    env.setdefault("CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS", "1800000")
    env.setdefault("CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS", "900000")
    env.setdefault("API_FORCE_IDLE_TIMEOUT", "0")
    env.setdefault("CLAUDE_CODE_ATTRIBUTION_HEADER", "0")
    env.setdefault("CLAUDE_CODE_ENABLE_FINE_GRAINED_TOOL_STREAMING", "1")
    env.setdefault("CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL", "1h")
    for key in (
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT",
        "DISABLE_AUTO_COMPACT",
        "DISABLE_COMPACT",
    ):
        env.pop(key, None)

    notes: List[str] = []
    if write and opts.isolate:
        isolated = _isolate_claude(env)
        if isolated:
            notes.append(f"Claude config isolated at {isolated} (global settings untouched)")
    return Plan("claude", cmd, env, provider_id, p, model, notes)


# ---------------------------------------------------------------------------
# Pi / OMP (pi-family config format)
# ---------------------------------------------------------------------------

def _prefer_openai(p: Dict[str, Any]) -> bool:
    """Use OpenAI when the provider (or gateway) can speak it natively."""
    upstream = str(p.get("_upstream_protocol") or protocol_of(p))
    return has_openai(p) and upstream != "anthropic"


def _pi_style_provider(p: Dict[str, Any], provider_id: str, model: str, small: str, ctx: Optional[int], out: Optional[int], name: str) -> Tuple[str, Dict[str, Any]]:
    key = resolve_key(p)
    models: List[Dict[str, Any]] = []
    seen = set()
    for row in _catalog_rows(p, model, small):
        mid = row["id"]
        if mid in seen:
            continue
        seen.add(mid)
        entry: Dict[str, Any] = {"id": mid}
        row_ctx = _int_or_none(row.get("context")) or (ctx if mid == model else None)
        row_out = _int_or_none(row.get("max_output")) or (out if mid == model else None)
        if row_ctx:
            entry["contextWindow"] = int(row_ctx)
        if row_out:
            entry["maxTokens"] = int(row_out)
        models.append(entry)
    if _prefer_openai(p):
        api = "openai-completions"
        base = openai_base(p)
        auth_key = key or "none"
    elif has_anthropic(p):
        api = "anthropic-messages"
        base = anthropic_base(p)
        auth_key = key or "none"
    else:
        raise HydraError(f"Provider '{provider_id}' has no usable endpoint for {name}.")
    return api, {
        "baseUrl": base,
        "api": api,
        "apiKey": auth_key,
        "models": models,
    }


def _register_pi(p: Dict[str, Any], provider_id: str, model: str, small: str, ctx: Optional[int], out: Optional[int]) -> str:
    name = f"hydra-{provider_id}"
    api, block = _pi_style_provider(p, provider_id, model, small, ctx, out, "pi")
    pi_dir = Path.home() / ".pi" / "agent"
    pi_dir.mkdir(parents=True, exist_ok=True)
    models_path = pi_dir / "models.json"
    data: Dict[str, Any] = {}
    if models_path.exists():
        try:
            loaded = json.loads(models_path.read_text(encoding="utf-8") or "{}")
            if not isinstance(loaded, dict):
                raise ValueError("not an object")
            data = loaded
        except Exception as exc:
            raise HydraError(f"Cannot safely edit {models_path}: {exc}") from exc
        _backup_once(models_path)
    data.setdefault("providers", {})
    if not isinstance(data["providers"], dict):
        data["providers"] = {}
    data["providers"][name] = block
    _json_write(models_path, data)

    settings_path = pi_dir / "settings.json"
    settings: Dict[str, Any] = {}
    if settings_path.exists():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8") or "{}")
            if isinstance(loaded, dict):
                settings = loaded
        except Exception:
            settings = {}
        _backup_once(settings_path)
    if not isinstance(settings.get("subagents"), dict):
        settings["subagents"] = {}
    settings["subagents"]["defaultModel"] = f"{name}/{model}"
    _json_write(settings_path, settings, mode=0o600)
    return name


def plan_pi(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    write: bool,
) -> Plan:
    name = f"hydra-{provider_id}"
    ctx, out = _model_context(p, model)
    _pi_style_provider(p, provider_id, model, small, ctx, out, "pi")
    cmd = ["pi", "--provider", name, "--model", model]
    if opts.bypass:
        cmd.append("--approve")
    cmd.extend(opts.passthrough)
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    notes: List[str] = []
    if ctx:
        notes.append(f"context window: {ctx}")
    if out:
        notes.append(f"max output: {out}")
    if write:
        _register_pi(p, provider_id, model, small, ctx, out)
        notes.append(f"registered provider {name} in ~/.pi/agent/models.json")
    else:
        notes.append(f"would register provider {name} in ~/.pi/agent/models.json")
    return Plan("pi", cmd, env, provider_id, p, model, notes, writes_config=True)


def _omp_existing(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            return loaded
    except Exception:
        pass
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        if isinstance(loaded, dict):
            return loaded
    except Exception:
        pass
    raise HydraError(
        f"Cannot safely edit {path}: it is not JSON and PyYAML is not available. "
        "Fix the file or install PyYAML, then try again."
    )


def plan_omp(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    write: bool,
) -> Plan:
    name = f"hydra-{provider_id}"
    ctx, out = _model_context(p, model)
    api, block = _pi_style_provider(p, provider_id, model, small, ctx, out, "omp")
    cmd = ["omp", "--model", f"{name}/{model}"]
    if opts.bypass:
        cmd.extend(["--approval-mode", "yolo"])
    cmd.extend(opts.passthrough)
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    env["PI_SMOL_MODEL"] = f"{name}/{model}"
    env["PI_PLAN_MODEL"] = f"{name}/{model}"
    notes: List[str] = []
    if ctx:
        notes.append(f"context window: {ctx}")
    if out:
        notes.append(f"max output: {out}")
    if write:
        omp_dir = Path.home() / ".omp" / "agent"
        omp_dir.mkdir(parents=True, exist_ok=True)
        models_path = omp_dir / "models.yml"
        data = _omp_existing(models_path)
        _backup_once(models_path)
        providers = data.setdefault("providers", {})
        if not isinstance(providers, dict):
            providers = {}
            data["providers"] = providers
        providers[name] = block
        _json_write(models_path, data)
        notes.append(f"registered provider {name} in ~/.omp/agent/models.yml")
    else:
        notes.append(f"would register provider {name} in ~/.omp/agent/models.yml")
    return Plan("omp", cmd, env, provider_id, p, model, notes, writes_config=True)


# ---------------------------------------------------------------------------
# OpenCode
# ---------------------------------------------------------------------------

def _opencode_block(p: Dict[str, Any], provider_id: str, model: str, small: str, ctx: Optional[int], out: Optional[int]) -> Dict[str, Any]:
    key = resolve_key(p)
    models: Dict[str, Any] = {}
    for row in _catalog_rows(p, model, small):
        mid = row["id"]
        if mid in models:
            continue
        entry: Dict[str, Any] = {"name": mid.split("/")[-1]}
        row_ctx = _int_or_none(row.get("context")) or (ctx if mid == model else None)
        row_out = _int_or_none(row.get("max_output")) or (out if mid == model else None)
        if row_ctx:
            entry["limit"] = {"context": int(row_ctx), "output": int(row_out or min(8192, row_ctx // 2))}
        models[mid] = entry
    if _prefer_openai(p):
        npm = "@ai-sdk/openai-compatible"
        base = openai_base(p)
    elif has_anthropic(p):
        npm = "@ai-sdk/anthropic"
        base = anthropic_base(p)
    else:
        raise HydraError(f"Provider '{provider_id}' has no usable endpoint for opencode.")
    return {
        "name": p.get("label") or provider_id,
        "npm": npm,
        "options": {"baseURL": base, "apiKey": key or "local"},
        "models": models,
    }


def plan_opencode(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    write: bool,
) -> Plan:
    name = f"hydra-{provider_id}"
    ctx, out = _model_context(p, model)
    block = _opencode_block(p, provider_id, model, small, ctx, out)
    project = Path(opts.project or os.getcwd()).expanduser()
    if not project.is_dir():
        raise HydraError(f"Project directory not found: {project}")
    project = project.resolve()
    cfg_path = project / "opencode.json"

    cmd = ["opencode", "--model", f"{name}/{model}"]
    cmd.extend(opts.passthrough)
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    env["PARITY_PROVIDER_ID"] = name
    env["PARITY_MODEL"] = model
    notes: List[str] = []
    if write:
        data: Dict[str, Any] = {}
        if cfg_path.exists():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8") or "{}")
                if not isinstance(loaded, dict):
                    raise ValueError("not an object")
                data = loaded
            except Exception as exc:
                raise HydraError(
                    f"Cannot safely edit {cfg_path}: {exc}. Move or fix the file, then try again."
                ) from exc
            _backup_once(cfg_path)
        data.setdefault("$schema", "https://opencode.ai/config.json")
        providers = data.setdefault("provider", {})
        if not isinstance(providers, dict):
            providers = {}
            data["provider"] = providers
        providers[name] = block
        if opts.bypass:
            permission = data.get("permission")
            if not isinstance(permission, dict):
                permission = {}
            permission.update({"edit": "allow", "bash": "allow", "webfetch": "allow"})
            data["permission"] = permission
        _json_write(cfg_path, data, mode=0o600)
        notes.append(f"wrote provider {name} to {cfg_path}")
    else:
        notes.append(f"would write provider {name} to {cfg_path}")
    return Plan("opencode", cmd, env, provider_id, p, model, notes, writes_config=True, cwd=str(project))


# ---------------------------------------------------------------------------
# Codex, Aider, Goose, Qwen Code
# ---------------------------------------------------------------------------

def plan_codex(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    write: bool,
) -> Plan:
    if not has_openai(p) and not has_anthropic(p):
        raise HydraError(f"Provider '{provider_id}' has no usable API endpoint for codex.")
    wire = str(p.get("codex_wire_api") or "responses")
    key = resolve_key(p) or "local"
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    env["HYDRA_PROVIDER_KEY"] = key
    env["OPENAI_API_KEY"] = key
    env["OPENAI_BASE_URL"] = openai_base(p)
    ctx, out = _model_context(p, model)
    cmd = ["codex"]
    if "--no-daemon" not in opts.passthrough:
        # -c overrides run in embedded mode; --no-daemon selects it cleanly
        # and avoids Codex's shared-server warning in the interactive TUI.
        cmd.append("--no-daemon")
    cmd.extend([
        "-m",
        model,
        "-c",
        'model_provider="hydra"',
        "-c",
        'model_providers.hydra.name="Hydra"',
        "-c",
        f'model_providers.hydra.base_url="{openai_base(p)}"',
        "-c",
        'model_providers.hydra.env_key="HYDRA_PROVIDER_KEY"',
        "-c",
        f'model_providers.hydra.wire_api="{wire}"',
    ])
    catalog_path = _codex_model_catalog(p, provider_id, model, small) if write else None
    if catalog_path is not None:
        cmd.extend(["-c", f"model_catalog_json={json.dumps(str(catalog_path))}"])
        notes = [f"OpenAI Responses endpoint: {openai_base(p)}"]
        notes.append(f"model catalog: {len(_catalog_rows(p, model, small))} models ({catalog_path})")
    else:
        if ctx:
            cmd.extend(["-c", f"model_context_window={int(ctx)}"])
            cmd.extend(["-c", f"model_auto_compact_token_limit={max(1024, int(ctx * 0.8))}"])
        notes = [f"OpenAI Responses endpoint: {openai_base(p)}"]
        if ctx:
            notes.append(f"context window: {ctx}" + (f", max output: {out}" if out else ""))
    if opts.bypass:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    if "--search" not in opts.passthrough:
        cmd.append("--search")
    cmd.extend(opts.passthrough)
    return Plan("codex", cmd, env, provider_id, p, model, notes)


def plan_agy(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    write: bool,
) -> Plan:
    """Configure Google Antigravity CLI (agy) to use Hydra's Gemini endpoint."""
    if not has_openai(p) and not has_anthropic(p):
        raise HydraError(f"Provider '{provider_id}' has no usable API endpoint for agy.")
    cfg_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    key = resolve_key(p) or "local"
    gateway_url = str(p.get("_gateway_url") or "http://127.0.0.1:8787").rstrip("/")
    rows = _catalog_rows(p, model, small)
    if not any(row["id"] == model for row in rows):
        rows.insert(0, {"id": model, "context": _int_or_none(p.get("context_window")), "max_output": _int_or_none(p.get("max_output"))})
    notes: List[str] = []
    if write:
        data: Dict[str, Any] = {}
        if cfg_path.exists():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8") or "{}")
                if not isinstance(loaded, dict):
                    raise ValueError("not an object")
                data = loaded
            except Exception as exc:
                raise HydraError(
                    f"Cannot safely edit {cfg_path}: {exc}. Move or fix the file, then try again."
                ) from exc
            _backup_once(cfg_path)
        data["modelProvider"] = "gemini"
        data["model"] = model
        config = data.get("customModelsConfig")
        if not isinstance(config, dict):
            config = {}
            data["customModelsConfig"] = config
        custom = config.get("customModels")
        if not isinstance(custom, dict):
            custom = {}
            config["customModels"] = custom
        # Replace only Hydra-managed entries; keep unrelated custom models.
        custom = {k: v for k, v in custom.items() if not str(k).startswith("hydra:")}
        for row in rows:
            model_id = str(row["id"])
            entry: Dict[str, Any] = {
                "modelName": f"gemini-api://{model_id}",
                "label": model_id,
                "apiProvider": "API_PROVIDER_GOOGLE_GEMINI",
                "toolFormatterType": "TOOL_FORMATTER_TYPE_NONE",
                "modelFeatures": {
                    "supportsImages": True,
                    "supportsPdf": False,
                    "supportsVideo": False,
                    "supportsAudio": False,
                    "supportsToolCalls": True,
                    "supportsThinking": True,
                    "zeroShotCapable": True,
                },
            }
            context = row.get("context") or _int_or_none(p.get("context_window"))
            max_output = row.get("max_output") or _int_or_none(p.get("max_output"))
            if context:
                entry["maxTokens"] = int(context)
            if max_output:
                entry["maxOutputTokens"] = int(max_output)
            custom[f"hydra:{model_id}"] = entry
        config["customModels"] = custom
        _json_write(cfg_path, data, mode=0o600)
        notes.append(f"wrote Hydra models to {cfg_path}")
    else:
        notes.append(f"would write Hydra models to {cfg_path}")
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    env["HYDRA_PROVIDER_KEY"] = key
    env["GEMINI_API_KEY"] = key
    env["GOOGLE_GEMINI_BASE_URL"] = gateway_url
    env["GEMINI_MODEL"] = model
    cmd = ["agy"]
    if "--model" not in opts.passthrough:
        cmd.extend(["--model", model])
    if opts.bypass and "--dangerously-skip-permissions" not in opts.passthrough:
        cmd.append("--dangerously-skip-permissions")
    cmd.extend(opts.passthrough)
    notes.append(f"GEMINI_API_KEY + GOOGLE_GEMINI_BASE_URL={gateway_url}")
    return Plan("agy", cmd, env, provider_id, p, model, notes, writes_config=True, cwd=opts.project or None)


def plan_aider(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    write: bool,
) -> Plan:
    key = resolve_key(p) or "local"
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    if _prefer_openai(p):
        env["OPENAI_API_BASE"] = openai_base(p)
        env["OPENAI_API_KEY"] = key
        model_ref = f"openai/{model}"
    elif has_anthropic(p):
        env["ANTHROPIC_API_BASE"] = anthropic_base(p)
        env["ANTHROPIC_API_KEY"] = key
        model_ref = f"anthropic/{model}"
    else:
        raise HydraError(f"Provider '{provider_id}' has no usable endpoint for aider.")
    cmd = ["aider", "--model", model_ref, "--no-gitignore", "--no-show-model-warnings", "--no-check-update"]
    if opts.bypass:
        cmd.append("--yes-always")
    cmd.extend(opts.passthrough)
    return Plan("aider", cmd, env, provider_id, p, model, [f"aider model: {model_ref}"])


def plan_goose(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    write: bool,
) -> Plan:
    key = resolve_key(p) or "local"
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    if _prefer_openai(p):
        base = openai_base(p)
        parsed = urllib.parse.urlparse(base)
        host = f"{parsed.scheme}://{parsed.netloc}"
        base_path = (parsed.path.rstrip("/") + "/chat/completions").lstrip("/")
        env["GOOSE_PROVIDER"] = "openai"
        env["OPENAI_HOST"] = host
        env["OPENAI_BASE_PATH"] = base_path
        env["OPENAI_API_KEY"] = key
    elif has_anthropic(p):
        parsed = urllib.parse.urlparse(anthropic_base(p))
        host = f"{parsed.scheme}://{parsed.netloc}"
        env["GOOSE_PROVIDER"] = "anthropic"
        env["ANTHROPIC_HOST"] = host
        env["ANTHROPIC_API_KEY"] = key
    else:
        raise HydraError(f"Provider '{provider_id}' has no usable endpoint for goose.")
    env["GOOSE_MODEL"] = model
    if opts.bypass:
        env["GOOSE_MODE"] = "auto"
    cmd = ["goose"] + (opts.passthrough if opts.passthrough else ["session"])
    return Plan("goose", cmd, env, provider_id, p, model, [f"goose provider={env['GOOSE_PROVIDER']} model={model}"])


def plan_qwen(
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    write: bool,
) -> Plan:
    if not has_openai(p) and not has_anthropic(p):
        raise HydraError(f"Provider '{provider_id}' has no usable API endpoint for qwen.")
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    _openai_env(env, p, model)
    cmd = ["qwen"]
    if opts.bypass:
        cmd.append("--yolo")
        env["QWEN_CODE_SUPPRESS_YOLO_WARNING"] = "1"
    cmd.extend(opts.passthrough)
    return Plan("qwen", cmd, env, provider_id, p, model, [f"OpenAI endpoint: {openai_base(p)}"])


# ---------------------------------------------------------------------------
# Generic shell / run / env
# ---------------------------------------------------------------------------

def plan_generic(
    client: str,
    p: Dict[str, Any],
    provider_id: str,
    opts: LaunchOptions,
    model: str,
    small: str,
    anthropic_url: Optional[str],
) -> Plan:
    env = _base_env()
    env.update(_common_env(p, provider_id, model, small))
    ctx, out = _model_context(p, model)
    if ctx:
        env["HYDRA_CONTEXT_WINDOW"] = str(ctx)
    if out:
        env["HYDRA_MAX_OUTPUT"] = str(out)
    if has_openai(p):
        _openai_env(env, p, model)
    if anthropic_url:
        _anthropic_env(env, p, anthropic_url, model, small)
    if client == "shell":
        shell = os.environ.get("SHELL") or "/bin/bash"
        cmd = [shell] + opts.passthrough
    else:
        cmd = list(opts.passthrough)
    return Plan(client, cmd, env, provider_id, p, model, [], used_bridge=bool(anthropic_url and not has_anthropic(p)))


def needs_bridge(client: str, p: Dict[str, Any]) -> bool:
    """Claude Code and generic commands need Anthropic; use the bridge if absent."""
    if client not in ("claude", "run", "shell"):
        return False
    return not has_anthropic(p) and has_openai(p)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def resolve_target(cfg: Dict[str, Any], provider_id: Optional[str]) -> Tuple[str, Dict[str, Any]]:
    pid = provider_id or cfg.get("active")
    if not pid:
        providers = cfg.get("providers", {})
        if not providers:
            raise HydraError("No providers configured. Run `hydra init` or `hydra discover --add`.")
        pid = next(iter(providers))
    providers = cfg.get("providers", {})
    if pid not in providers:
        names = ", ".join(providers) or "none"
        raise HydraError(f"Unknown provider '{pid}'. Available: {names}.")
    p = copy.deepcopy(providers[pid])
    p["id"] = pid
    return pid, p


def launch_client(client: str, cfg: Dict[str, Any], opts: LaunchOptions) -> int:
    if client not in CLIENTS and client not in ("run", "shell"):
        raise HydraError(f"Unknown client '{client}'. Available: {', '.join(CLIENTS)}, run, shell.")
    if client == "run" and not opts.passthrough:
        raise HydraError("Usage: hydra run [--provider ID] [--model ID] -- <command> [args...]")

    pid, p = resolve_target(cfg, opts.provider)
    catalog = get_catalog(p)
    p["_catalog"] = catalog
    requested_model = opts.model or p.get("model")
    if not catalog and not requested_model:
        endpoint = openai_base(p) if has_openai(p) else anthropic_base(p)
        raise HydraError(
            f"Provider '{pid}' is unreachable at {endpoint} and has no model saved. "
            f"Start the server, then run `hydra use {pid}` to detect its model."
        )
    try:
        model = resolve_model(p, requested_model, catalog)
    except HydraError:
        model = _resolve_model(p, requested_model)
    if not model:
        raise HydraError(f"Provider '{pid}' has no model set. Run `hydra use {pid}` or pass `--model ID`.")
    p["model"] = model
    small_raw = opts.small or p.get("small_model") or model
    try:
        small = resolve_model(p, small_raw, catalog)
    except HydraError:
        small = str(small_raw)

    binary = None if client in ("run", "shell") else CLIENTS[client]["binary"]
    if client == "shell":
        binary = os.environ.get("SHELL") or "/bin/bash"
    installed_binary: Optional[Path] = None
    if client in CLIENTS:
        installed_binary = find_binary(str(binary))
        if not installed_binary and not opts.dry_run:
            label = CLIENTS[client]["label"]
            manual = manual_install_command(client)
            if opts.no_install or os.environ.get("HYDRA_NO_AUTO_INSTALL"):
                hint = f" Install it with: {manual}" if manual else ""
                raise HydraError(f"{label} is not installed (`{binary}` not found in PATH).{hint}")
            print(f"  → {label} is not installed — installing it now (once, no sudo)…", file=sys.stderr, flush=True)
            installed_binary = install_cli(client, str(binary))
            print(f"  ✓ {label} installed: {installed_binary}", file=sys.stderr, flush=True)

    bridge: Optional[BridgeServer] = None
    transcript: Optional[TranscriptRecorder] = None
    upstream_protocol = protocol_of(p)
    has_upstream_openai = has_openai(p)
    has_upstream_anthropic = has_anthropic(p)
    if not has_upstream_openai and not has_upstream_anthropic:
        raise HydraError(f"Provider '{pid}' has no usable endpoint.")

    # Every client talks to Hydra's local gateway. One place owns model
    # resolution, per-model limits, compaction, and utilization counters.
    gateway_url = "http://127.0.0.1:8787"
    try:
        if not opts.dry_run:
            transcript = TranscriptRecorder()
            bridge = BridgeServer(
                p,
                timeout=float(cfg.get("settings", {}).get("request_timeout_s", 30)) * 30,
                catalog=catalog,
                transcript=transcript,
            ).start()
            gateway_url = bridge.url

        gp = copy.deepcopy(p)
        gp["openai_url"] = gateway_url.rstrip("/") + "/v1"
        gp["anthropic_url"] = gateway_url.rstrip("/")
        gp["protocol"] = "both" if has_upstream_openai else "anthropic"
        gp["_upstream_protocol"] = upstream_protocol
        gp["_catalog"] = catalog
        gp["_gateway_url"] = gateway_url

        write = not opts.dry_run
        if client == "claude":
            plan = plan_claude(gp, pid, opts, model, small, gp["anthropic_url"], write)
        elif client == "pi":
            plan = plan_pi(gp, pid, opts, model, small, write)
        elif client == "omp":
            plan = plan_omp(gp, pid, opts, model, small, write)
        elif client == "opencode":
            plan = plan_opencode(gp, pid, opts, model, small, write)
        elif client == "codex":
            plan = plan_codex(gp, pid, opts, model, small, write)
        elif client == "agy":
            plan = plan_agy(gp, pid, opts, model, small, write)
        elif client == "aider":
            plan = plan_aider(gp, pid, opts, model, small, write)
        elif client == "goose":
            plan = plan_goose(gp, pid, opts, model, small, write)
        elif client == "qwen":
            plan = plan_qwen(gp, pid, opts, model, small, write)
        elif client in ("run", "shell"):
            plan = plan_generic(client, gp, pid, opts, model, small, gp["anthropic_url"] if has_upstream_openai or has_upstream_anthropic else None)
        else:  # pragma: no cover - guarded above
            raise HydraError(f"Unknown client: {client}")

        upstream_desc = openai_base(p) if has_upstream_openai else anthropic_base(p)
        translated_anthropic = (
            client in ("claude", "run", "shell")
            and has_upstream_openai
            and not has_upstream_anthropic
        )
        if translated_anthropic:
            plan.used_bridge = True
            gateway_note = f"Hydra gateway: {gateway_url} -> {upstream_desc} (OpenAI upstream; Anthropic translated) · model switching, limits, compaction, usage"
        else:
            gateway_note = f"Hydra gateway: {gateway_url} -> {upstream_desc} ({upstream_protocol}) · model switching, limits, compaction, usage"
        plan.notes.insert(0, gateway_note)
        plan.env = augment_path(
            plan.env,
            extra=str(installed_binary.parent) if installed_binary else None,
        )

        if opts.dry_run:
            print_dry_run(plan)
            return 0

        if os.environ.get("HYDRA_VERBOSE"):
            for note in plan.notes:
                print(f"  · {note}", file=sys.stderr)
        else:
            ctx, out = _model_context(p, model)
            summary = f"Hydra · {p.get('label', pid)} / {model}"
            if ctx:
                summary += f" · {ctx:,} context"
            if out:
                summary += f" · {out:,} max output"
            print(f"  → {summary}", file=sys.stderr, flush=True)
        env = dict(plan.env)
        if plan.cwd:
            env["PWD"] = plan.cwd
        started_at = time.time()
        if sys.stdin.isatty() and sys.stdout.isatty():
            # Local interactive launches run under a PTY so `hydra remote` can
            # expose the live session to Hydra Android without changing how the
            # agent behaves for the local user.
            agent_label = CLIENTS[client]["label"] if client in CLIENTS else ("Shell" if client == "shell" else "Hydra Run")
            session = PtySession(
                cmd=plan.cmd,
                env=env,
                cwd=plan.cwd or os.getcwd(),
                agent=client,
                agent_label=agent_label,
                transcript=transcript,
            )
            try:
                exit_code = session.run_local()
            except KeyboardInterrupt:
                exit_code = 130
        else:
            try:
                completed = subprocess.run(plan.cmd, env=env, cwd=plan.cwd)
                exit_code = int(completed.returncode or 0)
            except FileNotFoundError as exc:
                raise HydraError(f"Command not found: {plan.cmd[0]}") from exc
            except KeyboardInterrupt:
                exit_code = 130
        if not os.environ.get("HYDRA_NO_RESUME_HINT"):
            resume_command = build_resume_hint(
                client,
                env,
                plan.cwd or os.getcwd(),
                opts,
                pid,
                cfg.get("active"),
                started_at,
            )
            if resume_command:
                print(f"  · Resume this session: {resume_command}", file=sys.stderr, flush=True)
        return exit_code
    finally:
        if bridge is not None:
            bridge.stop()


def _redact_env(env: Dict[str, str]) -> Dict[str, str]:
    secret_words = ("KEY", "TOKEN", "SECRET", "PASSWORD")
    out: Dict[str, str] = {}
    for key, value in env.items():
        if any(word in key.upper() for word in secret_words) and value:
            out[key] = "***"
        else:
            out[key] = value
    return out


def format_env(env: Dict[str, str], keys: Optional[List[str]] = None) -> str:
    interesting = keys or [
        "HYDRA_PROVIDER",
        "HYDRA_MODEL",
        "HYDRA_SMALL_MODEL",
        "HYDRA_CONTEXT_WINDOW",
        "HYDRA_MAX_OUTPUT",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
        "GOOSE_PROVIDER",
        "GOOSE_MODEL",
        "GEMINI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GEMINI_MODEL",
    ]
    lines = []
    for key in interesting:
        if key in env:
            lines.append(f"export {key}={json.dumps(env[key])}")
    return "\n".join(lines)


def shell_env(client: str, cfg: Dict[str, Any], provider_id: Optional[str]) -> Dict[str, str]:
    """Return environment variables for `hydra env` (native routes only)."""
    pid, p = resolve_target(cfg, provider_id)
    catalog = get_catalog(p, timeout=3.0)
    p["_catalog"] = catalog
    try:
        model = resolve_model(p, p.get("model"), catalog)
    except HydraError:
        model = _resolve_model(p, None)
    small = _resolve_small(p, None, model)
    anthropic_url = anthropic_base(p) if has_anthropic(p) else None
    plan = plan_generic("env", p, pid, LaunchOptions(), model, small, anthropic_url)
    return plan.env


def print_dry_run(plan: Plan) -> None:
    print(f"# Hydra dry run: {plan.client}")
    print(f"# provider: {plan.provider_id} ({plan.provider.get('label', plan.provider_id)})")
    print(f"# model: {plan.model}")
    for note in plan.notes:
        print(f"# {note}")
    print(format_env(_redact_env(plan.env)))
    print()
    print("+ " + " ".join(_shell_join(part) for part in plan.cmd))


def _shell_join(value: str) -> str:
    if not value:
        return "''"
    safe = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+=:,./-")
    if all(ch in safe for ch in value):
        return value
    return "'" + value.replace("'", "'\"'\"'") + "'"
