"""Provider tests, doctor checks, and status probes."""
from __future__ import annotations

import platform
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .clients import CLIENTS, _model_context, _resolve_model, resolve_target
from .config import (
    HydraError,
    ProviderError,
    anthropic_base,
    auth_headers,
    config_path,
    custom_headers,
    fetch_models,
    find_model_info,
    has_anthropic,
    has_openai,
    http_json,
    mask_key,
    openai_base,
    protocol_of,
    resolve_key,
)
from . import ui


def _extract_text(protocol: str, data: Any) -> Tuple[str, Dict[str, Any]]:
    if not isinstance(data, dict):
        return "", {}
    if protocol == "anthropic":
        if data.get("type") == "error":
            err = data.get("error") or {}
            raise ProviderError(str(err.get("message") if isinstance(err, dict) else err))
        texts = []
        for block in data.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
        return "\n".join(texts), data
    if data.get("error"):
        err = data["error"]
        raise ProviderError(str(err.get("message") if isinstance(err, dict) else err))
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict)), data
        return (content or ""), data
    return "", data


def chat_probe(p: Dict[str, Any], model: str, timeout: float = 90.0) -> Dict[str, Any]:
    """Send one tiny chat completion. Raises ProviderError on failure."""
    protocol = "anthropic" if has_anthropic(p) else "openai"
    if protocol == "anthropic":
        url = anthropic_base(p) + "/v1/messages"
        payload = {
            "model": model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "Reply with exactly: HYDRA_OK"}],
        }
    else:
        if not has_openai(p):
            raise ProviderError("Provider has no usable OpenAI or Anthropic endpoint.")
        url = openai_base(p) + "/chat/completions"
        payload = {
            "model": model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "Reply with exactly: HYDRA_OK"}],
        }
    headers = auth_headers(p, protocol)
    headers.update(custom_headers(p))
    started = time.time()
    status, data, raw = http_json(url, method="POST", headers=headers, body=payload, timeout=timeout)
    elapsed = time.time() - started
    if status != 200 or data is None:
        detail = raw[:300].strip() if raw else "no response"
        raise ProviderError(f"POST {url} -> HTTP {status or 'unreachable'}: {detail}")
    text, meta = _extract_text(protocol, data)
    return {"protocol": protocol, "url": url, "text": text.strip(), "elapsed": elapsed, "raw": meta}


def tool_probe(p: Dict[str, Any], model: str, timeout: float = 90.0) -> Dict[str, Any]:
    """Ask the model to call a trivial echo tool."""
    protocol = "anthropic" if has_anthropic(p) else "openai"
    prompt = "Call the echo tool with t=hi. Do not answer in prose."
    started = time.time()
    if protocol == "anthropic":
        url = anthropic_base(p) + "/v1/messages"
        payload = {
            "model": model,
            "max_tokens": 256,
            "tools": [
                {
                    "name": "echo",
                    "description": "Echo text back",
                    "input_schema": {
                        "type": "object",
                        "properties": {"t": {"type": "string"}},
                        "required": ["t"],
                    },
                }
            ],
            "messages": [{"role": "user", "content": prompt}],
        }
        headers = auth_headers(p, "anthropic")
        headers.update(custom_headers(p))
        status, data, raw = http_json(url, method="POST", headers=headers, body=payload, timeout=timeout)
        elapsed = time.time() - started
        if status != 200 or not isinstance(data, dict):
            raise ProviderError(f"POST {url} -> HTTP {status or 'unreachable'}: {(raw or 'no response')[:300]}")
        if data.get("type") == "error":
            err = data.get("error") or {}
            raise ProviderError(str(err.get("message") if isinstance(err, dict) else err))
        calls = [b for b in data.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use"]
        return {"protocol": protocol, "url": url, "elapsed": elapsed, "ok": bool(calls), "calls": calls}
    if not has_openai(p):
        raise ProviderError("Provider has no usable endpoint.")
    url = openai_base(p) + "/chat/completions"
    payload = {
        "model": model,
        "max_tokens": 256,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "echo",
                    "description": "Echo text back",
                    "parameters": {
                        "type": "object",
                        "properties": {"t": {"type": "string"}},
                        "required": ["t"],
                    },
                },
            }
        ],
        "tool_choice": "auto",
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = auth_headers(p, "openai")
    headers.update(custom_headers(p))
    status, data, raw = http_json(url, method="POST", headers=headers, body=payload, timeout=timeout)
    elapsed = time.time() - started
    if status != 200 or not isinstance(data, dict):
        raise ProviderError(f"POST {url} -> HTTP {status or 'unreachable'}: {(raw or 'no response')[:300]}")
    if data.get("error"):
        raise ProviderError(str(data["error"].get("message") if isinstance(data["error"], dict) else data["error"]))
    choices = data.get("choices") or []
    calls: List[Any] = []
    if choices and isinstance(choices[0], dict):
        calls = (choices[0].get("message") or {}).get("tool_calls") or []
    return {"protocol": protocol, "url": url, "elapsed": elapsed, "ok": bool(calls), "calls": calls}


def provider_summary(p: Dict[str, Any], model: str) -> Dict[str, Any]:
    ctx, out = _model_context(p, model)
    return {"model": model, "context": ctx, "max_output": out}


