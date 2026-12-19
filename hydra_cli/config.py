"""Configuration, provider helpers, and HTTP utilities for Hydra.

Only the Python standard library is used so Hydra installs anywhere Python 3.9+
is available.
"""
from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CONFIG_VERSION = 1
DEFAULT_SETTINGS = {
    "request_timeout_s": 30,
    "isolate_claude": True,
}


class HydraError(Exception):
    """A clear, user-facing error."""


class ProviderError(HydraError):
    """A provider or endpoint failed."""


def config_dir() -> Path:
    override = os.environ.get("HYDRA_HOME")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "hydra"


def config_path() -> Path:
    override = os.environ.get("HYDRA_CONFIG")
    if override:
        return Path(override).expanduser()
    return config_dir() / "config.json"


def default_config() -> Dict[str, Any]:
    return {
        "version": CONFIG_VERSION,
        "active": None,
        "providers": {},
        "settings": dict(DEFAULT_SETTINGS),
    }


def load_config() -> Dict[str, Any]:
    path = config_path()
    if not path.exists():
        return default_config()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HydraError(f"Config is not valid JSON: {path} ({exc})") from exc
    if not isinstance(data, dict):
        raise HydraError(f"Config must be a JSON object: {path}")
    data.setdefault("version", CONFIG_VERSION)
    data.setdefault("active", None)
    data.setdefault("providers", {})
    if not isinstance(data["providers"], dict):
        raise HydraError(f"'providers' must be an object in {path}")
    settings = data.setdefault("settings", {})
    if not isinstance(settings, dict):
        settings = {}
        data["settings"] = settings
    for key, value in DEFAULT_SETTINGS.items():
        settings.setdefault(key, value)
    return data


def save_config(cfg: Dict[str, Any]) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    os.replace(tmp, path)


