"""Dynamic model catalog, limits, caching, and model-name resolution.

Hydra must adapt to whatever a provider serves. This module discovers every
model and its per-model limits, keeps a cache so offline launches still work,
and resolves model names from different clients (full ids, provider-prefixed
ids, short names, and common aliases) to one canonical upstream model id.
"""
from __future__ import annotations

import copy
import json
import os
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import HydraError, clean_url, config_dir, fetch_models, openai_base, anthropic_base

DEFAULT_CONTEXT = 131072
DEFAULT_MAX_OUTPUT = 8192
CACHE_TTL_S = 300


class UnknownModelError(HydraError):
    """The requested model cannot be mapped to a provider model."""


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace("_", "")
        if text.isdigit() and int(text) > 0:
            return int(text)
    return None


def _entry(mid: str, context: Any = None, max_output: Any = None) -> Dict[str, Any]:
    return {
        "id": str(mid),
        "context": _positive_int(context) or 0,
        "max_output": _positive_int(max_output) or 0,
    }


def _merge_overrides(p: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Read explicit per-model overrides from the provider config.

    Accepted forms:
      "models": {"id": {"context": 128000, "max_output": 8192}}
      "models": [{"id": "id", "context_window": ..., "max_tokens": ...}]
      "model": "id", "small_model": "id"
    """
    out: Dict[str, Dict[str, Any]] = {}
    raw = p.get("models")
    if isinstance(raw, dict):
        for mid, spec in raw.items():
            if not mid:
                continue
            if isinstance(spec, dict):
                out[str(mid)] = {
                    "context": _positive_int(spec.get("context") or spec.get("context_window") or spec.get("contextWindow")),
                    "max_output": _positive_int(spec.get("max_output") or spec.get("max_output_tokens") or spec.get("max_tokens") or spec.get("maxTokens")),
                }
            else:
                out[str(mid)] = {"context": None, "max_output": None}
    elif isinstance(raw, list):
        for row in raw:
            if isinstance(row, str):
                out[row] = {"context": None, "max_output": None}
            elif isinstance(row, dict):
                mid = row.get("id") or row.get("model") or row.get("name")
                if mid:
                    out[str(mid)] = {
                        "context": _positive_int(row.get("context") or row.get("context_window") or row.get("context_length") or row.get("contextWindow")),
                        "max_output": _positive_int(row.get("max_output") or row.get("max_output_tokens") or row.get("max_tokens") or row.get("maxTokens")),
                    }
    return out


def _cache_path(provider_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in (provider_id or "provider"))
    return config_dir() / "catalogs" / f"{safe}.json"


def _provider_fingerprint(p: Dict[str, Any]) -> str:
    return openai_base(p) or anthropic_base(p) or clean_url(str(p.get("url") or ""))


def load_cached_catalog(provider_id: str, p: Dict[str, Any]) -> List[Dict[str, Any]]:
    path = _cache_path(provider_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, dict) or data.get("url") != _provider_fingerprint(p):
        return []
    rows = data.get("models")
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, Any]] = []
    for row in rows:
        if isinstance(row, dict) and row.get("id"):
            out.append(_entry(row["id"], row.get("context"), row.get("max_output")))
    return out


def save_cached_catalog(provider_id: str, p: Dict[str, Any], models: List[Dict[str, Any]]) -> None:
    path = _cache_path(provider_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        payload = {
            "provider": provider_id,
            "url": _provider_fingerprint(p),
            "updated_at": int(time.time()),
            "models": models,
        }
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError:
        pass


def _normalise_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        mid = row.get("id")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        out.append(_entry(str(mid), row.get("context"), row.get("max_output")))
    return out


def get_catalog(
    p: Dict[str, Any],
    timeout: float = 4.0,
    refresh: bool = True,
) -> List[Dict[str, Any]]:
    """Return every model this provider serves with context/output limits.

    Uses a live /v1/models probe, then a saved cache, then the provider config.
    The single-model case inherits provider-level limits; multi-model providers
    use per-model limits or explicit per-model overrides. Unknown limits fall
    back to safe defaults instead of guessing another model's window.
    """
    if isinstance(p.get("_catalog"), list):
        return _normalise_rows(copy.deepcopy(p["_catalog"]))

    provider_id = str(p.get("id") or p.get("label") or "provider")
    pd_ctx = _positive_int(p.get("context_window"))
    pd_out = _positive_int(p.get("max_output"))
    overrides = _merge_overrides(p)

    rows: List[Dict[str, Any]] = []
    live = False
    if refresh:
        try:
            rows = _normalise_rows(fetch_models(p, timeout=timeout))
            live = True
        except Exception:
            rows = []
    if not rows:
        rows = _normalise_rows(load_cached_catalog(provider_id, p))
    if not rows:
        rows = []

    by_id: Dict[str, Dict[str, Any]] = {row["id"]: row for row in rows}

    # Add configured model ids and explicit overrides.
    for mid in list(overrides) + [p.get("model"), p.get("small_model")]:
        if mid and str(mid) not in by_id:
            by_id[str(mid)] = _entry(str(mid))

    # Apply explicit per-model overrides.
    for mid, spec in overrides.items():
        if mid in by_id:
            if spec.get("context"):
                by_id[mid]["context"] = int(spec["context"])
            if spec.get("max_output"):
                by_id[mid]["max_output"] = int(spec["max_output"])

    # Fill limits from provider settings only where they are actually relevant.
    single = len(by_id) == 1
    configured_model = str(p.get("model") or "")
    default_ctx = _positive_int(p.get("default_context_window")) or DEFAULT_CONTEXT
    default_out = _positive_int(p.get("default_max_output")) or DEFAULT_MAX_OUTPUT
    for mid, row in by_id.items():
        if not row.get("context"):
            if single and pd_ctx:
                row["context"] = pd_ctx
            elif mid == configured_model and pd_ctx:
                row["context"] = pd_ctx
            else:
                row["context"] = default_ctx
        if not row.get("max_output"):
            if single and pd_out:
                row["max_output"] = pd_out
            elif mid == configured_model and pd_out:
                row["max_output"] = pd_out
            else:
                row["max_output"] = default_out
        # Output cannot exceed context.
        if row["max_output"] >= row["context"]:
            row["max_output"] = max(1, min(DEFAULT_MAX_OUTPUT, row["context"] // 2))

    # Preserve configured model first? Keep provider order but make sure the
    # configured model exists. Catalog order is used only for display/fallback.
    result = list(by_id.values())
    if live and result:
        save_cached_catalog(provider_id, p, result)
    return result


def _find(catalog: List[Dict[str, Any]], model_id: str) -> Optional[Dict[str, Any]]:
    if not model_id:
        return None
    exact = [m for m in catalog if m["id"] == model_id]
    if exact:
        return exact[0]
    low = model_id.lower()
    for m in catalog:
        if m["id"].lower() == low:
            return m
    tail = model_id.split("/")[-1].lower()
    matches = [m for m in catalog if m["id"].split("/")[-1].lower() == tail]
    if len(matches) == 1:
        return matches[0]
    # Strip a common ":thinking" suffix used by pi and similar clients.
    if ":" in tail:
        base = tail.rsplit(":", 1)[0]
        matches = [m for m in catalog if m["id"].split("/")[-1].lower() == base]
        if len(matches) == 1:
            return matches[0]
    return None


def limits_for(
    p: Dict[str, Any],
    model: str,
    catalog: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[int, int]:
    rows = catalog if catalog is not None else get_catalog(p, timeout=2.0, refresh=False)
    entry = _find(rows, model)
    ctx = _positive_int(entry.get("context")) if entry else None
    out = _positive_int(entry.get("max_output")) if entry else None
    ctx = ctx or _positive_int(p.get("context_window")) or DEFAULT_CONTEXT
    out = out or _positive_int(p.get("max_output")) or DEFAULT_MAX_OUTPUT
    if out >= ctx:
        out = max(1, min(DEFAULT_MAX_OUTPUT, ctx // 2))
    return ctx, out


def model_entry(
    p: Dict[str, Any],
    model: str,
    catalog: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    rows = catalog if catalog is not None else get_catalog(p, timeout=2.0, refresh=False)
    entry = _find(rows, model)
    ctx, out = limits_for(p, model, rows)
    return {"id": entry["id"] if entry else model, "context": ctx, "max_output": out}


def resolve_model(
    p: Dict[str, Any],
    requested: Any,
    catalog: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Resolve a client-requested model name to a canonical upstream id."""
    rows = catalog if catalog is not None else get_catalog(p, timeout=2.0, refresh=False)
    default_model = str(p.get("model") or (rows[0]["id"] if rows else "") or "")
    small_model = str(p.get("small_model") or default_model)
    raw = str(requested or "").strip()

    if not raw:
        if default_model:
            return default_model
        raise UnknownModelError(
            f"Provider '{p.get('id') or p.get('label') or '?'}' has no model set "
            "and its model list is empty. Check that the endpoint is running, then run `hydra use <provider>`."
        )
    if not rows:
        return raw

    match = _find(rows, raw)
    if match:
        return match["id"]

    # Strip a client-side provider prefix such as hydra-mock/ or hydra/.
    if "/" in raw:
        head, tail = raw.split("/", 1)
        names = {str(p.get("id") or ""), str(p.get("label") or "")}
        if head.lower() in {n.lower().replace(" ", "-") for n in names if n} or head.lower().startswith("hydra"):
            match = _find(rows, tail)
            if match:
                return match["id"]

    alias = raw.lower().split(":", 1)[0]
    if alias in ("default", "auto", "base", "main"):
        if default_model:
            return default_model
    if alias in ("small", "fast", "haiku", "mini", "light", "subagent"):
        if small_model:
            return small_model
    if alias in ("sonnet", "opus", "large", "big", "smart", "reasoning"):
        if default_model:
            return default_model

    # A one-model provider must accept the many made-up cloud names clients send.
    if len(rows) == 1:
        return rows[0]["id"]

    if p.get("allow_any_model") is True:
        return raw

    names = ", ".join(m["id"] for m in rows[:12])
    more = "" if len(rows) <= 12 else f" (+{len(rows) - 12} more)"
    raise UnknownModelError(
        f"Unknown model '{raw}' for provider '{p.get('id') or p.get('label') or '?'}'. "
        f"Available: {names}{more}. Use `/model` in the CLI or `hydra model <id>`."
    )
