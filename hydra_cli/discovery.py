"""Discover local LLM servers on common ports and add them as providers."""
from __future__ import annotations

import concurrent.futures
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .config import (
    HydraError,
    ProviderError,
    anthropic_base,
    clean_url,
    fetch_models,
    has_anthropic,
    has_openai,
    openai_base,
    parse_models,
    protocol_of,
    resolve_key,
    auth_headers,
    http_json,
    custom_headers,
)

# (port, label, slug, protocol, context_hint, max_output_hint, priority)
# `protocol` is what the server reliably speaks. "openai" servers still work
# with Claude Code through Hydra's adaptive gateway.
CATALOG: List[Dict[str, Any]] = [
    {
        "port": 8731,
        "label": "Crucible bridge",
        "slug": "crucible",
        "protocol": "both",
        "context": 524288,
        "max_output": 32000,
        "priority": 0,
    },
    {
        "port": 8745,
        "label": "Crucible engine",
        "slug": "crucible-engine",
        "protocol": "openai",
        "context": 524288,
        "max_output": 32000,
        "priority": 12,
        "auth_required_hint": True,
    },
    {
        "port": 11434,
        "label": "Ollama",
        "slug": "ollama",
        "protocol": "openai",
        "context": None,
        "max_output": None,
        "priority": 1,
    },
    {
        "port": 8003,
        "label": "llama.cpp",
        "slug": "llamacpp",
        "protocol": "both",
        "context": None,
        "max_output": None,
        "priority": 2,
    },
    {
        "port": 8080,
        "label": "Local OpenAI server",
        "slug": "local-8080",
        "protocol": "openai",
        "context": None,
        "max_output": None,
        "priority": 10,
    },
    {
        "port": 8002,
        "label": "llama.cpp / proxy",
        "slug": "llamacpp-8002",
        "protocol": "both",
        "context": None,
        "max_output": None,
        "priority": 11,
    },
    {
        "port": 1234,
        "label": "LM Studio",
        "slug": "lmstudio",
        "protocol": "openai",
        "context": None,
        "max_output": None,
        "priority": 3,
    },
    {
        "port": 8000,
        "label": "vLLM / compatible server",
        "slug": "vllm",
        "protocol": "openai",
        "context": None,
        "max_output": None,
        "priority": 4,
    },
    {
        "port": 4000,
        "label": "LiteLLM",
        "slug": "litellm",
        "protocol": "both",
        "context": None,
        "max_output": None,
        "priority": 5,
    },
    {
        "port": 1337,
        "label": "Jan",
        "slug": "jan",
        "protocol": "openai",
        "context": None,
        "max_output": None,
        "priority": 7,
    },
    {
        "port": 5000,
        "label": "Text generation server",
        "slug": "textgen",
        "protocol": "openai",
        "context": None,
        "max_output": None,
        "priority": 8,
    },
    {
        "port": 5001,
        "label": "KoboldCpp",
        "slug": "koboldcpp",
        "protocol": "openai",
        "context": None,
        "max_output": None,
        "priority": 9,
    },
]

# Named presets accepted by `hydra add <preset>`.
PRESETS: Dict[str, Dict[str, Any]] = {
    "crucible": {
        "label": "Crucible",
        "url": "http://127.0.0.1:8731",
        "protocol": "both",
        "context_window": 524288,
        "max_output": 32000,
        "auth": "none",
    },
    "ollama": {
        "label": "Ollama",
        "url": "http://127.0.0.1:11434",
        "protocol": "openai",
        "auth": "none",
    },
    "llamacpp": {
        "label": "llama.cpp",
        "url": "http://127.0.0.1:8080",
        "protocol": "both",
        "auth": "none",
    },
    "lmstudio": {
        "label": "LM Studio",
        "url": "http://127.0.0.1:1234",
        "protocol": "openai",
        "auth": "none",
    },
    "vllm": {
        "label": "vLLM",
        "url": "http://127.0.0.1:8000",
        "protocol": "openai",
    },
    "litellm": {
        "label": "LiteLLM",
        "url": "http://127.0.0.1:4000",
        "protocol": "both",
    },
    "openrouter": {
        "label": "OpenRouter",
        "url": "https://openrouter.ai/api/v1",
        "protocol": "openai",
        "api_key_env": "OPENROUTER_API_KEY",
    },
    "openai": {
        "label": "OpenAI",
        "url": "https://api.openai.com/v1",
        "protocol": "both",
        "api_key_env": "OPENAI_API_KEY",
        "auth": "bearer",
    },
    "anthropic": {
        "label": "Anthropic",
        "url": "https://api.anthropic.com",
        "protocol": "anthropic",
        "api_key_env": "ANTHROPIC_API_KEY",
        "auth": "x-api-key",
    },
}


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "provider"