def get_provider(cfg: Dict[str, Any], provider_id: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    pid = provider_id or cfg.get("active")
    if not pid:
        raise HydraError(
            "No provider selected. Run `hydra init` or `hydra discover --add`."
        )
    providers = cfg.get("providers", {})
    if pid not in providers:
        names = ", ".join(providers) or "none configured"
        raise HydraError(f"Unknown provider '{pid}'. Available: {names}.")
    return pid, providers[pid]


def active_or_first(cfg: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    active = cfg.get("active")
    providers = cfg.get("providers", {})
    if active and active in providers:
        return active, providers[active]
    if providers:
        first = next(iter(providers))
        return first, providers[first]
    return None


def clean_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def openai_base(p: Dict[str, Any]) -> str:
    explicit = clean_url(p.get("openai_url", ""))
    if explicit:
        return explicit
    raw = clean_url(p.get("url", ""))
    if not raw:
        return ""
    if raw.endswith("/v1"):
        return raw
    if raw.endswith("/v1/chat/completions"):
        return raw[: -len("/chat/completions")]
    if raw.endswith("/v1/messages"):
        return raw[: -len("/messages")]
    return raw + "/v1"


def anthropic_base(p: Dict[str, Any]) -> str:
    explicit = clean_url(p.get("anthropic_url", ""))
    if explicit:
        return explicit
    raw = clean_url(p.get("url", ""))
    if not raw:
        return ""
    for suffix in ("/v1/messages", "/v1/chat/completions", "/v1"):
        if raw.endswith(suffix):
            return raw[: -len(suffix)]
    return raw


def protocol_of(p: Dict[str, Any]) -> str:
    proto = (p.get("protocol") or "openai").lower()
    if proto not in ("openai", "anthropic", "both"):
        return "openai"
    return proto


def has_openai(p: Dict[str, Any]) -> bool:
    return protocol_of(p) in ("openai", "both") and bool(openai_base(p))


def has_anthropic(p: Dict[str, Any]) -> bool:
    return protocol_of(p) in ("anthropic", "both") and bool(anthropic_base(p))


def resolve_key(p: Dict[str, Any]) -> str:
    raw = str(p.get("api_key") or "")
    if raw.startswith("${") and raw.endswith("}"):
        return os.environ.get(raw[2:-1], "")
    if raw.startswith("env:"):
        return os.environ.get(raw[4:], "")
    if raw:
        return raw
    env_name = p.get("api_key_env")
    if env_name:
        return os.environ.get(str(env_name), "")
    return ""


def mask_key(key: str) -> str:
    if not key:
        return "not set"
    if len(key) <= 6:
        return "***"
    return key[:3] + "..." + key[-2:]


def auth_style(p: Dict[str, Any]) -> str:
    style = (p.get("auth") or "").lower()
    if style in ("none", "bearer", "x-api-key"):
        return style
    return "x-api-key" if protocol_of(p) == "anthropic" else "bearer"


def auth_headers(p: Dict[str, Any], protocol: str, extra: bool = True) -> Dict[str, str]:
    """Build headers for an upstream request.

    Missing keys are allowed for keyless local servers. `extra` adds the
    Anthropic version header and Content-Type where useful.
    """
    headers: Dict[str, str] = {}
    if extra:
        headers["Accept"] = "application/json"
    key = resolve_key(p)
    style = auth_style(p)
    if protocol == "anthropic":
        if extra:
            headers["anthropic-version"] = "2023-06-01"
        if key:
            if style == "x-api-key":
                headers["x-api-key"] = key
            else:
                headers["authorization"] = f"Bearer {key}"
        elif style == "none":
            headers["authorization"] = "Bearer local"
    elif protocol == "openai":
        if key:
            if style == "x-api-key":
                headers["x-api-key"] = key
            else:
                headers["authorization"] = f"Bearer {key}"
    if extra:
        headers["Content-Type"] = "application/json"
    return headers


def custom_headers(p: Dict[str, Any]) -> Dict[str, str]:
    raw = p.get("headers") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def http_json(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Any = None,
    timeout: float = 10.0,
) -> Tuple[int, Any, str]:
    """Return (status, parsed_json_or_none, raw_text_or_error)."""
    data = None
    req_headers = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            raw = ""
        return exc.code, None, raw or str(exc)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return 0, None, str(reason)
    try:
        parsed = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        parsed = None
    return status, parsed, raw


def _int_value(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _model_limits(row: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    containers = [row]
    for key in ("meta", "metadata", "details", "limits"):
        value = row.get(key)
        if isinstance(value, dict):
            containers.append(value)

    ctx_keys = (
        "context_window",
        "context_length",
        "max_context_tokens",
        "max_model_len",
        "n_ctx",
        "contextWindow",
        "context",
    )
    out_keys = (
        "max_output_tokens",
        "max_tokens",
        "maxOutputTokens",
        "max_completion_tokens",
        "max_output",
        "n_predict",
    )
    ctx = None
    out = None
    for container in containers:
        for key in ctx_keys:
            candidate = _int_value(container.get(key))
            if candidate and (ctx is None or candidate > ctx):
                ctx = candidate
        for key in out_keys:
            candidate = _int_value(container.get(key))
            if candidate and (out is None or candidate > out):
                out = candidate
    return ctx, out


def parse_models(payload: Any) -> List[Dict[str, Any]]:
    """Parse OpenAI, Anthropic, Ollama, or generic model-list payloads."""
    if not isinstance(payload, dict):
        return []
    rows: Any = payload.get("data")
    if rows is None:
        rows = payload.get("models")
    if isinstance(rows, dict):
        rows = [dict(v or {}, id=k) if isinstance(v, dict) else {"id": k} for k, v in rows.items()]
    if not isinstance(rows, list):
        return []
    models: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        if isinstance(row, str):
            row = {"id": row}
        if not isinstance(row, dict):
            continue
        mid = row.get("id") or row.get("model") or row.get("name") or row.get("model_name")
        if not mid:
            continue
        mid = str(mid)
        if mid in seen:
            continue
        seen.add(mid)
        ctx, out = _model_limits(row)
        models.append({"id": mid, "context": ctx, "max_output": out})
    return models


def models_url(p: Dict[str, Any]) -> str:
    if has_openai(p):
        return openai_base(p) + "/models"
    if has_anthropic(p):
        return anthropic_base(p) + "/v1/models"
    return ""


def fetch_models(p: Dict[str, Any], timeout: float = 6.0) -> List[Dict[str, Any]]:
    """Ask the provider which models it serves. Raises ProviderError."""
    errors: List[str] = []
    url = models_url(p)
    if url:
        headers = auth_headers(p, "openai" if has_openai(p) else "anthropic")
        headers.pop("Content-Type", None)
        headers.update(custom_headers(p))
        status, data, raw = http_json(url, headers=headers, timeout=timeout)
        if status == 200 and data is not None:
            models = parse_models(data)
            if models:
                return models
            # A valid empty list is still a valid answer.
            return []
        errors.append(f"GET {url} -> {status or 'unreachable'}" + (f" ({raw[:120]})" if raw and status else ""))

    # Ollama native fallback (works even when the OpenAI route is disabled).
    if protocol_of(p) in ("openai", "both") and clean_url(p.get("url", "")):
        root = anthropic_base(p) if not p.get("openai_url") else clean_url(p["url"])
        tags_url = root.rstrip("/") + "/api/tags"
        if tags_url != url:
            status, data, raw = http_json(tags_url, headers=custom_headers(p), timeout=timeout)
            if status == 200 and data is not None:
                models = parse_models(data)
                if models:
                    return models
            errors.append(f"GET {tags_url} -> {status or 'unreachable'}")

    raise ProviderError("; ".join(errors) or "No model endpoint configured")


def find_model_info(models: List[Dict[str, Any]], model_id: str) -> Dict[str, Any]:
    exact = [m for m in models if m["id"] == model_id]
    if exact:
        return exact[0]
    tail = model_id.split("/")[-1]
    for m in models:
        if m["id"].split("/")[-1] == tail:
            return m
    if len(models) == 1:
        return models[0]
    return {}