def run_test(cfg: Dict[str, Any], provider_id: Optional[str] = None, tools: bool = False) -> int:
    pid, p = resolve_target(cfg, provider_id)
    model = _resolve_model(p, None)
    ui.heading(f"Testing {p.get('label', pid)}")
    ui.info(f"provider: {pid}")
    ui.info(f"protocol: {protocol_of(p)}")
    ui.info(f"endpoint: {openai_base(p) if has_openai(p) else anthropic_base(p)}")
    ui.info(f"model:    {model}")
    key = resolve_key(p)
    ui.info(f"api key:  {mask_key(key) if key else 'not set (keyless)'}")
    failures = 0

    try:
        models = fetch_models(p, timeout=10)
        ui.ok(f"model list reachable ({len(models)} model{'s' if len(models) != 1 else ''})")
        if model and models and not find_model_info(models, model):
            ui.warn(f"model '{model}' is not in the endpoint's model list")
    except ProviderError as exc:
        failures += 1
        ui.fail(f"model list: {exc}")

    try:
        result = chat_probe(p, model, timeout=90)
        reply = result["text"].replace("\n", " ")[:100]
        ui.ok(f"chat completion in {result['elapsed']:.2f}s" + (f" — {reply}" if reply else ""))
    except ProviderError as exc:
        failures += 1
        ui.fail(f"chat: {exc}")

    if tools:
        try:
            result = tool_probe(p, model, timeout=90)
            if result["ok"]:
                ui.ok(f"tool call emitted in {result['elapsed']:.2f}s")
            else:
                failures += 1
                ui.fail("tool probe: model replied but did not emit a tool call")
        except ProviderError as exc:
            failures += 1
            ui.fail(f"tools: {exc}")

    if failures:
        print()
        ui.fail(f"{failures} check{'s' if failures != 1 else ''} failed")
        return 1
    print()
    ui.ok("provider is ready")
    return 0


def run_doctor(cfg: Dict[str, Any], provider_id: Optional[str] = None, full: bool = False) -> int:
    failures = 0
    warnings = 0
    ui.heading("Hydra doctor")
    print()

    py_ok = sys.version_info >= (3, 9)
    if py_ok:
        ui.ok(f"Python {platform.python_version()}")
    else:
        failures += 1
        ui.fail(f"Python {platform.python_version()} is too old (need 3.9+)")

    cfg_file = config_path()
    if cfg_file.exists():
        ui.ok(f"config: {cfg_file}")
    else:
        warnings += 1
        ui.warn(f"config not created yet: {cfg_file} — run `hydra init`")

    providers = cfg.get("providers", {})
    active = cfg.get("active")
    if active and active in providers:
        ui.ok(f"active provider: {active}")
    elif providers:
        warnings += 1
        ui.warn("providers exist but none is active — run `hydra use <provider>`")
    else:
        warnings += 1
        ui.warn("no providers configured — run `hydra discover --add` or `hydra add <name> --url ...`")

    print()
    ui.heading("Client CLIs")
    installed = []
    for name, meta in CLIENTS.items():
        if ui.which(meta["binary"]):
            installed.append(name)
            ui.ok(f"{meta['label']:<12} {meta['binary']}")
        else:
            print(f"  {ui.dim('–')} {meta['label']:<12} {ui.dim('not installed (auto-installs on launch)')}")
    if not installed:
        warnings += 1
        ui.warn("no agent CLI installed yet — run `hydra claude` (or another agent) to install one automatically")

    pid: Optional[str] = provider_id
    p: Optional[Dict[str, Any]] = None
    if pid is None and active in providers:
        pid = active
    elif pid is None and providers:
        pid = next(iter(providers))
    if pid and pid in providers:
        p = providers[pid]
        print()
        ui.heading(f"Provider: {pid}")
        model = p.get("model") or ""
        ui.info(f"protocol: {protocol_of(p)} | model: {model or '<not set>'} | auth: {mask_key(resolve_key(p)) if resolve_key(p) else 'keyless'}")
        try:
            models = fetch_models(p, timeout=6)
            ui.ok(f"endpoint reachable — {len(models)} model{'s' if len(models) != 1 else ''}")
            if model and models and not find_model_info(models, model):
                warnings += 1
                ui.warn(f"configured model '{model}' is not listed by the endpoint")
            if not model and models:
                warnings += 1
                ui.warn(f"no model selected — run `hydra use {pid}` to detect and save `{models[0]['id']}`")
        except ProviderError as exc:
            failures += 1
            ui.fail(str(exc))
        if full and model:
            try:
                result = chat_probe(p, model, timeout=90)
                ui.ok(f"chat completion in {result['elapsed']:.2f}s")
            except ProviderError as exc:
                failures += 1
                ui.fail(f"chat: {exc}")
            try:
                result = tool_probe(p, model, timeout=90)
                if result["ok"]:
                    ui.ok("tool calling works")
                else:
                    warnings += 1
                    ui.warn("tool probe got a reply but no tool call")
            except ProviderError as exc:
                warnings += 1
                ui.warn(f"tool probe: {exc}")
    elif provider_id:
        failures += 1
        ui.fail(f"unknown provider: {provider_id}")

    print()
    if failures:
        ui.fail(f"doctor found {failures} problem{'s' if failures != 1 else ''}" + (f" and {warnings} warning{'s' if warnings != 1 else ''}" if warnings else ""))
        return 1
    if warnings:
        ui.warn(f"doctor finished with {warnings} warning{'s' if warnings != 1 else ''}")
    else:
        ui.ok("all checks passed")
    return 0