def _probe_one(entry: Dict[str, Any], host: str, timeout: float) -> Dict[str, Any]:
    port = entry["port"]
    base = clean_url(f"http://{host}:{port}")
    result: Dict[str, Any] = {
        "id": entry["slug"],
        "label": entry["label"],
        "port": port,
        "url": base,
        "protocol": entry["protocol"],
        "context_window": entry.get("context"),
        "max_output": entry.get("max_output"),
        "priority": entry.get("priority", 50),
        "models": [],
        "status": "unreachable",
        "error": "",
        "auth_required": False,
    }
    url = base + "/v1/models"
    status, data, raw = http_json(url, timeout=timeout)
    if status == 200 and data is not None:
        models = parse_models(data)
        if models:
            result.update(status="ok", models=models)
            return result
        result.update(status="empty", error="endpoint answered but lists no models")
        return result
    if status in (401, 403):
        result.update(status="auth", auth_required=True, error=f"HTTP {status} (API key required)")
        return result

    # Ollama native tag listing (works even if /v1/models is disabled).
    if port == 11434:
        tag_status, tag_data, _ = http_json(base + "/api/tags", timeout=timeout)
        if tag_status == 200 and tag_data is not None:
            models = parse_models(tag_data)
            if models:
                result.update(status="ok", models=models)
                return result

    if status == 0:
        result["error"] = "no service on this port"
    else:
        result["error"] = f"/v1/models returned HTTP {status}"
    return result


def discover(
    host: str = "127.0.0.1",
    timeout: float = 1.5,
    extra_urls: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Probe common local ports in parallel and return reachable servers."""
    entries = list(CATALOG)
    known_ports = {e["port"] for e in entries}
    for extra in extra_urls or []:
        clean = clean_url(extra)
        if not clean:
            continue
        try:
            parsed = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(clean)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except Exception:
            continue
        if port in known_ports and host in ("127.0.0.1", "localhost"):
            continue
        entries.append(
            {
                "port": port,
                "label": parsed.hostname or clean,
                "slug": slugify(parsed.hostname or f"custom-{port}"),
                "protocol": "openai",
                "context": None,
                "max_output": None,
                "priority": 20,
            }
        )

    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(entries) or 1)) as pool:
        futures = [pool.submit(_probe_one, e, host, timeout) for e in entries]
        for future in concurrent.futures.as_completed(futures):
            try:
                results.append(future.result())
            except Exception:
                pass
    results.sort(key=lambda r: (r["priority"], r["port"]))
    return results


def detected_to_provider(result: Dict[str, Any]) -> Dict[str, Any]:
    """Convert one discovery result into a saved provider entry."""
    models = result.get("models") or []
    first = models[0] if models else {}
    provider: Dict[str, Any] = {
        "label": result["label"],
        "url": result["url"],
        "protocol": result["protocol"],
        "model": first.get("id", ""),
        "auth": "none" if not result.get("auth_required") else "bearer",
    }
    ctx = first.get("context") or result.get("context_window")
    out = first.get("max_output") or result.get("max_output")
    if ctx:
        provider["context_window"] = int(ctx)
    if out:
        provider["max_output"] = int(out)
    if result.get("auth_required"):
        provider["api_key_env"] = "HYDRA_API_KEY"
    return provider


def add_discovered(cfg: Dict[str, Any], results: List[Dict[str, Any]]) -> List[str]:
    """Add every reachable, keyless-by-default endpoint. Returns added ids."""
    added: List[str] = []
    providers = cfg.setdefault("providers", {})
    for result in results:
        if result.get("status") != "ok":
            continue
        pid = result["id"]
        if pid in providers:
            continue
        providers[pid] = detected_to_provider(result)
        added.append(pid)
    if cfg.get("active") is None:
        # Prefer a provider that needs no key, then discovery priority.
        for result in results:
            if result.get("status") == "ok" and result["id"] in added:
                cfg["active"] = result["id"]
                break
    return added
