"""Hydra's unified local gateway.

The gateway sits in front of any OpenAI- or Anthropic-compatible provider and
adds the same capabilities for every CLI:

* dynamic model resolution and switching (``/model``) from a live catalog
* per-model context/output limits and safe output-token clamping
* automatic conversation compaction when a request would overflow the model
* native protocol passthrough when supported, and translation between
  Anthropic, OpenAI Chat, OpenAI Responses, and Gemini APIs when it is not
* freeform/custom tool translation (for example Codex ``apply_patch``)
* server-side web-search emulation for Claude Code and Codex
* persistent utilization counters exposed at /stats, /usage, and ``hydra usage``
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .catalog import (
    DEFAULT_CONTEXT,
    DEFAULT_MAX_OUTPUT,
    UnknownModelError,
    get_catalog,
    limits_for,
    resolve_model,
)
from .config import (
    HydraError,
    ProviderError,
    anthropic_base,
    auth_headers,
    custom_headers,
    fetch_models,
    has_anthropic,
    has_openai,
    openai_base,
    resolve_key,
)
from . import web_search as websearch
from .transcript import CaptureWriter, TranscriptRecorder
from .usage import UsageTracker
from .gemini import (
    OpenAISSEToGeminiSink,
    emit_gemini_as_stream,
    gemini_to_openai_request,
    openai_to_gemini_response,
    stream_openai_to_gemini,
)
from .translate import (
    _emit_openai_chunk,
    anthropic_to_openai_response as anthropic_payload_to_openai,
    anthropic_to_responses_response,
    emit_responses_as_stream,
    openai_chat_to_responses_response,
    openai_to_anthropic_request as openai_body_to_anthropic,
    responses_custom_tool_names,
    responses_to_openai_chat,
    stream_anthropic_to_openai,
    stream_anthropic_to_responses,
)


def _error_message_from_bytes(raw: bytes, code: int) -> str:
    text = raw.decode("utf-8", "replace").strip() if raw else ""
    if not text:
        return f"Upstream returned HTTP {code}"
    try:
        parsed = json.loads(text)
        err = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if isinstance(err, str) and err:
            return err
    except Exception:
        pass
    return text


def _emit_openai_sse_error(wfile: Any, message: str) -> None:
    _emit_openai_chunk(wfile, {"error": {"message": message, "type": "upstream_error"}})


STOP_REASON_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "end_turn",
    None: "end_turn",
}

COMPACT_SYSTEM_PROMPT = (
    "You compact conversation history for a coding agent. Write a concise but "
    "complete summary of the earlier conversation. Preserve: the user's goals and "
    "constraints, decisions, file paths, commands and their results, code changes, "
    "errors, open questions, and unfinished tasks. Do not address the user. Do not "
    "invent details. Output only the summary."
)
COMPACT_MARKER = "[Hydra compacted conversation summary]"


# ---------------------------------------------------------------------------
# Protocol conversion helpers (also covered by the public test suite)
# ---------------------------------------------------------------------------

def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_as_text(v) for v in value)
    if isinstance(value, dict):
        if value.get("type") == "text":
            return str(value.get("text") or "")
        if "text" in value:
            return str(value.get("text") or "")
    return ""


def _flatten_content(value: Any) -> str:
    """Flatten content parts into readable text for summaries."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: List[str] = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                ptype = part.get("type")
                if ptype in ("text", "input_text", "output_text"):
                    parts.append(str(part.get("text") or ""))
                elif ptype in ("image", "image_url", "input_image"):
                    parts.append("[image]")
                elif ptype == "tool_use":
                    parts.append(f"[tool call {part.get('name')}: {json.dumps(part.get('input') or {}, ensure_ascii=False)}]")
                elif ptype == "tool_result":
                    parts.append(f"[tool result {part.get('tool_use_id')}: {_flatten_content(part.get('content'))}]")
                elif ptype == "thinking":
                    parts.append(f"[thinking: {str(part.get('thinking') or '')[:400]}]")
                elif "text" in part:
                    parts.append(str(part.get("text") or ""))
        return "\n".join(p for p in parts if p)
    if isinstance(value, dict):
        if value.get("type") == "text":
            return str(value.get("text") or "")
        if "text" in value:
            return str(value.get("text") or "")
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def system_to_text(system: Any) -> str:
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = []
        for block in system:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n\n".join(p for p in parts if p)
    return ""


def _image_part(block: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    source = block.get("source") or {}
    if not isinstance(source, dict):
        return None
    if source.get("type") == "base64" and source.get("data"):
        media = source.get("media_type") or "image/png"
        return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{source['data']}"}}
    if source.get("type") == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": source["url"]}}
    return None


def _tool_result_content(value: Any) -> Any:
    """OpenAI tool messages accept string or content parts."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: List[Dict[str, Any]] = []
        texts: List[str] = []
        for block in value:
            if isinstance(block, str):
                texts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text":
                    texts.append(str(block.get("text") or ""))
                elif block.get("type") == "image":
                    img = _image_part(block)
                    if img:
                        parts.append(img)
        if parts:
            if texts:
                parts.insert(0, {"type": "text", "text": "\n".join(texts)})
            return parts
        return "\n".join(texts)
    if value is None:
        return ""
    return json.dumps(value)


def convert_messages(system: Any, messages: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    sys_text = system_to_text(system)
    if sys_text:
        out.append({"role": "system", "content": sys_text})

    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role") or "user"
        content = msg.get("content")

        if role == "assistant":
            text_parts: List[str] = []
            tool_calls: List[Dict[str, Any]] = []
            blocks = content if isinstance(content, list) else [{"type": "text", "text": _as_text(content)}]
            for block in blocks:
                if isinstance(block, str):
                    text_parts.append(block)
                    continue
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text_parts.append(str(block.get("text") or ""))
                elif btype == "tool_use":
                    args = block.get("input")
                    if isinstance(args, str):
                        arg_text = args
                    else:
                        arg_text = json.dumps(args if args is not None else {}, ensure_ascii=False)
                    tool_calls.append(
                        {
                            "id": str(block.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                            "type": "function",
                            "function": {"name": str(block.get("name") or "tool"), "arguments": arg_text},
                        }
                    )
                # thinking / redacted_thinking blocks are not replayed to
                # OpenAI-compatible servers; they are model-internal state.
            text = "\n".join(t for t in text_parts if t != "")
            assistant: Dict[str, Any] = {"role": "assistant", "content": text if text else None}
            if tool_calls:
                assistant["tool_calls"] = tool_calls
            elif assistant["content"] is None:
                assistant["content"] = ""
            out.append(assistant)
            continue

        if role == "user" and isinstance(content, list):
            user_parts: List[Dict[str, Any]] = []
            plain_text: List[str] = []
            for block in content:
                if isinstance(block, str):
                    plain_text.append(block)
                    continue
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_result":
                    out.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(block.get("tool_use_id") or ""),
                            "content": _tool_result_content(block.get("content")),
                        }
                    )
                elif btype == "text":
                    plain_text.append(str(block.get("text") or ""))
                elif btype == "image":
                    img = _image_part(block)
                    if img:
                        user_parts.append(img)
            if plain_text or user_parts:
                if user_parts:
                    if plain_text:
                        user_parts.insert(0, {"type": "text", "text": "\n".join(plain_text)})
                    out.append({"role": "user", "content": user_parts})
                else:
                    out.append({"role": "user", "content": "\n".join(plain_text)})
            continue

        # Any other role, or a plain string message.
        if isinstance(content, list):
            text = "\n".join(
                str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"
            )
            out.append({"role": role, "content": text})
        else:
            out.append({"role": role, "content": _as_text(content) if content is not None else ""})
    return out


def convert_tools(tools: Any) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    if not isinstance(tools, list):
        return result
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if not name:
            continue
        schema = tool.get("input_schema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        fn: Dict[str, Any] = {"name": str(name), "parameters": schema}
        if tool.get("description"):
            fn["description"] = str(tool["description"])
        result.append({"type": "function", "function": fn})
    return result


def convert_tool_choice(choice: Any) -> Any:
    if choice is None:
        return None
    if isinstance(choice, str):
        return choice if choice in ("auto", "none", "required") else None
    if isinstance(choice, dict):
        ctype = choice.get("type")
        if ctype == "auto":
            return "auto"
        if ctype == "any":
            return "required"
        if ctype == "none":
            return "none"
        if ctype == "tool" and choice.get("name"):
            return {"type": "function", "function": {"name": str(choice["name"])}}
    return None


def anthropic_to_openai_request(body: Dict[str, Any], provider: Dict[str, Any]) -> Dict[str, Any]:
    req: Dict[str, Any] = {
        "model": body.get("model") or provider.get("model") or "",
        "messages": convert_messages(body.get("system"), body.get("messages") or []),
        "stream": bool(body.get("stream")),
    }
    max_tokens = body.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        req["max_tokens"] = max_tokens
    for key in ("temperature", "top_p"):
        if isinstance(body.get(key), (int, float)):
            req[key] = body[key]
    stop = body.get("stop_sequences")
    if isinstance(stop, list) and stop:
        req["stop"] = stop

    tools = convert_tools(body.get("tools"))
    if tools:
        req["tools"] = tools
        choice = convert_tool_choice(body.get("tool_choice"))
        if choice is not None:
            req["tool_choice"] = choice
    return req


def _openai_usage(usage: Any) -> Dict[str, int]:
    if not isinstance(usage, dict):
        return {"input": 0, "output": 0, "cached": 0}
    input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = 0
    if isinstance(details, dict):
        cached = int(details.get("cached_tokens") or details.get("cache_read_input_tokens") or 0)
    cached = cached or int(usage.get("prompt_cache_hit_tokens") or usage.get("cache_read_input_tokens") or 0)
    return {"input": input_tokens, "output": output_tokens, "cached": cached}


def _anthropic_usage(usage: Any) -> Dict[str, int]:
    if not isinstance(usage, dict):
        return {"input": 0, "output": 0, "cached": 0, "cache_creation": 0}
    raw_input = int(usage.get("input_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    cached = int(usage.get("cache_read_input_tokens") or 0)
    cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
    return {
        "input": raw_input + cached + cache_creation,
        "raw_input": raw_input,
        "output": output,
        "cached": cached,
        "cache_creation": cache_creation,
    }


def openai_to_anthropic_response(payload: Dict[str, Any], model: str) -> Dict[str, Any]:
    choices = payload.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") or {}
    content: List[Dict[str, Any]] = []

    reasoning = message.get("reasoning_content") or message.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        content.append({"type": "thinking", "thinking": reasoning})

    text = message.get("content")
    if isinstance(text, list):
        text = "\n".join(
            str(part.get("text") or "") for part in text if isinstance(part, dict) and part.get("type") == "text"
        )
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})

    for tool_call in message.get("tool_calls") or []:
        if not isinstance(tool_call, dict):
            continue
        fn = tool_call.get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, dict):
            parsed_args = args
        else:
            try:
                parsed_args = json.loads(args) if args else {}
            except (TypeError, json.JSONDecodeError):
                parsed_args = {}
            if not isinstance(parsed_args, dict):
                parsed_args = {"value": parsed_args}
        content.append(
            {
                "type": "tool_use",
                "id": str(tool_call.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"),
                "name": str(fn.get("name") or "tool"),
                "input": parsed_args,
            }
        )
    if not content:
        content.append({"type": "text", "text": ""})

    usage = _openai_usage(payload.get("usage"))
    anth_usage: Dict[str, int] = {"input_tokens": usage["input"], "output_tokens": usage["output"]}
    if usage["cached"]:
        anth_usage["cache_read_input_tokens"] = usage["cached"]
    return {
        "id": str(payload.get("id") or f"msg_{uuid.uuid4().hex[:24]}"),
        "type": "message",
        "role": "assistant",
        "model": str(payload.get("model") or model),
        "content": content,
        "stop_reason": STOP_REASON_MAP.get(choice.get("finish_reason"), "end_turn"),
        "stop_sequence": None,
        "usage": anth_usage,
    }


def estimate_tokens(body: Dict[str, Any]) -> int:
    """A conservative local estimate for /v1/messages/count_tokens."""
    relevant = {
        "system": body.get("system"),
        "messages": body.get("messages") or [],
        "tools": body.get("tools") or [],
    }
    raw = json.dumps(relevant, ensure_ascii=False, separators=(",", ":"))
    return max(1, (len(raw) + 3) // 4)


def _estimate_openai_tokens(messages: Any, tools: Any = None) -> int:
    raw = json.dumps({"messages": messages or [], "tools": tools or []}, ensure_ascii=False, separators=(",", ":"))
    return max(1, (len(raw) + 3) // 4)


def _estimate_responses_tokens(body: Dict[str, Any]) -> int:
    relevant = {
        "instructions": body.get("instructions"),
        "input": body.get("input") or [],
        "tools": body.get("tools") or [],
    }
    raw = json.dumps(relevant, ensure_ascii=False, separators=(",", ":"))
    return max(1, (len(raw) + 3) // 4)


def _sse(wfile: Any, event: str, data: Dict[str, Any]) -> None:
    chunk = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"
    wfile.write(chunk.encode("utf-8"))
    wfile.flush()


def emit_message_as_stream(wfile: Any, msg: Dict[str, Any]) -> None:
    usage = msg.get("usage") or {}
    _sse(
        wfile,
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg.get("id") or f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "role": "assistant",
                "model": msg.get("model") or "",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": int(usage.get("input_tokens") or 0), "output_tokens": 0},
            },
        },
    )
    blocks = msg.get("content") or []
    for index, block in enumerate(blocks):
        btype = block.get("type")
        if btype == "text":
            _sse(wfile, "content_block_start", {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}})
            if block.get("text"):
                _sse(wfile, "content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": block["text"]}})
        elif btype == "thinking":
            _sse(wfile, "content_block_start", {"type": "content_block_start", "index": index, "content_block": {"type": "thinking", "thinking": ""}})
            if block.get("thinking"):
                _sse(wfile, "content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "thinking_delta", "thinking": block["thinking"]}})
        elif btype == "tool_use":
            _sse(wfile, "content_block_start", {"type": "content_block_start", "index": index, "content_block": {"type": "tool_use", "id": block.get("id") or f"toolu_{index}", "name": block.get("name") or "tool", "input": {}}})
            payload = json.dumps(block.get("input") or {}, ensure_ascii=False)
            _sse(wfile, "content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "input_json_delta", "partial_json": payload}})
        _sse(wfile, "content_block_stop", {"type": "content_block_stop", "index": index})
    _sse(
        wfile,
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": msg.get("stop_reason") or "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": int(usage.get("output_tokens") or 0)},
        },
    )
    _sse(wfile, "message_stop", {"type": "message_stop"})


def stream_openai_to_anthropic(lines: Iterable[bytes], wfile: Any, model: str) -> Dict[str, int]:
    """Translate an OpenAI SSE byte stream into Anthropic SSE events.

    Returns the final usage counters.
    """
    message_id = f"msg_{uuid.uuid4().hex[:24]}"
    _sse(
        wfile,
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
    )

    next_index = 0
    blocks: Dict[Tuple[Any, ...], int] = {}
    open_blocks: List[int] = []
    finish_reason: Optional[str] = None
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    output_chars = 0

    def open_block(key: Tuple[Any, ...], content_block: Dict[str, Any]) -> int:
        nonlocal next_index
        if key in blocks:
            return blocks[key]
        index = next_index
        next_index += 1
        blocks[key] = index
        open_blocks.append(index)
        _sse(wfile, "content_block_start", {"type": "content_block_start", "index": index, "content_block": content_block})
        return index

    def close_block(key: Tuple[Any, ...]) -> None:
        index = blocks.get(key)
        if index is not None and index in open_blocks:
            open_blocks.remove(index)
            _sse(wfile, "content_block_stop", {"type": "content_block_stop", "index": index})

    def close_regular() -> None:
        for key in list(blocks):
            if not (len(key) == 2 and key[0] == "tool"):
                close_block(key)

    for raw_line in lines:
        if not raw_line:
            continue
        if isinstance(raw_line, bytes):
            line = raw_line.decode("utf-8", "replace").strip()
        else:
            line = str(raw_line).strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        raw_usage = event.get("usage")
        if isinstance(raw_usage, dict):
            parsed = _openai_usage(raw_usage)
            if parsed["input"]:
                usage["input_tokens"] = parsed["input"]
            if parsed["output"]:
                usage["output_tokens"] = parsed["output"]
            if parsed["cached"]:
                usage["cached_tokens"] = parsed["cached"]
        choices = event.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            continue
        choice = choices[0]
        if choice.get("finish_reason"):
            finish_reason = choice.get("finish_reason")
        delta = choice.get("delta") or choice.get("message") or {}

        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            close_regular()
            index = open_block(("thinking",), {"type": "thinking", "thinking": ""})
            output_chars += len(reasoning)
            _sse(wfile, "content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "thinking_delta", "thinking": reasoning}})

        content = delta.get("content")
        if isinstance(content, list):
            content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        if isinstance(content, str) and content:
            close_regular()
            index = open_block(("text",), {"type": "text", "text": ""})
            output_chars += len(content)
            _sse(wfile, "content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": content}})

        for tool_call in delta.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            tool_index = tool_call.get("index")
            if tool_index is None:
                tool_index = 0
            fn = tool_call.get("function") or {}
            key = ("tool", tool_index)
            if key not in blocks:
                close_regular()
                tool_id = str(tool_call.get("id") or f"toolu_{uuid.uuid4().hex[:20]}")
                tool_name = str(fn.get("name") or "tool")
                open_block(key, {"type": "tool_use", "id": tool_id, "name": tool_name, "input": {}})
            arguments = fn.get("arguments")
            if isinstance(arguments, dict):
                arguments = json.dumps(arguments, ensure_ascii=False)
            if arguments:
                output_chars += len(str(arguments))
                _sse(wfile, "content_block_delta", {"type": "content_block_delta", "index": blocks[key], "delta": {"type": "input_json_delta", "partial_json": str(arguments)}})

    for index in sorted(open_blocks):
        _sse(wfile, "content_block_stop", {"type": "content_block_stop", "index": index})
    output_tokens = usage["output_tokens"] or (output_chars // 4 if output_chars else 0)
    _sse(
        wfile,
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": STOP_REASON_MAP.get(finish_reason, "end_turn"), "stop_sequence": None},
            "usage": {"input_tokens": usage["input_tokens"], "output_tokens": output_tokens},
        },
    )
    _sse(wfile, "message_stop", {"type": "message_stop"})
    usage["output_tokens"] = output_tokens
    usage["output_chars"] = output_chars
    return usage


# ---------------------------------------------------------------------------
# Compaction
# ---------------------------------------------------------------------------

def _serialize_openai_message(message: Dict[str, Any]) -> str:
    if not isinstance(message, dict):
        return ""
    role = message.get("role") or "unknown"
    parts = [f"### {role}"]
    content = _flatten_content(message.get("content"))
    if content:
        parts.append(content)
    for call in message.get("tool_calls") or []:
        if isinstance(call, dict):
            fn = call.get("function") or {}
            parts.append(f"[tool call {fn.get('name')}: {fn.get('arguments')}]")
    if role == "tool" and message.get("tool_call_id"):
        parts.append(f"(tool call id: {message.get('tool_call_id')})")
    return "\n".join(parts)


def _serialize_anthropic_message(message: Dict[str, Any]) -> str:
    if not isinstance(message, dict):
        return ""
    role = message.get("role") or "unknown"
    return f"### {role}\n{_flatten_content(message.get('content'))}"


def _split_text(text: str, max_chars: int) -> List[str]:
    max_chars = max(512, int(max_chars))
    if len(text) <= max_chars:
        return [text]
    chunks: List[str] = []
    current: List[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        while len(line) > max_chars:
            if current:
                chunks.append("".join(current))
                current = []
                size = 0
            chunks.append(line[:max_chars])
            line = line[max_chars:]
        if size + len(line) > max_chars and current:
            chunks.append("".join(current))
            current = []
            size = 0
        current.append(line)
        size += len(line)
    if current:
        chunks.append("".join(current))
    return [chunk for chunk in chunks if chunk.strip()] or [text[:max_chars]]


def _summary_call(provider: Dict[str, Any], model: str, text: str, timeout: float, max_output: int) -> str:
    """Ask the same provider/model for a summary. Returns '' on failure."""
    if has_openai(provider):
        url = openai_base(provider) + "/chat/completions"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": COMPACT_SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
            "max_tokens": max(64, int(max_output)),
            "stream": False,
        }
        headers = auth_headers(provider, "openai")
        headers.update(custom_headers(provider))
        status, data, _raw = _http_json_post(url, payload, headers, timeout)
        if status != 200 or not isinstance(data, dict):
            return ""
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return ""
        message = choices[0].get("message") or {}
        return _flatten_content(message.get("content")).strip()
    if has_anthropic(provider):
        url = anthropic_base(provider) + "/v1/messages"
        payload = {
            "model": model,
            "system": COMPACT_SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": text}],
            "max_tokens": max(64, int(max_output)),
            "stream": False,
        }
        headers = auth_headers(provider, "anthropic")
        headers.update(custom_headers(provider))
        status, data, _raw = _http_json_post(url, payload, headers, timeout)
        if status != 200 or not isinstance(data, dict):
            return ""
        return system_to_text(data.get("content")).strip()
    return ""


def _http_json_post(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: float) -> Tuple[int, Any, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            try:
                return int(getattr(response, "status", 200)), json.loads(raw), raw
            except json.JSONDecodeError:
                return int(getattr(response, "status", 200)), None, raw
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            raw = ""
        return int(exc.code or 0), None, raw
    except Exception as exc:
        return 0, None, str(exc)


def _summarize_history(
    provider: Dict[str, Any],
    model: str,
    text: str,
    timeout: float,
    limits: Tuple[int, int],
) -> str:
    context, _model_out = limits
    summary_out = max(128, min(2048, max(256, context // 8)))
    input_budget = max(512, min(context - summary_out - 128, max(1024, context // 2)))
    max_chars = max(1024, input_budget * 4)
    chunks = _split_text(text, max_chars)
    partials: List[str] = []
    for chunk in chunks:
        summary = _summary_call(
            provider,
            model,
            "Summarize this earlier conversation segment for compaction:\n\n" + chunk,
            timeout,
            summary_out,
        )
        if not summary:
            return ""
        partials.append(summary)
    combined = "\n\n".join(partials)
    # If many partial summaries still do not fit, fold them once more.
    if len(combined) > max_chars:
        combined_chunks = _split_text(combined, max_chars)
        folded: List[str] = []
        for chunk in combined_chunks:
            summary = _summary_call(
                provider,
                model,
                "Combine these earlier conversation summaries into one complete summary:\n\n" + chunk,
                timeout,
                summary_out,
            )
            if not summary:
                return ""
            folded.append(summary)
        combined = "\n\n".join(folded)
    return combined.strip()


def _msg_tokens(message: Dict[str, Any], anthropic: bool = False) -> int:
    raw = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    return max(1, (len(raw) + 3) // 4)


def _safe_openai_cut(conversation: List[Dict[str, Any]], cut: int) -> int:
    while 0 < cut < len(conversation) and conversation[cut].get("role") == "tool":
        cut -= 1
    return cut


def _safe_anthropic_cut(messages: List[Dict[str, Any]], cut: int) -> int:
    while cut > 0:
        tail = messages[cut:]
        use_ids = set()
        result_ids = set()
        for message in tail:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use" and block.get("id"):
                        use_ids.add(str(block["id"]))
                    elif block.get("type") == "tool_result" and block.get("tool_use_id"):
                        result_ids.add(str(block["tool_use_id"]))
        if result_ids - use_ids:
            cut -= 1
            continue
        break
    return cut


def _choose_cut(conversation: List[Dict[str, Any]], tail_budget_tokens: int, anthropic: bool = False) -> int:
    if len(conversation) <= 1:
        return 0
    acc = 0
    cut = 0
    for index in range(len(conversation) - 1, -1, -1):
        tokens = _msg_tokens(conversation[index], anthropic)
        if acc + tokens > tail_budget_tokens and index <= len(conversation) - 2:
            cut = index + 1
            break
        acc += tokens
        cut = index
    if cut == 0:
        cut = len(conversation) - 1
    cut = _safe_anthropic_cut(conversation, cut) if anthropic else _safe_openai_cut(conversation, cut)
    return cut


def compact_openai_conversation(
    provider: Dict[str, Any],
    model: str,
    messages: List[Dict[str, Any]],
    target_tokens: int,
    timeout: float,
    limits: Tuple[int, int],
) -> Optional[List[Dict[str, Any]]]:
    """Summarize the oldest part of an OpenAI message list to fit target_tokens."""
    if not isinstance(messages, list) or len(messages) <= 1:
        return None
    leading_system: List[str] = []
    conversation: List[Dict[str, Any]] = []
    for message in messages:
        if not conversation and isinstance(message, dict) and message.get("role") == "system":
            text = _flatten_content(message.get("content"))
            if text:
                leading_system.append(text)
        else:
            conversation.append(message)
    if len(conversation) <= 1:
        return None
    summary_reserve = max(96, min(2048, max(128, int(target_tokens) // 5)))
    tail_budget = max(64, int(target_tokens) - summary_reserve - 48)
    cut = _choose_cut(conversation, tail_budget, anthropic=False)
    if cut <= 0 or cut >= len(conversation):
        return None
    head = conversation[:cut]
    tail = conversation[cut:]
    head_text = "\n\n".join(_serialize_openai_message(m) for m in head if isinstance(m, dict))
    if not head_text.strip():
        return None
    summary = _summarize_history(provider, model, head_text, timeout, limits)
    if not summary:
        return None
    system_text = "\n\n".join(leading_system + [f"{COMPACT_MARKER}\n{summary}"])
    rebuilt: List[Dict[str, Any]] = [{"role": "system", "content": system_text}]
    rebuilt.extend(copy.deepcopy(tail))
    return rebuilt


def compact_anthropic_body(
    provider: Dict[str, Any],
    model: str,
    body: Dict[str, Any],
    target_tokens: int,
    timeout: float,
    limits: Tuple[int, int],
) -> Optional[Dict[str, Any]]:
    """Summarize the oldest messages of an Anthropic body to fit target_tokens."""
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) <= 1:
        return None
    summary_reserve = max(96, min(2048, max(128, int(target_tokens) // 5)))
    tail_budget = max(64, int(target_tokens) - summary_reserve - 48)
    cut = _choose_cut(messages, tail_budget, anthropic=True)
    if cut <= 0 or cut >= len(messages):
        return None
    head = messages[:cut]
    tail = messages[cut:]
    head_text = "\n\n".join(_serialize_anthropic_message(m) for m in head if isinstance(m, dict))
    if not head_text.strip():
        return None
    summary = _summarize_history(provider, model, head_text, timeout, limits)
    if not summary:
        return None
    work = copy.deepcopy(body)
    work["messages"] = copy.deepcopy(tail)
    summary_text = f"{COMPACT_MARKER}\n{summary}"
    if isinstance(tail[0], dict) and tail[0].get("role") == "assistant":
        work["messages"] = [{"role": "user", "content": summary_text}] + work["messages"]
        return work
    system = work.get("system")
    if isinstance(system, list):
        work["system"] = list(system) + [{"type": "text", "text": summary_text}]
    elif isinstance(system, str) and system:
        work["system"] = system + "\n\n" + summary_text
    else:
        work["system"] = summary_text
    return work


# ---------------------------------------------------------------------------
# Gateway server
# ---------------------------------------------------------------------------

class _BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class BridgeServer:
    """Run Hydra's unified Anthropic/OpenAI gateway in front of one provider."""

    def __init__(
        self,
        provider: Dict[str, Any],
        host: str = "127.0.0.1",
        port: int = 0,
        timeout: float = 900.0,
        quiet: bool = True,
        catalog: Optional[List[Dict[str, Any]]] = None,
        transcript: Optional[TranscriptRecorder] = None,
    ) -> None:
        self.provider = copy.deepcopy(provider)
        self.timeout = timeout
        self.quiet = quiet
        self.transcript = transcript
        if catalog is None:
            catalog = get_catalog(self.provider, timeout=2.0)
        self.catalog = copy.deepcopy(catalog)
        self.provider["_catalog"] = self.catalog
        self.provider_id = str(self.provider.get("id") or self.provider.get("label") or "provider")
        self.tracker = UsageTracker(self.provider_id, self.provider)
        self._pending_search: Dict[str, List[str]] = {}
        self._pending_lock = threading.Lock()
        self._server = _BridgeHTTPServer((host, port), _make_handler(self))
        self.host = host
        self.port = int(self._server.server_address[1])
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "BridgeServer":
        self._thread = threading.Thread(target=self._server.serve_forever, name="hydra-gateway", daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def stop(self) -> None:
        try:
            self._server.shutdown()
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def remember_search(self, key: str, text: str) -> None:
        if not text:
            return
        with self._pending_lock:
            self._pending_search[key or "default"] = [text]

    def take_search(self, key: str) -> List[str]:
        with self._pending_lock:
            pending = self._pending_search.pop(key or "default", None)
            if pending is None and key:
                pending = self._pending_search.pop("default", None)
            return list(pending or [])

    def stats(self) -> Dict[str, Any]:
        data = self.tracker.snapshot()
        default_model = str(self.provider.get("model") or (self.catalog[0]["id"] if self.catalog else ""))
        ctx, out = limits_for(self.provider, default_model, self.catalog)
        data.update(
            {
                "service": "hydra-gateway",
                "provider": self.provider_id,
                "model": default_model,
                "context_limit": ctx,
                "max_output": out,
                "models": self.catalog,
            }
        )
        return data

    def __enter__(self) -> "BridgeServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


TOOL_PRIORITY = (
    "read", "write", "edit", "bash", "shell", "glob", "grep", "ls", "list",
    "patch", "apply_patch", "multi_edit", "task", "todowrite", "todoread",
    "webfetch", "web_fetch", "web_search", "websearch", "search", "skill",
    "notebook_edit", "view", "create", "delete", "move", "run",
)


def _tool_name(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
    if fn and fn.get("name"):
        return str(fn["name"])
    return str(tool.get("name") or "")


def _trim_tools(tools: List[Any], limit: int) -> List[Any]:
    """Keep core coding tools first, then preserve the original order."""
    limit = max(1, int(limit))
    if len(tools) <= limit:
        return list(tools)
    selected: List[int] = []
    used = set()
    for wanted in TOOL_PRIORITY:
        for index, tool in enumerate(tools):
            if index in used:
                continue
            name = _tool_name(tool).split(".")[-1].lower()
            if name == wanted:
                selected.append(index)
                used.add(index)
                if len(selected) >= limit:
                    break
        if len(selected) >= limit:
            break
    for index in range(len(tools)):
        if len(selected) >= limit:
            break
        if index not in used:
            selected.append(index)
            used.add(index)
    return [tools[index] for index in selected]


def _fit_output_tokens(ctx: int, prompt_est: int, wanted: int, out_limit: int) -> int:
    """Fit output tokens under the context limit without returning a 1-token stub."""
    available = int(ctx) - int(prompt_est) - 32
    if available <= 0:
        return 0
    limit = int(out_limit)
    wanted = int(wanted)
    desired = min(wanted, limit, available)
    if wanted >= 64 and desired < min(64, limit):
        return 0
    return max(1, desired)


def _context_full_message(model: str, ctx: int, prompt_est: int, compacted: bool) -> str:
    suffix = " after compaction" if compacted else ""
    return (
        f"Prompt ({prompt_est:,} tokens{suffix}) leaves no room for a response in model '{model}' "
        f"context window ({ctx:,} tokens). Run /compact, reduce tools or attachments, or switch to a larger model."
    )


def _parse_tool_limit(text: str) -> Optional[int]:
    """Parse a provider's tool-count limit from a 400 error message."""
    import re

    patterns = (
        r"at most\s+(\d+)\s+(?:functions?|tools?)",
        r"maximum(?:\s+of)?\s+(\d+)\s+(?:functions?|tools?)",
        r"(?:max(?:imum)?\s+tools?|tool[_ ]limit)[:= ]+(\d+)",
        r"(\d+)\s+(?:functions?|tools?)\s+(?:max(?:imum)?|limit)",
        r"tools?.*?(\d+)\s+(?:functions?|tools?)",
    )
    for pattern in patterns:
        match = re.search(pattern, text or "", re.IGNORECASE | re.DOTALL)
        if match:
            try:
                value = int(match.group(1))
                if 0 < value <= 4096:
                    return value
            except ValueError:
                pass
    return None


def _hydra_headers(
    provider_id: str,
    requested_model: str,
    model: str,
    context: int,
    max_output: int,
    compacted: bool,
) -> Dict[str, str]:
    return {
        "X-Hydra-Provider": provider_id,
        "X-Hydra-Requested-Model": requested_model or model,
        "X-Hydra-Model": model,
        "X-Hydra-Context-Limit": str(context),
        "X-Hydra-Max-Output": str(max_output),
        "X-Hydra-Compacted": "1" if compacted else "0",
    }



def _anthropic_server_web_tool(body: Dict[str, Any], prefix: str = "web_search") -> Optional[Dict[str, Any]]:
    """Return an Anthropic server tool entry such as web_search_20250305."""
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and str(tool.get("type") or "").startswith(prefix):
            return tool
    return None


def _has_responses_web_search(body: Dict[str, Any]) -> bool:
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        ttype = str(tool.get("type") or "")
        if ttype == "web_search" or ttype.startswith("web_search_"):
            return True
    return False


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(block.get("text") or ""))
            elif isinstance(block, dict) and "text" in block:
                parts.append(str(block.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _extract_web_search_query(body: Dict[str, Any]) -> str:
    text = ""
    for message in reversed(body.get("messages") or []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        candidate = _content_text(message.get("content")).strip()
        if candidate:
            text = candidate
            break
    if not text:
        return ""
    lowered = text.lower()
    for marker in (
        "perform a web search for the query:",
        "perform a web search for:",
        "web search query:",
        "search query:",
    ):
        index = lowered.find(marker)
        if index >= 0:
            text = text[index + len(marker):].strip()
            break
    if text.startswith("Search the web for "):
        text = text[len("Search the web for "):].strip()
    return text.strip()


def _make_handler(bridge: BridgeServer) -> type:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            if not bridge.quiet:
                super().log_message(fmt, *args)

        # ---- response helpers ------------------------------------------------
        def _send_json(self, status: int, payload: Dict[str, Any], extra_headers: Optional[Dict[str, str]] = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_raw(status, raw, "application/json", extra_headers)

        def _send_raw(self, status: int, raw: bytes, content_type: str = "application/json", extra_headers: Optional[Dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

        def _send_error(self, status: int, message: str, err_type: str = "api_error", extra_headers: Optional[Dict[str, str]] = None) -> None:
            self._send_json(status, {"type": "error", "error": {"type": err_type, "message": message}}, extra_headers)

        def _send_openai_error(self, status: int, message: str, err_type: str = "api_error", extra_headers: Optional[Dict[str, str]] = None) -> None:
            self._send_json(status, {"error": {"message": message, "type": err_type}}, extra_headers)

        def _read_json(self) -> Dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON body: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _start_sse(self, headers: Optional[Dict[str, str]] = None, content_type: str = "text/event-stream; charset=utf-8") -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def _upstream_error_body(self, status: int, raw: bytes, content_type: str, hydra_headers: Dict[str, str]) -> None:
            if not raw:
                raw = json.dumps({"error": {"message": f"Upstream returned HTTP {status}", "type": "upstream_error"}}).encode("utf-8")
                content_type = "application/json"
            self._send_raw(status or 502, raw, content_type or "application/json", hydra_headers)

        # ---- catalog helpers -------------------------------------------------
        def _resolved(self, requested: Any) -> Tuple[str, int, int]:
            model = resolve_model(bridge.provider, requested, bridge.catalog)
            ctx, out = limits_for(bridge.provider, model, bridge.catalog)
            return model, ctx, out

        def _model_not_found(self, exc: HydraError, requested: str, anthropic: bool) -> None:
            bridge.tracker.record_error(requested or "unknown", requested_model=requested)
            if anthropic:
                self._send_error(400, str(exc), "invalid_request_error")
            else:
                self._send_openai_error(400, str(exc), "invalid_request_error")

        # ---- GET routes ------------------------------------------------------
        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/health" or path == "":
                data = bridge.stats()
                snapshot = data.get("session") or {}
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "hydra-gateway",
                        "provider": data.get("provider"),
                        "model": data.get("model"),
                        "upstream": openai_base(bridge.provider) if has_openai(bridge.provider) else anthropic_base(bridge.provider),
                        "context": data.get("context_limit"),
                        "max_output": data.get("max_output"),
                        "models": len(bridge.catalog),
                        "requests": snapshot.get("requests", 0),
                        "errors": snapshot.get("errors", 0),
                        "input_tokens": snapshot.get("input_tokens", 0),
                        "output_tokens": snapshot.get("output_tokens", 0),
                        "compactions": snapshot.get("compactions", 0),
                        "last": snapshot.get("last", {}),
                    },
                )
                return
            if path in ("/stats", "/usage", "/v1/usage", "/hydra/stats"):
                self._send_json(200, bridge.stats())
                return
            if path in ("/v1/models", "/models"):
                default_model = str(bridge.provider.get("model") or (bridge.catalog[0]["id"] if bridge.catalog else ""))
                rows = []
                for entry in bridge.catalog:
                    ctx, out = limits_for(bridge.provider, entry["id"], bridge.catalog)
                    rows.append(
                        {
                            "id": entry["id"],
                            "object": "model",
                            "type": "model",
                            "owned_by": bridge.provider_id,
                            "display_name": entry["id"],
                            "created": 0,
                            "context_window": ctx,
                            "context_length": ctx,
                            "max_output_tokens": out,
                            "contextWindow": ctx,
                            "maxTokens": out,
                            "default": entry["id"] == default_model,
                        }
                    )
                payload: Dict[str, Any] = {"object": "list", "data": rows, "has_more": False}
                if rows:
                    payload["first_id"] = rows[0]["id"]
                    payload["last_id"] = rows[-1]["id"]
                self._send_json(200, payload)
                return
            if path.startswith("/v1/models/"):
                wanted = urllib.parse.unquote(path[len("/v1/models/"):])
                for entry in bridge.catalog:
                    if entry["id"] == wanted:
                        ctx, out = limits_for(bridge.provider, entry["id"], bridge.catalog)
                        self._send_json(200, {"id": entry["id"], "type": "model", "object": "model", "context_window": ctx, "max_output_tokens": out})
                        return
                self._send_error(404, f"Unknown model: {wanted}", "not_found_error")
                return
            if path in ("/v1beta/models", "/v1beta/models/"):
                rows = []
                for entry in bridge.catalog:
                    ctx, out = limits_for(bridge.provider, entry["id"], bridge.catalog)
                    rows.append(
                        {
                            "name": f"models/{entry['id']}",
                            "displayName": entry["id"],
                            "inputTokenLimit": ctx,
                            "outputTokenLimit": out,
                            "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
                        }
                    )
                self._send_json(200, {"models": rows})
                return
            if path.startswith("/v1beta/models/"):
                wanted = urllib.parse.unquote(path[len("/v1beta/models/"):])
                if ":" not in wanted:
                    for entry in bridge.catalog:
                        if entry["id"] == wanted:
                            ctx, out = limits_for(bridge.provider, entry["id"], bridge.catalog)
                            self._send_json(200, {"name": f"models/{entry['id']}", "displayName": entry["id"], "inputTokenLimit": ctx, "outputTokenLimit": out})
                            return
                self._send_error(404, f"Unknown model: {wanted}", "not_found_error")
                return
            self._send_error(404, f"Unknown path: {path}", "not_found_error")

        # ---- POST routes -----------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            raw_path = self.path.split("?", 1)[0]
            path = raw_path.rstrip("/")
            query = urllib.parse.urlsplit(self.path).query
            try:
                body = self._read_json()
            except ValueError as exc:
                self._send_openai_error(400, str(exc), "invalid_request_error")
                return
            debug_dir = os.environ.get("HYDRA_DEBUG_DIR")
            if debug_dir:
                try:
                    from pathlib import Path

                    target_dir = Path(debug_dir).expanduser()
                    target_dir.mkdir(parents=True, exist_ok=True)
                    target = target_dir / f"{int(time.time() * 1000)}-{path.strip('/').replace('/', '_') or 'root'}.json"
                    target.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass

            gemini = None
            for prefix in ("/v1beta/models/", "/v1/models/"):
                if path.startswith(prefix):
                    rest = path[len(prefix):]
                    if ":" in rest:
                        model_part, method = rest.rsplit(":", 1)
                        if method in ("generateContent", "streamGenerateContent", "countTokens"):
                            gemini = (urllib.parse.unquote(model_part), method)
                    break
            protocol: Optional[str] = None
            if gemini is not None:
                if gemini[1] != "countTokens":
                    protocol = "gemini"
            elif path in ("/v1/messages", "/messages"):
                protocol = "anthropic"
            elif path in ("/v1/chat/completions", "/chat/completions"):
                protocol = "openai"
            elif path in ("/v1/responses", "/responses"):
                protocol = "responses"
            capture = None
            original_wfile = self.wfile
            if protocol is not None and bridge.transcript is not None:
                try:
                    capture = bridge.transcript.accept_request(protocol, body)
                    self.wfile = CaptureWriter(original_wfile, capture)
                except Exception:
                    capture = None
                    self.wfile = original_wfile
            try:
                if gemini is not None:
                    gemini_model, method = gemini
                    if method == "countTokens":
                        converted = gemini_to_openai_request(body)
                        tokens = _estimate_openai_tokens(converted.get("messages") or [], converted.get("tools"))
                        self._send_json(200, {"totalTokens": tokens})
                        return
                    stream_mode = method == "streamGenerateContent" or "alt=sse" in query
                    self._handle_gemini(body, gemini_model, stream_mode)
                    return

                if path == "/v1/messages/count_tokens":
                    self._send_json(200, {"input_tokens": estimate_tokens(body)})
                    return
                if path in ("/v1/messages", "/messages"):
                    self._handle_anthropic(body)
                    return
                if path in ("/v1/chat/completions", "/chat/completions"):
                    self._handle_chat(body)
                    return
                if path in ("/v1/responses", "/responses"):
                    self._handle_responses(body)
                    return
                self._send_error(404, f"Unknown path: {path}", "not_found_error")
            finally:
                if capture is not None:
                    try:
                        capture.finish()
                    except Exception:
                        pass
                    self.wfile = original_wfile

        # ---- shared upstream request ----------------------------------------
        def _post_upstream(self, url: str, body: Dict[str, Any], protocol: str, stream: bool, extra_headers: Optional[Dict[str, str]] = None):
            headers = auth_headers(bridge.provider, protocol)
            headers.update(custom_headers(bridge.provider))
            if extra_headers:
                headers.update(extra_headers)
            headers["Accept"] = "text/event-stream" if stream else "application/json"
            request = urllib.request.Request(
                url,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            return urllib.request.urlopen(request, timeout=bridge.timeout)

        def _open_upstream(self, url: str, body: Dict[str, Any], protocol: str, stream: bool, extra_headers: Optional[Dict[str, str]] = None):
            """Open upstream and adapt once if the provider rejects the tool count.

            Many engines cap function lists (Crucible/llama.cpp: 128). Keep the
            core coding tools, fill the rest in order, and retry transparently.
            """
            current = body
            for attempt in range(3):
                try:
                    upstream = self._post_upstream(url, current, protocol, stream, extra_headers)
                    return upstream, current, None
                except urllib.error.HTTPError as exc:
                    raw = b""
                    try:
                        raw = exc.read()
                    except Exception:
                        pass
                    content_type = exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json"
                    tools = current.get("tools") if isinstance(current, dict) else None
                    if attempt < 2 and isinstance(tools, list) and tools:
                        limit = _parse_tool_limit(raw.decode("utf-8", "replace"))
                        if limit and len(tools) > limit:
                            trimmed = copy.deepcopy(current)
                            trimmed["tools"] = _trim_tools(tools, limit)
                            current = trimmed
                            continue
                    return None, current, {"code": int(exc.code or 502), "raw": raw, "content_type": content_type}

        def _send_gemini_error(self, status: int, message: str) -> None:
            code = int(status or 502)
            text = "INVALID_ARGUMENT" if code == 400 else ("NOT_FOUND" if code == 404 else "UNAVAILABLE")
            self._send_json(code, {"error": {"code": code, "message": message, "status": text}})

        # ---- Gemini API compatibility (agy / Antigravity CLI) ----------------
        def _handle_gemini(self, body: Dict[str, Any], requested: str, stream_mode: bool) -> None:
            try:
                model, ctx, out_limit = self._resolved(requested)
            except HydraError as exc:
                bridge.tracker.record_error(requested or "unknown", requested_model=requested)
                self._send_gemini_error(400, str(exc))
                return
            chat = gemini_to_openai_request(body)
            chat["model"] = model
            messages = chat.get("messages") or []
            tools = chat.get("tools")
            prompt_est = _estimate_openai_tokens(messages, tools)
            raw_max = chat.get("max_tokens") if isinstance(chat.get("max_tokens"), int) and chat.get("max_tokens") > 0 else out_limit
            base_out = int(raw_max)
            budget = ctx - max(1, min(base_out, out_limit)) - 64
            compacted = False
            if prompt_est > max(1, budget):
                target = max(256, int(max(1, budget) * 0.85))
                comp = compact_openai_conversation(bridge.provider, model, messages, target, bridge.timeout, (ctx, out_limit))
                if comp is None:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_gemini_error(400, f"Prompt is larger than model '{model}' context window ({ctx:,} tokens) and automatic compaction failed. Start a new session.")
                    return
                chat["messages"] = comp
                messages = comp
                compacted = True
                prompt_est = _estimate_openai_tokens(messages, tools)
            desired_out = _fit_output_tokens(ctx, prompt_est, base_out, out_limit)
            if desired_out <= 0:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_gemini_error(400, _context_full_message(model, ctx, prompt_est, compacted))
                return
            chat["max_tokens"] = desired_out
            chat["stream"] = bool(stream_mode)
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, desired_out, compacted)
            protocol = "openai" if has_openai(bridge.provider) else "anthropic"
            if protocol == "openai":
                work = chat
                url = openai_base(bridge.provider) + "/chat/completions"
                extra: Dict[str, str] = {}
            else:
                work = openai_body_to_anthropic(chat, bridge.provider)
                work["model"] = model
                work["max_tokens"] = desired_out
                work["stream"] = bool(stream_mode)
                url = anthropic_base(bridge.provider) + "/v1/messages"
                extra = {}
            try:
                upstream, work, upstream_err = self._open_upstream(url, work, protocol, bool(stream_mode), extra)
            except Exception as exc:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_gemini_error(502, f"Cannot reach upstream {url}: {exc}")
                return
            if upstream_err is not None:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_gemini_error(upstream_err["code"], _error_message_from_bytes(upstream_err["raw"], upstream_err["code"]))
                return
            try:
                content_type = (upstream.headers.get("Content-Type") or "").lower()
                if not stream_mode:
                    raw = upstream.read()
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:
                        payload = None
                    if not isinstance(payload, dict) or payload.get("error") or payload.get("type") == "error":
                        bridge.tracker.record_error(model, requested_model=requested)
                        self._send_gemini_error(502, _error_message_from_bytes(raw, 502))
                        return
                    if protocol == "openai":
                        usage = _openai_usage(payload.get("usage"))
                        gemini_payload = openai_to_gemini_response(payload, model)
                    else:
                        usage = _anthropic_usage(payload.get("usage"))
                        gemini_payload = openai_to_gemini_response(anthropic_payload_to_openai(payload, model), model)
                    bridge.tracker.record(
                        model,
                        input_tokens=usage["input"] or prompt_est,
                        output_tokens=usage["output"],
                        cached_tokens=usage["cached"],
                        compaction=compacted,
                        context_tokens=usage["input"] or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                    self._send_json(200, gemini_payload, hydra)
                    return

                self._start_sse(hydra, "text/event-stream; charset=utf-8")
                if protocol == "openai":
                    if "text/event-stream" in content_type:
                        stream_usage = stream_openai_to_gemini(upstream, self.wfile, model)
                        usage_in = stream_usage.get("input_tokens") or prompt_est
                        usage_out = stream_usage.get("output_tokens") or 0
                        cached = stream_usage.get("cached_tokens") or 0
                    else:
                        raw = upstream.read()
                        try:
                            payload = json.loads(raw.decode("utf-8", "replace"))
                        except Exception:
                            payload = None
                        if not isinstance(payload, dict) or payload.get("error"):
                            bridge.tracker.record_error(model, requested_model=requested)
                            emit_gemini_as_stream(self.wfile, {"error": {"code": 502, "message": _error_message_from_bytes(raw, 502), "status": "UNAVAILABLE"}})
                            self.close_connection = True
                            return
                        parsed = _openai_usage(payload.get("usage"))
                        usage_in = parsed["input"] or prompt_est
                        usage_out = parsed["output"]
                        cached = parsed["cached"]
                        emit_gemini_as_stream(self.wfile, openai_to_gemini_response(payload, model))
                else:
                    if "text/event-stream" in content_type:
                        sink = OpenAISSEToGeminiSink(self.wfile, model)
                        anth_usage = stream_anthropic_to_openai(upstream, sink, model)
                        gem_usage = sink.finish()
                        usage_in = anth_usage.get("input_tokens") or gem_usage.get("input_tokens") or prompt_est
                        usage_out = anth_usage.get("output_tokens") or gem_usage.get("output_tokens") or 0
                        cached = anth_usage.get("cached_tokens") or gem_usage.get("cached_tokens") or 0
                    else:
                        raw = upstream.read()
                        try:
                            payload = json.loads(raw.decode("utf-8", "replace"))
                        except Exception:
                            payload = None
                        if not isinstance(payload, dict) or payload.get("type") == "error" or payload.get("error"):
                            bridge.tracker.record_error(model, requested_model=requested)
                            emit_gemini_as_stream(self.wfile, {"error": {"code": 502, "message": _error_message_from_bytes(raw, 502), "status": "UNAVAILABLE"}})
                            self.close_connection = True
                            return
                        parsed = _anthropic_usage(payload.get("usage"))
                        usage_in = parsed["input"] or prompt_est
                        usage_out = parsed["output"]
                        cached = parsed["cached"]
                        emit_gemini_as_stream(self.wfile, openai_to_gemini_response(anthropic_payload_to_openai(payload, model), model))
                bridge.tracker.record(
                    model,
                    input_tokens=usage_in,
                    output_tokens=usage_out,
                    cached_tokens=cached,
                    compaction=compacted,
                    context_tokens=usage_in,
                    context_limit=ctx,
                    max_output=desired_out,
                    requested_model=requested,
                )
                self.close_connection = True
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:
                try:
                    if not self.wfile.closed:
                        emit_gemini_as_stream(self.wfile, {"error": {"code": 502, "message": str(exc), "status": "UNAVAILABLE"}})
                except Exception:
                    pass
                self.close_connection = True
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        def _chat_upstream_json(self, work: Dict[str, Any], model: str) -> Tuple[Optional[Dict[str, Any]], str]:
            """Run one non-streaming chat call against either upstream protocol."""
            protocol = "openai" if has_openai(bridge.provider) else "anthropic"
            if protocol == "openai":
                url = openai_base(bridge.provider) + "/chat/completions"
                body = work
            else:
                body = openai_body_to_anthropic(work, bridge.provider)
                body["model"] = model
                body["max_tokens"] = work.get("max_tokens") or 1024
                body["stream"] = False
                url = anthropic_base(bridge.provider) + "/v1/messages"
            try:
                upstream, body, upstream_err = self._open_upstream(url, body, protocol, False)
            except Exception as exc:
                return None, f"Cannot reach upstream {url}: {exc}"
            if upstream_err is not None:
                return None, _error_message_from_bytes(upstream_err["raw"], upstream_err["code"])
            try:
                raw = upstream.read()
                try:
                    payload = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    return None, "Upstream returned a non-JSON response"
                if not isinstance(payload, dict):
                    return None, "Upstream returned an unexpected response"
                if payload.get("error") or payload.get("type") == "error":
                    return None, _error_message_from_bytes(raw, 502)
                if protocol == "anthropic":
                    return anthropic_payload_to_openai(payload, model), ""
                return payload, ""
            except Exception as exc:
                return None, str(exc)
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        # ---- Anthropic server-side web_search (Claude Code WebSearch) ---------
        def _handle_anthropic_web_search(
            self,
            body: Dict[str, Any],
            model: str,
            requested: str,
            ctx: int,
            out_limit: int,
            tool: Dict[str, Any],
        ) -> None:
            query = _extract_web_search_query(body)
            allowed = tool.get("allowed_domains") if isinstance(tool.get("allowed_domains"), list) else None
            blocked = tool.get("blocked_domains") if isinstance(tool.get("blocked_domains"), list) else None
            results = websearch.run_search(query, allowed, blocked) if query else []
            summary = websearch.format_results_text(query, results, max_chars=5000)
            result_items = [
                {
                    "type": "web_search_result",
                    "title": str(item.get("title") or item.get("url") or "Result"),
                    "url": str(item.get("url") or ""),
                    "encrypted_content": str(item.get("snippet") or ""),
                }
                for item in results
            ]
            tool_id = f"srvtoolu_{uuid.uuid4().hex[:20]}"
            message_id = f"msg_{uuid.uuid4().hex[:24]}"
            input_tokens = estimate_tokens(body)
            output_tokens = max(1, (len(summary) + 3) // 4)
            usage = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "server_tool_use": {"web_search_requests": 1},
            }
            blocks = [
                {"type": "server_tool_use", "id": tool_id, "name": "web_search", "input": {"query": query}},
                {"type": "web_search_tool_result", "tool_use_id": tool_id, "content": result_items},
                {"type": "text", "text": summary},
            ]
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, min(out_limit, max(1, output_tokens)), False)
            bridge.tracker.record(
                model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=0,
                compaction=False,
                context_tokens=input_tokens,
                context_limit=ctx,
                max_output=min(out_limit, max(1, output_tokens)),
                requested_model=requested,
            )
            if not body.get("stream"):
                self._send_json(
                    200,
                    {
                        "id": message_id,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": blocks,
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": usage,
                    },
                    hydra,
                )
                return
            try:
                self._start_sse(hydra)
                _sse(
                    self.wfile,
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": message_id,
                            "type": "message",
                            "role": "assistant",
                            "model": model,
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": input_tokens, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
                        },
                    },
                )
                _sse(self.wfile, "content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "server_tool_use", "id": tool_id, "name": "web_search", "input": {}}})
                _sse(self.wfile, "content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps({"query": query}, ensure_ascii=False)}})
                _sse(self.wfile, "content_block_stop", {"type": "content_block_stop", "index": 0})
                _sse(self.wfile, "content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "web_search_tool_result", "tool_use_id": tool_id, "content": result_items}})
                _sse(self.wfile, "content_block_stop", {"type": "content_block_stop", "index": 1})
                _sse(self.wfile, "content_block_start", {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}})
                _sse(self.wfile, "content_block_delta", {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": summary}})
                _sse(self.wfile, "content_block_stop", {"type": "content_block_stop", "index": 2})
                _sse(self.wfile, "message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": output_tokens, "server_tool_use": {"web_search_requests": 1}}})
                _sse(self.wfile, "message_stop", {"type": "message_stop"})
                self.close_connection = True
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        # ---- OpenAI Responses with built-in web_search (Codex --search) -------
        def _handle_responses_with_web_search(self, body: Dict[str, Any]) -> None:
            requested = str(body.get("model") or "")
            try:
                model, ctx, out_limit = self._resolved(requested)
            except HydraError as exc:
                self._model_not_found(exc, requested, anthropic=False)
                return
            chat = responses_to_openai_chat(body)
            custom_tools = responses_custom_tool_names(body)
            chat["model"] = model
            messages = chat.setdefault("messages", [])
            if not isinstance(messages, list):
                messages = []
                chat["messages"] = messages
            tools = chat.setdefault("tools", [])
            if not isinstance(tools, list):
                tools = []
                chat["tools"] = tools
            existing_names = set()
            for tool in tools:
                if isinstance(tool, dict):
                    fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
                    if fn.get("name"):
                        existing_names.add(str(fn["name"]))
            search_name = "web_search" if "web_search" not in existing_names else "hydra_web_search"
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": search_name,
                        "description": "Search the live web for current information. Returns result titles, URLs, and snippets.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "The search query."},
                                "allowed_domains": {"type": "array", "items": {"type": "string"}},
                                "blocked_domains": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["query"],
                        },
                    },
                }
            )
            note = f"You can search the live web with the {search_name} tool. Use it for current information, then answer with sources."
            session_key = str(body.get("prompt_cache_key") or body.get("previous_response_id") or "default")
            pending = bridge.take_search(session_key)
            if pending:
                note += "\n\nWeb search results from the previous turn:\n\n" + "\n\n".join(pending)
            if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
                messages[0]["content"] = messages[0]["content"] + "\n\n" + note
            else:
                messages.insert(0, {"role": "system", "content": note})
            raw_max = body.get("max_output_tokens") if isinstance(body.get("max_output_tokens"), int) and body.get("max_output_tokens") > 0 else (body.get("max_tokens") if isinstance(body.get("max_tokens"), int) and body.get("max_tokens") > 0 else out_limit)
            base_out = int(raw_max)
            budget = ctx - max(1, min(base_out, out_limit)) - 64
            compacted = False
            prompt_est = _estimate_openai_tokens(messages, tools)
            if prompt_est > max(1, budget):
                target = max(256, int(max(1, budget) * 0.85))
                comp = compact_openai_conversation(bridge.provider, model, messages, target, bridge.timeout, (ctx, out_limit))
                if comp is None:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_openai_error(400, f"Prompt is larger than model '{model}' context window ({ctx:,} tokens) and automatic compaction failed. Start a new session.", "invalid_request_error")
                    return
                messages[:] = comp
                compacted = True
                tools = chat["tools"]
            search_items: List[Dict[str, Any]] = []
            totals = {"input": 0, "output": 0, "cached": 0}
            last_payload: Optional[Dict[str, Any]] = None
            last_results_text = ""
            final_out = 0
            rounds = 5
            for round_index in range(rounds):
                prompt_est = _estimate_openai_tokens(messages, tools)
                desired_out = _fit_output_tokens(ctx, prompt_est, base_out, out_limit)
                if desired_out <= 0:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_openai_error(400, _context_full_message(model, ctx, prompt_est, compacted), "invalid_request_error")
                    return
                work = copy.deepcopy(chat)
                work["model"] = model
                work["messages"] = copy.deepcopy(messages)
                work["tools"] = copy.deepcopy(tools)
                work["stream"] = False
                work["max_tokens"] = desired_out
                work.pop("max_completion_tokens", None)
                payload, err = self._chat_upstream_json(work, model)
                if payload is None:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_openai_error(502, err or "Upstream error", "upstream_error")
                    return
                parsed_usage = _openai_usage(payload.get("usage"))
                totals["input"] += parsed_usage["input"]
                totals["output"] += parsed_usage["output"]
                totals["cached"] += parsed_usage["cached"]
                final_out = desired_out
                last_payload = payload
                choices = payload.get("choices") or []
                choice = choices[0] if choices and isinstance(choices[0], dict) else {}
                message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                calls = [c for c in (message.get("tool_calls") or []) if isinstance(c, dict)]
                search_calls = [c for c in calls if str(((c.get("function") or {}).get("name")) or "") == search_name]
                other_calls = [c for c in calls if c not in search_calls]

                def execute_search(call: Dict[str, Any]) -> str:
                    fn = call.get("function") or {}
                    raw_args = fn.get("arguments")
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args else (raw_args if isinstance(raw_args, dict) else {})
                    except Exception:
                        args = {}
                    if not isinstance(args, dict):
                        args = {}
                    query = str(args.get("query") or "").strip()
                    allowed = args.get("allowed_domains") if isinstance(args.get("allowed_domains"), list) else None
                    blocked = args.get("blocked_domains") if isinstance(args.get("blocked_domains"), list) else None
                    results = websearch.run_search(query, allowed, blocked) if query else []
                    text = websearch.format_results_text(query, results, max_chars=4000)
                    search_items.append(
                        {
                            "id": f"ws_{uuid.uuid4().hex[:24]}",
                            "type": "web_search_call",
                            "status": "completed",
                            "action": {"type": "search", "query": query},
                        }
                    )
                    return text

                if search_calls and other_calls:
                    # Codex cannot execute web_search itself. Run the search now,
                    # keep the results for the next turn, and let Codex run the
                    # other tool calls in the same response.
                    texts = [execute_search(call) for call in search_calls]
                    bridge.remember_search(session_key, "\n\n".join(t for t in texts if t))
                    try:
                        payload["choices"][0]["message"]["tool_calls"] = other_calls
                    except Exception:
                        pass
                    last_payload = payload
                    break
                if search_calls and not other_calls and round_index < rounds - 1:
                    assistant_msg: Dict[str, Any] = {"role": "assistant", "content": message.get("content"), "tool_calls": search_calls}
                    if message.get("reasoning_content"):
                        assistant_msg["reasoning_content"] = message["reasoning_content"]
                    messages.append(assistant_msg)
                    texts = [execute_search(call) for call in search_calls]
                    for call, text in zip(search_calls, texts):
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(call.get("id") or f"call_{uuid.uuid4().hex[:20]}"),
                                "content": text,
                            }
                        )
                    last_results_text = "\n\n".join(texts)
                    continue
                if search_calls and not other_calls:
                    # Final allowed round still asked for a search: return the results directly.
                    last_payload = {
                        "model": model,
                        "choices": [{"message": {"role": "assistant", "content": last_results_text or "No web results were found."}, "finish_reason": "stop"}],
                        "usage": payload.get("usage"),
                    }
                break
            if last_payload is None:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(502, "Upstream returned no response", "upstream_error")
                return
            usage_override = {
                "input_tokens": totals["input"] or prompt_est,
                "output_tokens": totals["output"],
                "cached_tokens": totals["cached"],
            }
            response = openai_chat_to_responses_response(last_payload, model, extra_items=search_items, usage_override=usage_override, custom_tools=custom_tools)
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, final_out or min(base_out, out_limit), compacted)
            bridge.tracker.record(
                model,
                input_tokens=usage_override["input_tokens"],
                output_tokens=usage_override["output_tokens"],
                cached_tokens=usage_override["cached_tokens"],
                compaction=compacted,
                context_tokens=usage_override["input_tokens"],
                context_limit=ctx,
                max_output=final_out or min(base_out, out_limit),
                requested_model=requested,
            )
            if body.get("stream"):
                try:
                    self._start_sse(hydra, "text/event-stream; charset=utf-8")
                    emit_responses_as_stream(self.wfile, response)
                    self.close_connection = True
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
            else:
                self._send_json(200, response, hydra)

        # ---- Anthropic /v1/messages -----------------------------------------
        def _handle_anthropic(self, body: Dict[str, Any]) -> None:
            requested = str(body.get("model") or "")
            anthropic = True
            try:
                model, ctx, out_limit = self._resolved(requested)
            except HydraError as exc:
                self._model_not_found(exc, requested, anthropic=True)
                return
            web_tool = _anthropic_server_web_tool(body)
            if web_tool is not None:
                self._handle_anthropic_web_search(body, model, requested, ctx, out_limit, web_tool)
                return
            if has_anthropic(bridge.provider):
                self._anthropic_native(body, model, requested, ctx, out_limit)
            else:
                self._anthropic_via_openai(body, model, requested, ctx, out_limit)

        def _anthropic_native(self, body: Dict[str, Any], model: str, requested: str, ctx: int, out_limit: int) -> None:
            work = copy.deepcopy(body)
            work["model"] = model
            prompt_est = estimate_tokens(work)
            raw_max = body.get("max_tokens")
            base_out = raw_max if isinstance(raw_max, int) and raw_max > 0 else out_limit
            desired_out = max(1, min(base_out, out_limit))
            budget = ctx - desired_out - 64
            compacted = False
            if prompt_est > max(1, budget):
                target = max(256, int(max(1, budget) * 0.85))
                comp = compact_anthropic_body(bridge.provider, model, work, target, bridge.timeout, (ctx, out_limit))
                if comp is None:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_error(
                        400,
                        f"Prompt is larger than model '{model}' context window ({ctx:,} tokens) and automatic compaction failed. "
                        "Run /compact or start a new session.",
                        "invalid_request_error",
                    )
                    return
                work = comp
                compacted = True
                prompt_est = estimate_tokens(work)
            desired_out = _fit_output_tokens(ctx, prompt_est, base_out, out_limit)
            if desired_out <= 0:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_error(400, _context_full_message(model, ctx, prompt_est, compacted), "invalid_request_error")
                return
            work["max_tokens"] = desired_out
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, desired_out, compacted)
            want_stream = bool(body.get("stream"))
            url = anthropic_base(bridge.provider) + "/v1/messages"
            query = urllib.parse.urlsplit(self.path).query
            if query:
                url += "?" + query
            extra: Dict[str, str] = {}
            for header in ("anthropic-beta", "anthropic-version"):
                value = self.headers.get(header)
                if value:
                    extra[header] = value
            try:
                upstream, work, upstream_err = self._open_upstream(url, work, "anthropic", want_stream, extra)
            except Exception as exc:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_error(502, f"Cannot reach upstream {url}: {exc}", "api_error", hydra)
                return
            if upstream_err is not None:
                bridge.tracker.record_error(model, requested_model=requested)
                self._upstream_error_body(upstream_err["code"], upstream_err["raw"], upstream_err["content_type"], hydra)
                return
            try:
                content_type = upstream.headers.get("Content-Type") or "application/json"
                if not want_stream:
                    raw = upstream.read()
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:
                        payload = None
                    if isinstance(payload, dict) and payload.get("type") == "error":
                        bridge.tracker.record_error(model, requested_model=requested)
                    elif isinstance(payload, dict):
                        usage = _anthropic_usage(payload.get("usage"))
                        bridge.tracker.record(
                            model,
                            input_tokens=usage["input"] or prompt_est,
                            output_tokens=usage["output"],
                            cached_tokens=usage["cached"],
                            compaction=compacted,
                            context_tokens=usage["input"] or prompt_est,
                            context_limit=ctx,
                            max_output=desired_out,
                            requested_model=requested,
                        )
                    self._send_raw(200, raw, content_type, hydra)
                    return
                if "text/event-stream" in content_type.lower():
                    self._start_sse(hydra, "text/event-stream; charset=utf-8")
                    total_in = 0
                    total_out = 0
                    cached = 0
                    cache_create = 0
                    output_chars = 0
                    while True:
                        line = upstream.readline()
                        if not line:
                            break
                        self.wfile.write(line)
                        self.wfile.flush()
                        text = line.decode("utf-8", "replace").strip()
                        if not text.startswith("data:"):
                            continue
                        payload_text = text[5:].strip()
                        if not payload_text or payload_text == "[DONE]":
                            continue
                        try:
                            event = json.loads(payload_text)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        etype = event.get("type")
                        if etype == "message_start":
                            usage = _anthropic_usage((event.get("message") or {}).get("usage"))
                            total_in = usage["input"] or total_in
                            cached = usage["cached"] or cached
                            cache_create = usage["cache_creation"] or cache_create
                        elif etype == "message_delta":
                            usage = _anthropic_usage(event.get("usage"))
                            if usage["output"]:
                                total_out = usage["output"]
                            if usage["input"]:
                                total_in = max(total_in, usage["input"])
                        elif etype == "content_block_delta":
                            delta = event.get("delta") or {}
                            output_chars += len(str(delta.get("text") or delta.get("thinking") or delta.get("partial_json") or ""))
                    if not total_out:
                        total_out = output_chars // 4 if output_chars else 0
                    bridge.tracker.record(
                        model,
                        input_tokens=total_in or prompt_est,
                        output_tokens=total_out,
                        cached_tokens=cached,
                        compaction=compacted,
                        context_tokens=total_in or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                    self.close_connection = True
                    return
                raw = upstream.read()
                try:
                    payload = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    payload = None
                if isinstance(payload, dict):
                    usage = _anthropic_usage(payload.get("usage"))
                    if payload.get("type") == "error":
                        bridge.tracker.record_error(model, requested_model=requested)
                    else:
                        bridge.tracker.record(
                            model,
                            input_tokens=usage["input"] or prompt_est,
                            output_tokens=usage["output"],
                            cached_tokens=usage["cached"],
                            compaction=compacted,
                            context_tokens=usage["input"] or prompt_est,
                            context_limit=ctx,
                            max_output=desired_out,
                            requested_model=requested,
                        )
                self._send_raw(200, raw, content_type, hydra)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:
                try:
                    if not self.wfile.closed:
                        _sse(self.wfile, "error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})
                except Exception:
                    pass
                self.close_connection = True
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        def _anthropic_via_openai(self, body: Dict[str, Any], model: str, requested: str, ctx: int, out_limit: int) -> None:
            openai_body = anthropic_to_openai_request(body, bridge.provider)
            openai_body["model"] = model
            tools = openai_body.get("tools")
            messages = openai_body.get("messages") or []
            prompt_est = _estimate_openai_tokens(messages, tools)
            raw_max = openai_body.get("max_tokens")
            base_out = raw_max if isinstance(raw_max, int) and raw_max > 0 else out_limit
            desired_out = max(1, min(base_out, out_limit))
            budget = ctx - desired_out - 64
            compacted = False
            if prompt_est > max(1, budget):
                target = max(256, int(max(1, budget) * 0.85))
                comp = compact_openai_conversation(bridge.provider, model, messages, target, bridge.timeout, (ctx, out_limit))
                if comp is None:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_error(
                        400,
                        f"Prompt is larger than model '{model}' context window ({ctx:,} tokens) and automatic compaction failed. "
                        "Run /compact or start a new session.",
                        "invalid_request_error",
                    )
                    return
                openai_body["messages"] = comp
                messages = comp
                compacted = True
                prompt_est = _estimate_openai_tokens(messages, tools)
            desired_out = _fit_output_tokens(ctx, prompt_est, base_out, out_limit)
            if desired_out <= 0:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_error(400, _context_full_message(model, ctx, prompt_est, compacted), "invalid_request_error")
                return
            openai_body["max_tokens"] = desired_out
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, desired_out, compacted)
            want_stream = bool(body.get("stream"))
            url = openai_base(bridge.provider) + "/chat/completions"
            try:
                upstream, openai_body, upstream_err = self._open_upstream(url, openai_body, "openai", want_stream)
            except Exception as exc:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_error(502, f"Cannot reach upstream {url}: {exc}", "api_error", hydra)
                return
            if upstream_err is not None:
                raw = upstream_err["raw"]
                message = raw.decode("utf-8", "replace") or f"Upstream returned HTTP {upstream_err['code']}"
                try:
                    parsed = json.loads(message)
                    err = parsed.get("error") if isinstance(parsed, dict) else None
                    if isinstance(err, dict) and err.get("message"):
                        message = str(err["message"])
                    elif isinstance(err, str):
                        message = err
                except Exception:
                    pass
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_error(upstream_err["code"], message, "upstream_error", hydra)
                return
            try:
                if not want_stream:
                    raw = upstream.read().decode("utf-8", "replace")
                    try:
                        payload = json.loads(raw)
                    except json.JSONDecodeError:
                        self._send_error(502, "Upstream returned non-JSON response", "api_error", hydra)
                        return
                    if not isinstance(payload, dict):
                        self._send_error(502, "Upstream returned an unexpected response", "api_error", hydra)
                        return
                    if payload.get("error"):
                        err = payload["error"]
                        message = err.get("message") if isinstance(err, dict) else str(err)
                        bridge.tracker.record_error(model, requested_model=requested)
                        self._send_error(502, message or "Upstream error", "upstream_error", hydra)
                        return
                    usage = _openai_usage(payload.get("usage"))
                    bridge.tracker.record(
                        model,
                        input_tokens=usage["input"] or prompt_est,
                        output_tokens=usage["output"],
                        cached_tokens=usage["cached"],
                        compaction=compacted,
                        context_tokens=usage["input"] or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                    self._send_json(200, openai_to_anthropic_response(payload, model), hydra)
                    return

                content_type = (upstream.headers.get("Content-Type") or "").lower()
                self._start_sse(hydra)
                if "text/event-stream" in content_type:
                    usage = stream_openai_to_anthropic(upstream, self.wfile, model)
                    out_tokens = usage.get("output_tokens") or 0
                    in_tokens = usage.get("input_tokens") or prompt_est
                    bridge.tracker.record(
                        model,
                        input_tokens=in_tokens,
                        output_tokens=out_tokens,
                        cached_tokens=usage.get("cached_tokens", 0),
                        compaction=compacted,
                        context_tokens=in_tokens,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                else:
                    raw = upstream.read().decode("utf-8", "replace")
                    try:
                        payload = json.loads(raw)
                    except json.JSONDecodeError:
                        payload = None
                    if isinstance(payload, dict) and payload.get("error"):
                        err = payload["error"]
                        message = err.get("message") if isinstance(err, dict) else str(err)
                        bridge.tracker.record_error(model, requested_model=requested)
                        _sse(self.wfile, "error", {"type": "error", "error": {"type": "upstream_error", "message": message}})
                    elif isinstance(payload, dict):
                        usage = _openai_usage(payload.get("usage"))
                        bridge.tracker.record(
                            model,
                            input_tokens=usage["input"] or prompt_est,
                            output_tokens=usage["output"],
                            cached_tokens=usage["cached"],
                            compaction=compacted,
                            context_tokens=usage["input"] or prompt_est,
                            context_limit=ctx,
                            max_output=desired_out,
                            requested_model=requested,
                        )
                        emit_message_as_stream(self.wfile, openai_to_anthropic_response(payload, model))
                    else:
                        bridge.tracker.record_error(model, requested_model=requested)
                        _sse(self.wfile, "error", {"type": "error", "error": {"type": "api_error", "message": "Upstream returned an invalid stream"}})
                self.close_connection = True
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:
                try:
                    _sse(self.wfile, "error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})
                except Exception:
                    pass
                self.close_connection = True
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        # ---- OpenAI /v1/chat/completions ------------------------------------
        def _handle_chat(self, body: Dict[str, Any]) -> None:
            if not has_openai(bridge.provider):
                if has_anthropic(bridge.provider):
                    self._chat_via_anthropic(body)
                    return
                bridge.tracker.record_error("unknown", requested_model=str(body.get("model") or ""))
                self._send_openai_error(400, "Provider has no usable API endpoint.")
                return
            requested = str(body.get("model") or "")
            try:
                model, ctx, out_limit = self._resolved(requested)
            except HydraError as exc:
                self._model_not_found(exc, requested, anthropic=False)
                return
            work = copy.deepcopy(body)
            work["model"] = model
            messages = work.get("messages") or []
            tools = work.get("tools")
            prompt_est = _estimate_openai_tokens(messages, tools)
            has_max_completion = isinstance(work.get("max_completion_tokens"), int) and work.get("max_completion_tokens") > 0
            has_max_tokens = isinstance(work.get("max_tokens"), int) and work.get("max_tokens") > 0
            raw_max = work.get("max_completion_tokens") if has_max_completion else (work.get("max_tokens") if has_max_tokens else out_limit)
            desired_out = max(1, min(int(raw_max), out_limit))
            budget = ctx - desired_out - 64
            compacted = False
            if prompt_est > max(1, budget):
                target = max(256, int(max(1, budget) * 0.85))
                comp = compact_openai_conversation(bridge.provider, model, messages, target, bridge.timeout, (ctx, out_limit))
                if comp is None:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_openai_error(
                        400,
                        f"Prompt is larger than model '{model}' context window ({ctx:,} tokens) and automatic compaction failed. "
                        "Run /compact or start a new session.",
                        "invalid_request_error",
                    )
                    return
                work["messages"] = comp
                messages = comp
                compacted = True
                prompt_est = _estimate_openai_tokens(messages, tools)
            desired_out = _fit_output_tokens(ctx, prompt_est, int(raw_max), out_limit)
            if desired_out <= 0:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(400, _context_full_message(model, ctx, prompt_est, compacted), "invalid_request_error")
                return
            if has_max_completion:
                work["max_completion_tokens"] = desired_out
            if has_max_tokens:
                work["max_tokens"] = desired_out
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, desired_out, compacted)
            want_stream = bool(work.get("stream"))
            url = openai_base(bridge.provider) + "/chat/completions"
            try:
                upstream, work, upstream_err = self._open_upstream(url, work, "openai", want_stream)
            except Exception as exc:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(502, f"Cannot reach upstream {url}: {exc}", "api_error", hydra)
                return
            if upstream_err is not None:
                bridge.tracker.record_error(model, requested_model=requested)
                self._upstream_error_body(upstream_err["code"], upstream_err["raw"], upstream_err["content_type"], hydra)
                return
            try:
                content_type = upstream.headers.get("Content-Type") or "application/json"
                if not want_stream:
                    raw = upstream.read()
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:
                        payload = None
                    if isinstance(payload, dict) and payload.get("error"):
                        bridge.tracker.record_error(model, requested_model=requested)
                    elif isinstance(payload, dict):
                        usage = _openai_usage(payload.get("usage"))
                        bridge.tracker.record(
                            model,
                            input_tokens=usage["input"] or prompt_est,
                            output_tokens=usage["output"],
                            cached_tokens=usage["cached"],
                            compaction=compacted,
                            context_tokens=usage["input"] or prompt_est,
                            context_limit=ctx,
                            max_output=desired_out,
                            requested_model=requested,
                        )
                    self._send_raw(200, raw, content_type, hydra)
                    return
                if "text/event-stream" in content_type.lower():
                    self._start_sse(hydra, "text/event-stream; charset=utf-8")
                    usage_in = 0
                    usage_out = 0
                    cached = 0
                    output_chars = 0
                    while True:
                        raw_line = upstream.readline()
                        if not raw_line:
                            break
                        self.wfile.write(raw_line)
                        self.wfile.flush()
                        text = raw_line.decode("utf-8", "replace").strip()
                        if not text.startswith("data:"):
                            continue
                        payload_text = text[5:].strip()
                        if not payload_text or payload_text == "[DONE]":
                            continue
                        try:
                            event = json.loads(payload_text)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        if isinstance(event.get("usage"), dict):
                            parsed = _openai_usage(event["usage"])
                            usage_in = parsed["input"] or usage_in
                            usage_out = parsed["output"] or usage_out
                            cached = parsed["cached"] or cached
                        for choice in event.get("choices") or []:
                            if not isinstance(choice, dict):
                                continue
                            delta = choice.get("delta") or {}
                            for key in ("content", "reasoning_content", "reasoning"):
                                value = delta.get(key)
                                if isinstance(value, str):
                                    output_chars += len(value)
                            for call in delta.get("tool_calls") or []:
                                fn = (call or {}).get("function") or {}
                                if fn.get("arguments"):
                                    output_chars += len(str(fn["arguments"]))
                    if not usage_out:
                        usage_out = output_chars // 4 if output_chars else 0
                    bridge.tracker.record(
                        model,
                        input_tokens=usage_in or prompt_est,
                        output_tokens=usage_out,
                        cached_tokens=cached,
                        compaction=compacted,
                        context_tokens=usage_in or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                    self.close_connection = True
                    return
                raw = upstream.read()
                try:
                    payload = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    payload = None
                if isinstance(payload, dict):
                    usage = _openai_usage(payload.get("usage"))
                    if payload.get("error"):
                        bridge.tracker.record_error(model, requested_model=requested)
                    else:
                        bridge.tracker.record(
                            model,
                            input_tokens=usage["input"] or prompt_est,
                            output_tokens=usage["output"],
                            cached_tokens=usage["cached"],
                            compaction=compacted,
                            context_tokens=usage["input"] or prompt_est,
                            context_limit=ctx,
                            max_output=desired_out,
                            requested_model=requested,
                        )
                self._send_raw(200, raw, content_type, hydra)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:
                try:
                    self._send_openai_error(502, str(exc), "api_error", hydra)
                except Exception:
                    pass
                self.close_connection = True
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        # ---- OpenAI Responses passthrough -----------------------------------
        def _handle_responses(self, body: Dict[str, Any]) -> None:
            if _has_responses_web_search(body):
                self._handle_responses_with_web_search(body)
                return
            if not has_openai(bridge.provider):
                if has_anthropic(bridge.provider):
                    self._responses_via_anthropic(body)
                    return
                bridge.tracker.record_error("unknown", requested_model=str(body.get("model") or ""))
                self._send_openai_error(400, "Provider has no usable API endpoint.")
                return
            requested = str(body.get("model") or "")
            try:
                model, ctx, out_limit = self._resolved(requested)
            except HydraError as exc:
                self._model_not_found(exc, requested, anthropic=False)
                return
            work = copy.deepcopy(body)
            work["model"] = model
            prompt_est = _estimate_responses_tokens(work)
            raw_max = work.get("max_output_tokens") if isinstance(work.get("max_output_tokens"), int) and work.get("max_output_tokens") > 0 else (work.get("max_tokens") if isinstance(work.get("max_tokens"), int) and work.get("max_tokens") > 0 else out_limit)
            desired_out = _fit_output_tokens(ctx, prompt_est, int(raw_max), out_limit)
            if desired_out <= 0:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(400, _context_full_message(model, ctx, prompt_est, False), "invalid_request_error")
                return
            if isinstance(work.get("max_output_tokens"), int) and work.get("max_output_tokens") > 0:
                work["max_output_tokens"] = desired_out
            if isinstance(work.get("max_tokens"), int) and work.get("max_tokens") > 0:
                work["max_tokens"] = desired_out
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, desired_out, False)
            want_stream = bool(work.get("stream"))
            url = openai_base(bridge.provider) + "/responses"
            try:
                upstream, work, upstream_err = self._open_upstream(url, work, "openai", want_stream, {"OpenAI-Beta": self.headers.get("OpenAI-Beta", "responses=experimental")})
            except Exception as exc:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(502, f"Cannot reach upstream {url}: {exc}", "api_error", hydra)
                return
            if upstream_err is not None:
                bridge.tracker.record_error(model, requested_model=requested)
                self._upstream_error_body(upstream_err["code"], upstream_err["raw"], upstream_err["content_type"], hydra)
                return
            try:
                content_type = upstream.headers.get("Content-Type") or "application/json"
                if not want_stream:
                    raw = upstream.read()
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:
                        payload = None
                    if isinstance(payload, dict):
                        usage = _openai_usage(payload.get("usage"))
                        if payload.get("error") or payload.get("type") == "error":
                            bridge.tracker.record_error(model, requested_model=requested)
                        else:
                            bridge.tracker.record(
                                model,
                                input_tokens=usage["input"] or prompt_est,
                                output_tokens=usage["output"],
                                cached_tokens=usage["cached"],
                                context_tokens=usage["input"] or prompt_est,
                                context_limit=ctx,
                                max_output=desired_out,
                                requested_model=requested,
                            )
                    self._send_raw(200, raw, content_type, hydra)
                    return
                if "text/event-stream" in content_type.lower():
                    self._start_sse(hydra, "text/event-stream; charset=utf-8")
                    usage_in = 0
                    usage_out = 0
                    cached = 0
                    output_chars = 0
                    while True:
                        raw_line = upstream.readline()
                        if not raw_line:
                            break
                        self.wfile.write(raw_line)
                        self.wfile.flush()
                        text = raw_line.decode("utf-8", "replace").strip()
                        if not text.startswith("data:"):
                            continue
                        payload_text = text[5:].strip()
                        if not payload_text or payload_text == "[DONE]":
                            continue
                        try:
                            event = json.loads(payload_text)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        response_obj = event.get("response") if isinstance(event.get("response"), dict) else None
                        usage_obj = event.get("usage") or (response_obj or {}).get("usage")
                        if isinstance(usage_obj, dict):
                            parsed = _openai_usage(usage_obj)
                            usage_in = parsed["input"] or usage_in
                            usage_out = parsed["output"] or usage_out
                            cached = parsed["cached"] or cached
                        delta = event.get("delta")
                        if isinstance(delta, str):
                            output_chars += len(delta)
                    if not usage_out:
                        usage_out = output_chars // 4 if output_chars else 0
                    bridge.tracker.record(
                        model,
                        input_tokens=usage_in or prompt_est,
                        output_tokens=usage_out,
                        cached_tokens=cached,
                        context_tokens=usage_in or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                    self.close_connection = True
                    return
                raw = upstream.read()
                try:
                    payload = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    payload = None
                if isinstance(payload, dict):
                    usage = _openai_usage(payload.get("usage"))
                    if payload.get("error"):
                        bridge.tracker.record_error(model, requested_model=requested)
                    else:
                        bridge.tracker.record(
                            model,
                            input_tokens=usage["input"] or prompt_est,
                            output_tokens=usage["output"],
                            cached_tokens=usage["cached"],
                            context_tokens=usage["input"] or prompt_est,
                            context_limit=ctx,
                            max_output=desired_out,
                            requested_model=requested,
                        )
                self._send_raw(200, raw, content_type, hydra)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:
                try:
                    self._send_openai_error(502, str(exc), "api_error", hydra)
                except Exception:
                    pass
                self.close_connection = True
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        # ---- OpenAI clients against an Anthropic-only provider --------------
        def _chat_via_anthropic(self, body: Dict[str, Any]) -> None:
            requested = str(body.get("model") or "")
            try:
                model, ctx, out_limit = self._resolved(requested)
            except HydraError as exc:
                self._model_not_found(exc, requested, anthropic=False)
                return
            working = copy.deepcopy(body)
            working["model"] = model
            tools = working.get("tools")
            messages = working.get("messages") or []
            prompt_est = _estimate_openai_tokens(messages, tools)
            has_completion = isinstance(working.get("max_completion_tokens"), int) and working.get("max_completion_tokens") > 0
            has_max = isinstance(working.get("max_tokens"), int) and working.get("max_tokens") > 0
            raw_max = working.get("max_completion_tokens") if has_completion else (working.get("max_tokens") if has_max else out_limit)
            base_out = int(raw_max)
            budget = ctx - max(1, min(base_out, out_limit)) - 64
            compacted = False
            if prompt_est > max(1, budget):
                target = max(256, int(max(1, budget) * 0.85))
                comp = compact_openai_conversation(bridge.provider, model, messages, target, bridge.timeout, (ctx, out_limit))
                if comp is None:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_openai_error(
                        400,
                        f"Prompt is larger than model '{model}' context window ({ctx:,} tokens) and automatic compaction failed. Run /compact or start a new session.",
                        "invalid_request_error",
                    )
                    return
                working["messages"] = comp
                messages = comp
                compacted = True
                prompt_est = _estimate_openai_tokens(messages, tools)
            desired_out = _fit_output_tokens(ctx, prompt_est, base_out, out_limit)
            if desired_out <= 0:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(400, _context_full_message(model, ctx, prompt_est, compacted), "invalid_request_error")
                return
            anth = openai_body_to_anthropic(working, bridge.provider)
            anth["model"] = model
            anth["max_tokens"] = desired_out
            want_stream = bool(working.get("stream"))
            anth["stream"] = want_stream
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, desired_out, compacted)
            url = anthropic_base(bridge.provider) + "/v1/messages"
            try:
                upstream, anth, upstream_err = self._open_upstream(url, anth, "anthropic", want_stream)
            except Exception as exc:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(502, f"Cannot reach upstream {url}: {exc}", "api_error", hydra)
                return
            if upstream_err is not None:
                bridge.tracker.record_error(model, requested_model=requested)
                message = _error_message_from_bytes(upstream_err["raw"], upstream_err["code"])
                self._send_openai_error(upstream_err["code"], message, "upstream_error", hydra)
                return
            try:
                if not want_stream:
                    raw = upstream.read()
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        self._send_openai_error(502, "Upstream returned non-JSON response", "api_error", hydra)
                        return
                    if not isinstance(payload, dict) or payload.get("type") == "error" or payload.get("error"):
                        bridge.tracker.record_error(model, requested_model=requested)
                        self._send_openai_error(502, _error_message_from_bytes(raw, 502), "upstream_error", hydra)
                        return
                    usage = _anthropic_usage(payload.get("usage"))
                    bridge.tracker.record(
                        model,
                        input_tokens=usage["input"] or prompt_est,
                        output_tokens=usage["output"],
                        cached_tokens=usage["cached"],
                        compaction=compacted,
                        context_tokens=usage["input"] or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                    self._send_json(200, anthropic_payload_to_openai(payload, model), hydra)
                    return
                content_type = (upstream.headers.get("Content-Type") or "").lower()
                self._start_sse(hydra)
                if "text/event-stream" in content_type:
                    usage = stream_anthropic_to_openai(upstream, self.wfile, model)
                    bridge.tracker.record(
                        model,
                        input_tokens=usage.get("input_tokens") or prompt_est,
                        output_tokens=usage.get("output_tokens") or 0,
                        cached_tokens=usage.get("cached_tokens") or 0,
                        compaction=compacted,
                        context_tokens=usage.get("input_tokens") or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                else:
                    raw = upstream.read().decode("utf-8", "replace")
                    try:
                        payload = json.loads(raw)
                    except json.JSONDecodeError:
                        payload = None
                    if not isinstance(payload, dict) or payload.get("type") == "error" or payload.get("error"):
                        bridge.tracker.record_error(model, requested_model=requested)
                        _emit_openai_sse_error(self.wfile, _error_message_from_bytes(raw.encode("utf-8"), 502))
                    else:
                        usage = _anthropic_usage(payload.get("usage"))
                        bridge.tracker.record(
                            model,
                            input_tokens=usage["input"] or prompt_est,
                            output_tokens=usage["output"],
                            cached_tokens=usage["cached"],
                            compaction=compacted,
                            context_tokens=usage["input"] or prompt_est,
                            context_limit=ctx,
                            max_output=desired_out,
                            requested_model=requested,
                        )
                        converted = anthropic_payload_to_openai(payload, model)
                        choice = (converted.get("choices") or [{}])[0]
                        message = choice.get("message") or {}
                        chunk = {
                            "id": converted.get("id"),
                            "object": "chat.completion.chunk",
                            "created": converted.get("created"),
                            "model": model,
                            "choices": [{"index": 0, "delta": message, "finish_reason": choice.get("finish_reason") or "stop"}],
                            "usage": converted.get("usage"),
                        }
                        _emit_openai_chunk(self.wfile, chunk)
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                self.close_connection = True
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:
                try:
                    self._send_openai_error(502, str(exc), "api_error", hydra)
                except Exception:
                    pass
                self.close_connection = True
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        def _responses_via_anthropic(self, body: Dict[str, Any]) -> None:
            requested = str(body.get("model") or "")
            try:
                model, ctx, out_limit = self._resolved(requested)
            except HydraError as exc:
                self._model_not_found(exc, requested, anthropic=False)
                return
            chat = responses_to_openai_chat(body)
            custom_tools = responses_custom_tool_names(body)
            chat["model"] = model
            messages = chat.get("messages") or []
            tools = chat.get("tools")
            prompt_est = _estimate_openai_tokens(messages, tools)
            raw_max = body.get("max_output_tokens") if isinstance(body.get("max_output_tokens"), int) and body.get("max_output_tokens") > 0 else (body.get("max_tokens") if isinstance(body.get("max_tokens"), int) and body.get("max_tokens") > 0 else out_limit)
            base_out = int(raw_max)
            budget = ctx - max(1, min(base_out, out_limit)) - 64
            compacted = False
            if prompt_est > max(1, budget):
                target = max(256, int(max(1, budget) * 0.85))
                comp = compact_openai_conversation(bridge.provider, model, messages, target, bridge.timeout, (ctx, out_limit))
                if comp is None:
                    bridge.tracker.record_error(model, requested_model=requested)
                    self._send_openai_error(
                        400,
                        f"Prompt is larger than model '{model}' context window ({ctx:,} tokens) and automatic compaction failed. Compact the conversation and try again.",
                        "invalid_request_error",
                    )
                    return
                chat["messages"] = comp
                messages = comp
                compacted = True
                prompt_est = _estimate_openai_tokens(messages, tools)
            desired_out = _fit_output_tokens(ctx, prompt_est, base_out, out_limit)
            if desired_out <= 0:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(400, _context_full_message(model, ctx, prompt_est, compacted), "invalid_request_error")
                return
            chat["max_tokens"] = desired_out
            want_stream = bool(body.get("stream"))
            chat["stream"] = want_stream
            anth = openai_body_to_anthropic(chat, bridge.provider)
            anth["model"] = model
            anth["max_tokens"] = desired_out
            anth["stream"] = want_stream
            hydra = _hydra_headers(bridge.provider_id, requested, model, ctx, desired_out, compacted)
            url = anthropic_base(bridge.provider) + "/v1/messages"
            try:
                upstream, anth, upstream_err = self._open_upstream(url, anth, "anthropic", want_stream)
            except Exception as exc:
                bridge.tracker.record_error(model, requested_model=requested)
                self._send_openai_error(502, f"Cannot reach upstream {url}: {exc}", "api_error", hydra)
                return
            if upstream_err is not None:
                bridge.tracker.record_error(model, requested_model=requested)
                message = _error_message_from_bytes(upstream_err["raw"], upstream_err["code"])
                self._send_openai_error(upstream_err["code"], message, "upstream_error", hydra)
                return
            try:
                if not want_stream:
                    raw = upstream.read()
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        self._send_openai_error(502, "Upstream returned non-JSON response", "api_error", hydra)
                        return
                    if not isinstance(payload, dict) or payload.get("type") == "error" or payload.get("error"):
                        bridge.tracker.record_error(model, requested_model=requested)
                        self._send_openai_error(502, _error_message_from_bytes(raw, 502), "upstream_error", hydra)
                        return
                    usage = _anthropic_usage(payload.get("usage"))
                    bridge.tracker.record(
                        model,
                        input_tokens=usage["input"] or prompt_est,
                        output_tokens=usage["output"],
                        cached_tokens=usage["cached"],
                        compaction=compacted,
                        context_tokens=usage["input"] or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                    self._send_json(200, anthropic_to_responses_response(payload, model, custom_tools=custom_tools), hydra)
                    return
                self._start_sse(hydra, "text/event-stream; charset=utf-8")
                content_type = (upstream.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in content_type:
                    usage = stream_anthropic_to_responses(upstream, self.wfile, model, custom_tools=custom_tools)
                    bridge.tracker.record(
                        model,
                        input_tokens=usage.get("input_tokens") or prompt_est,
                        output_tokens=usage.get("output_tokens") or 0,
                        cached_tokens=usage.get("cached_tokens") or 0,
                        compaction=compacted,
                        context_tokens=usage.get("input_tokens") or prompt_est,
                        context_limit=ctx,
                        max_output=desired_out,
                        requested_model=requested,
                    )
                else:
                    raw = upstream.read().decode("utf-8", "replace")
                    try:
                        payload = json.loads(raw)
                    except json.JSONDecodeError:
                        payload = None
                    if not isinstance(payload, dict) or payload.get("type") == "error" or payload.get("error"):
                        bridge.tracker.record_error(model, requested_model=requested)
                        failed = {"id": f"resp_{uuid.uuid4().hex[:24]}", "object": "response", "status": "failed", "model": model, "output": [], "error": {"code": "upstream_error", "message": _error_message_from_bytes(raw.encode("utf-8"), 502)}}
                        _sse(self.wfile, "response.failed", {"type": "response.failed", "response": failed})
                    else:
                        usage = _anthropic_usage(payload.get("usage"))
                        bridge.tracker.record(
                            model,
                            input_tokens=usage["input"] or prompt_est,
                            output_tokens=usage["output"],
                            cached_tokens=usage["cached"],
                            compaction=compacted,
                            context_tokens=usage["input"] or prompt_est,
                            context_limit=ctx,
                            max_output=desired_out,
                            requested_model=requested,
                        )
                        emit_responses_as_stream(self.wfile, anthropic_to_responses_response(payload, model, custom_tools=custom_tools))
                self.close_connection = True
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:
                try:
                    self._send_openai_error(502, str(exc), "api_error", hydra)
                except Exception:
                    pass
                self.close_connection = True
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

    return Handler
