"""Reverse translations for Anthropic-only providers.

Hydra's gateway always exposes both API families. If a provider only serves
Anthropic /v1/messages, OpenAI chat and OpenAI Responses requests are translated
to Anthropic and translated back, including streaming.
"""

import json
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get("type") in ("text", "input_text", "output_text"):
                    parts.append(str(part.get("text") or ""))
                elif "text" in part:
                    parts.append(str(part.get("text") or ""))
        return "\n".join(p for p in parts if p)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _image_block_from_openai(part: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    raw = part.get("image_url")
    if isinstance(raw, dict):
        url = str(raw.get("url") or "")
    else:
        url = str(raw or "")
    if not url:
        return None
    if url.startswith("data:"):
        try:
            header, data = url.split(",", 1)
            media = header[5:].split(";")[0] or "image/png"
            return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
        except ValueError:
            return None
    return {"type": "image", "source": {"type": "url", "url": url}}


def _tool_result_blocks(value: Any) -> Any:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        blocks: List[Dict[str, Any]] = []
        for part in value:
            if isinstance(part, str):
                blocks.append({"type": "text", "text": part})
            elif isinstance(part, dict):
                if part.get("type") in ("text", "input_text", "output_text"):
                    blocks.append({"type": "text", "text": str(part.get("text") or "")})
                elif part.get("type") == "image_url":
                    image = _image_block_from_openai(part)
                    if image:
                        blocks.append(image)
                elif part.get("type") == "input_image":
                    image = _image_block_from_openai({"image_url": part.get("image_url") or part.get("url")})
                    if image:
                        blocks.append(image)
        if blocks and all(block.get("type") == "text" for block in blocks):
            return "\n".join(str(block.get("text") or "") for block in blocks)
        return blocks
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False)


def openai_to_anthropic_request(body: Dict[str, Any], provider: Dict[str, Any]) -> Dict[str, Any]:
    system_parts: List[str] = []
    messages: List[Dict[str, Any]] = []

    def append_message(role: str, blocks: List[Dict[str, Any]]) -> None:
        if not blocks:
            return
        if messages and messages[-1].get("role") == role and isinstance(messages[-1].get("content"), list):
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": list(blocks)})

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role in ("system", "developer"):
            text = _text_from_content(content)
            if text:
                system_parts.append(text)
            continue
        if role == "tool":
            blocks = [{"type": "tool_result", "tool_use_id": str(msg.get("tool_call_id") or ""), "content": _tool_result_blocks(content)}]
            append_message("user", blocks)
            continue
        if role == "assistant":
            blocks: List[Dict[str, Any]] = []
            text = _text_from_content(content)
            if text:
                blocks.append({"type": "text", "text": text})
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                args = fn.get("arguments")
                if isinstance(args, dict):
                    parsed = args
                else:
                    try:
                        parsed = json.loads(args) if args else {}
                    except (TypeError, json.JSONDecodeError):
                        parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {"value": parsed}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"),
                        "name": str(fn.get("name") or "tool"),
                        "input": parsed,
                    }
                )
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            append_message("assistant", blocks)
            continue
        # user (and any unknown role treated as user content)
        blocks = []
        if isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    blocks.append({"type": "text", "text": part})
                elif isinstance(part, dict):
                    ptype = part.get("type")
                    if ptype in ("text", "input_text", "output_text"):
                        blocks.append({"type": "text", "text": str(part.get("text") or "")})
                    elif ptype == "image_url":
                        image = _image_block_from_openai(part)
                        if image:
                            blocks.append(image)
                    elif ptype == "input_image":
                        image = _image_block_from_openai({"image_url": part.get("image_url") or part.get("url")})
                        if image:
                            blocks.append(image)
        else:
            text = _text_from_content(content)
            if text:
                blocks.append({"type": "text", "text": text})
        append_message("user", blocks)

    req: Dict[str, Any] = {
        "model": body.get("model") or provider.get("model") or "",
        "messages": messages,
        "max_tokens": 4096,
        "stream": bool(body.get("stream")),
    }
    if system_parts:
        req["system"] = "\n\n".join(system_parts)
    max_tokens = body.get("max_tokens")
    if not isinstance(max_tokens, int) or max_tokens <= 0:
        max_tokens = body.get("max_completion_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        req["max_tokens"] = max_tokens
    for key in ("temperature", "top_p"):
        if isinstance(body.get(key), (int, float)):
            req[key] = body[key]
    stop = body.get("stop")
    if isinstance(stop, str) and stop:
        req["stop_sequences"] = [stop]
    elif isinstance(stop, list) and stop:
        req["stop_sequences"] = [str(item) for item in stop if item]

    tools = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if not name:
            continue
        schema = fn.get("parameters") or fn.get("input_schema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        entry: Dict[str, Any] = {"name": str(name), "input_schema": schema}
        if fn.get("description"):
            entry["description"] = str(fn["description"])
        tools.append(entry)
    if tools:
        req["tools"] = tools
        choice = body.get("tool_choice")
        mapped: Optional[Dict[str, Any]] = None
        if choice == "auto":
            mapped = {"type": "auto"}
        elif choice == "required":
            mapped = {"type": "any"}
        elif choice == "none":
            mapped = {"type": "none"}
        elif isinstance(choice, dict):
            if choice.get("type") == "function":
                name = (choice.get("function") or {}).get("name") or choice.get("name")
                if name:
                    mapped = {"type": "tool", "name": str(name)}
            elif choice.get("name"):
                mapped = {"type": "tool", "name": str(choice["name"])}
        if mapped is not None:
            req["tool_choice"] = mapped
    return req


def responses_custom_tool_names(body: Dict[str, Any]) -> set:
    """Names of Responses custom/freeform tools (for example Codex apply_patch)."""
    names = set()
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and str(tool.get("type") or "") == "custom":
            name = tool.get("name") or (tool.get("function") or {}).get("name")
            if name:
                names.add(str(name))
    return names


def _custom_call_input(arguments: Any) -> str:
    """Extract the raw string input for a custom/freeform tool call."""
    if isinstance(arguments, dict):
        raw = arguments.get("input")
        if isinstance(raw, str):
            return raw
        return json.dumps(arguments, ensure_ascii=False)
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except Exception:
            return arguments
        if isinstance(parsed, dict) and isinstance(parsed.get("input"), str):
            return parsed["input"]
        if isinstance(parsed, str):
            return parsed
        return arguments
    return ""


def responses_to_openai_chat(body: Dict[str, Any]) -> Dict[str, Any]:
    """Convert an OpenAI Responses request into an OpenAI chat request."""
    messages: List[Dict[str, Any]] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype in ("function_call", "custom_tool_call"):
                if itype == "custom_tool_call":
                    arguments = json.dumps({"input": _custom_call_input(item.get("input"))}, ensure_ascii=False)
                else:
                    arguments = item.get("arguments") if isinstance(item.get("arguments"), str) else json.dumps(item.get("arguments") or {}, ensure_ascii=False)
                call = {
                    "id": str(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                    "type": "function",
                    "function": {
                        "name": str(item.get("name") or "tool"),
                        "arguments": arguments,
                    },
                }
                if messages and messages[-1].get("role") == "assistant" and messages[-1].get("tool_calls"):
                    messages[-1]["tool_calls"].append(call)
                else:
                    messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
                continue
            if itype in ("function_call_output", "custom_tool_call_output"):
                output = item.get("output")
                if not isinstance(output, str):
                    output = _text_from_content(output) or json.dumps(output, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": str(item.get("call_id") or ""), "content": output})
                continue
            if itype == "reasoning":
                continue
            role = item.get("role")
            if role:
                role = "system" if role == "developer" else str(role)
                content = item.get("content")
                if isinstance(content, list):
                    parts = []
                    for part in content:
                        if isinstance(part, str):
                            parts.append({"type": "text", "text": part})
                        elif isinstance(part, dict):
                            ptype = part.get("type")
                            if ptype in ("input_text", "output_text", "text"):
                                parts.append({"type": "text", "text": str(part.get("text") or "")})
                            elif ptype == "input_image":
                                raw_url = part.get("image_url")
                                if isinstance(raw_url, dict):
                                    raw_url = raw_url.get("url")
                                if raw_url:
                                    parts.append({"type": "image_url", "image_url": {"url": str(raw_url)}})
                    if role == "system":
                        messages.append({"role": "system", "content": "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")})
                    elif parts and any(p.get("type") == "image_url" for p in parts):
                        messages.append({"role": role, "content": parts})
                    else:
                        messages.append({"role": role, "content": "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")})
                else:
                    messages.append({"role": role, "content": _text_from_content(content)})

    tools: List[Dict[str, Any]] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        ttype = tool.get("type")
        if ttype and ttype not in ("function", "custom"):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if not name:
            continue
        if ttype == "custom":
            # Responses freeform tools (Codex apply_patch) take one raw string.
            # Expose that as a normal function with an `input` string field so
            # every OpenAI/Anthropic chat backend can call it.
            parameters = {
                "type": "object",
                "properties": {"input": {"type": "string", "description": "Complete raw input for this tool."}},
                "required": ["input"],
            }
            description = str(fn.get("description") or "")
            description = (description + "\n\nProvide the complete raw tool input in the `input` string field.").strip()
            entry: Dict[str, Any] = {"name": str(name), "parameters": parameters, "description": description}
        else:
            entry = {"name": str(name), "parameters": fn.get("parameters") or {"type": "object", "properties": {}}}
            if fn.get("description"):
                entry["description"] = str(fn["description"])
        tools.append({"type": "function", "function": entry})

    chat: Dict[str, Any] = {
        "model": body.get("model") or "",
        "messages": messages,
        "stream": bool(body.get("stream")),
    }
    max_out = body.get("max_output_tokens")
    if isinstance(max_out, int) and max_out > 0:
        chat["max_tokens"] = max_out
    elif isinstance(body.get("max_tokens"), int) and body.get("max_tokens") > 0:
        chat["max_tokens"] = body["max_tokens"]
    for key in ("temperature", "top_p"):
        if isinstance(body.get(key), (int, float)):
            chat[key] = body[key]
    if tools:
        chat["tools"] = tools
        choice = body.get("tool_choice")
        if isinstance(choice, str):
            chat["tool_choice"] = choice
        elif isinstance(choice, dict):
            if choice.get("type") == "function":
                name = (choice.get("function") or {}).get("name") or choice.get("name")
                if name:
                    chat["tool_choice"] = {"type": "function", "function": {"name": str(name)}}
            elif choice.get("name"):
                chat["tool_choice"] = {"type": "function", "function": {"name": str(choice["name"])}}
    return chat


def _usage_from_anthropic(usage: Any) -> Dict[str, int]:
    if not isinstance(usage, dict):
        return {"input": 0, "output": 0, "cached": 0}
    raw_input = int(usage.get("input_tokens") or 0)
    cached = int(usage.get("cache_read_input_tokens") or 0)
    cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
    return {
        "input": raw_input + cached + cache_creation,
        "output": int(usage.get("output_tokens") or 0),
        "cached": cached,
    }


_ANTHROPIC_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


def anthropic_to_openai_response(payload: Dict[str, Any], model: str) -> Dict[str, Any]:
    content = payload.get("content") or []
    text_parts: List[str] = []
    reasoning_parts: List[str] = []
    tool_calls: List[Dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text_parts.append(str(block.get("text") or ""))
        elif btype == "thinking":
            if block.get("thinking"):
                reasoning_parts.append(str(block.get("thinking") or ""))
        elif btype == "tool_use":
            tool_calls.append(
                {
                    "id": str(block.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"),
                    "type": "function",
                    "function": {
                        "name": str(block.get("name") or "tool"),
                        "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                    },
                }
            )
    message: Dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = tool_calls
        if not message["content"]:
            message["content"] = None
    usage = _usage_from_anthropic(payload.get("usage"))
    openai_usage: Dict[str, Any] = {
        "prompt_tokens": usage["input"],
        "completion_tokens": usage["output"],
        "total_tokens": usage["input"] + usage["output"],
    }
    if usage["cached"]:
        openai_usage["prompt_tokens_details"] = {"cached_tokens": usage["cached"]}
    return {
        "id": str(payload.get("id") or f"chatcmpl-{uuid.uuid4().hex[:24]}"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": str(payload.get("model") or model),
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": _ANTHROPIC_FINISH.get(str(payload.get("stop_reason") or "end_turn"), "stop"),
            }
        ],
        "usage": openai_usage,
    }


def _emit_openai_chunk(wfile: Any, payload: Dict[str, Any]) -> None:
    wfile.write(("data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode("utf-8"))
    wfile.flush()


def stream_anthropic_to_openai(lines: Iterable[bytes], wfile: Any, model: str) -> Dict[str, int]:
    """Translate an Anthropic SSE stream into OpenAI chat-completion chunks."""
    message_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    tool_indexes: Dict[int, int] = {}
    next_tool = 0
    finish_reason: Optional[str] = None
    started = False

    def emit(delta: Dict[str, Any], finish: Optional[str] = None, with_usage: bool = False) -> None:
        payload: Dict[str, Any] = {
            "id": message_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if with_usage:
            payload["usage"] = {
                "prompt_tokens": usage["input_tokens"],
                "completion_tokens": usage["output_tokens"],
                "total_tokens": usage["input_tokens"] + usage["output_tokens"],
            }
        _emit_openai_chunk(wfile, payload)

    for raw_line in lines:
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", "replace").strip() if isinstance(raw_line, bytes) else str(raw_line).strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "message_start":
            parsed = _usage_from_anthropic((event.get("message") or {}).get("usage"))
            usage["input_tokens"] = parsed["input"] or usage["input_tokens"]
            usage["cached_tokens"] = parsed["cached"] or usage["cached_tokens"]
            if not started:
                emit({"role": "assistant", "content": ""})
                started = True
        elif etype == "content_block_start":
            block = event.get("content_block") or {}
            btype = block.get("type")
            block_index = int(event.get("index") or 0)
            if btype == "tool_use":
                tool_index = next_tool
                next_tool += 1
                tool_indexes[block_index] = tool_index
                emit(
                    {
                        "tool_calls": [
                            {
                                "index": tool_index,
                                "id": str(block.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"),
                                "type": "function",
                                "function": {"name": str(block.get("name") or "tool"), "arguments": ""},
                            }
                        ]
                    }
                )
        elif etype == "content_block_delta":
            delta = event.get("delta") or {}
            dtype = delta.get("type")
            block_index = int(event.get("index") or 0)
            if dtype == "text_delta" and delta.get("text"):
                emit({"content": str(delta["text"])})
            elif dtype == "thinking_delta" and delta.get("thinking"):
                emit({"reasoning_content": str(delta["thinking"])})
            elif dtype == "input_json_delta" and delta.get("partial_json"):
                tool_index = tool_indexes.get(block_index)
                if tool_index is not None:
                    emit({"tool_calls": [{"index": tool_index, "function": {"arguments": str(delta["partial_json"])}}]})
        elif etype == "message_delta":
            delta = event.get("delta") or {}
            if delta.get("stop_reason"):
                finish_reason = _ANTHROPIC_FINISH.get(str(delta["stop_reason"]), "stop")
            parsed = _usage_from_anthropic({"output_tokens": (event.get("usage") or {}).get("output_tokens")})
            if parsed["output"]:
                usage["output_tokens"] = parsed["output"]
        elif etype == "error":
            err = event.get("error") or {}
            emit({"content": ""}, finish="stop")
            if not started:
                started = True
            _emit_openai_chunk(wfile, {"error": {"message": str(err.get("message") or "upstream error"), "type": str(err.get("type") or "api_error")}})
            break
    if not started:
        emit({"role": "assistant", "content": ""})
    emit({}, finish=finish_reason or "stop", with_usage=True)
    wfile.write(b"data: [DONE]\n\n")
    wfile.flush()
    return usage


def _usage_from_openai_chat(usage: Any) -> Dict[str, int]:
    if not isinstance(usage, dict):
        return {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    cached = 0
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
    if isinstance(details, dict):
        cached = int(details.get("cached_tokens") or 0)
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "cached_tokens": cached}


def openai_chat_to_responses_response(
    payload: Dict[str, Any],
    model: str,
    extra_items: Optional[List[Dict[str, Any]]] = None,
    usage_override: Optional[Dict[str, int]] = None,
    custom_tools: Optional[set] = None,
) -> Dict[str, Any]:
    """Convert an OpenAI Chat Completions response into a Responses object."""
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    output: List[Dict[str, Any]] = []
    for item in extra_items or []:
        if isinstance(item, dict):
            output.append(item)
    choices = payload.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    tool_items: List[Dict[str, Any]] = []
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        output.append(
            {
                "id": f"rs_{uuid.uuid4().hex[:24]}",
                "type": "reasoning",
                "status": "completed",
                "summary": [{"type": "summary_text", "text": reasoning}],
            }
        )
    content = message.get("content")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") in ("text", "output_text")
        )
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args or {}, ensure_ascii=False)
        call_name = str(fn.get("name") or "tool")
        call_id = str(call.get("id") or f"call_{uuid.uuid4().hex[:20]}")
        if custom_tools and call_name in custom_tools:
            tool_items.append(
                {
                    "id": f"ctc_{uuid.uuid4().hex[:24]}",
                    "type": "custom_tool_call",
                    "status": "completed",
                    "call_id": call_id,
                    "name": call_name,
                    "input": _custom_call_input(args),
                }
            )
        else:
            tool_items.append(
                {
                    "id": f"fc_{uuid.uuid4().hex[:24]}",
                    "type": "function_call",
                    "status": "completed",
                    "arguments": args,
                    "call_id": call_id,
                    "name": call_name,
                }
            )
    if text or not tool_items:
        output.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        )
    output.extend(tool_items)
    usage = usage_override if usage_override is not None else _usage_from_openai_chat(payload.get("usage"))
    return _responses_base(str(payload.get("model") or model), response_id, "completed", output, usage)


def _responses_usage(usage: Dict[str, int]) -> Dict[str, Any]:
    total = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    result: Dict[str, Any] = {
        "input_tokens": int(usage.get("input_tokens", 0)),
        "output_tokens": int(usage.get("output_tokens", 0)),
        "total_tokens": int(total),
    }
    if usage.get("cached_tokens"):
        result["input_tokens_details"] = {"cached_tokens": int(usage["cached_tokens"])}
    return result


def _responses_base(model: str, response_id: str, status: str, output: List[Dict[str, Any]], usage: Dict[str, int]) -> Dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "model": model,
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": _responses_usage(usage) if status == "completed" else None,
    }


def anthropic_to_responses_response(payload: Dict[str, Any], model: str, custom_tools: Optional[set] = None) -> Dict[str, Any]:
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    output: List[Dict[str, Any]] = []
    text_parts: List[str] = []
    reasoning_parts: List[str] = []
    tool_items: List[Dict[str, Any]] = []
    for block in payload.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "thinking" and block.get("thinking"):
            reasoning_parts.append(str(block.get("thinking") or ""))
        elif btype == "text" and block.get("text"):
            text_parts.append(str(block.get("text") or ""))
        elif btype == "tool_use":
            tool_id = str(block.get("id") or f"toolu_{uuid.uuid4().hex[:20]}")
            tool_name = str(block.get("name") or "tool")
            tool_input = block.get("input") or {}
            if custom_tools and tool_name in custom_tools:
                tool_items.append(
                    {
                        "id": f"ctc_{uuid.uuid4().hex[:24]}",
                        "type": "custom_tool_call",
                        "status": "completed",
                        "call_id": tool_id,
                        "name": tool_name,
                        "input": _custom_call_input(tool_input),
                    }
                )
            else:
                tool_items.append(
                    {
                        "id": f"fc_{uuid.uuid4().hex[:24]}",
                        "type": "function_call",
                        "status": "completed",
                        "arguments": json.dumps(tool_input, ensure_ascii=False),
                        "call_id": tool_id,
                        "name": tool_name,
                    }
                )
    if reasoning_parts:
        output.append(
            {
                "id": f"rs_{uuid.uuid4().hex[:24]}",
                "type": "reasoning",
                "status": "completed",
                "summary": [{"type": "summary_text", "text": "".join(reasoning_parts)}],
            }
        )
    if "".join(text_parts) or not tool_items:
        output.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "".join(text_parts), "annotations": []}],
            }
        )
    output.extend(tool_items)
    usage = _usage_from_anthropic(payload.get("usage"))
    return _responses_base(str(payload.get("model") or model), response_id, "completed", output, usage)


def _emit_sse_event(wfile: Any, event_type: str, payload: Dict[str, Any]) -> None:
    wfile.write(("event: " + event_type + "\ndata: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode("utf-8"))
    wfile.flush()


def emit_responses_as_stream(wfile: Any, response: Dict[str, Any]) -> None:
    """Emit a completed Responses object as the created/item/completed stream."""
    base = dict(response)
    base["status"] = "in_progress"
    base["output"] = []
    base["usage"] = None
    _emit_sse_event(wfile, "response.created", {"type": "response.created", "response": base})
    for index, item in enumerate(response.get("output") or []):
        if item.get("type") == "custom_tool_call":
            raw_input = str(item.get("input") or "")
            added_item = {**item, "status": "in_progress", "input": ""}
            _emit_sse_event(wfile, "response.output_item.added", {"type": "response.output_item.added", "output_index": index, "item": added_item})
            _emit_sse_event(wfile, "response.custom_tool_call_input.delta", {"type": "response.custom_tool_call_input.delta", "item_id": item.get("id"), "output_index": index, "delta": raw_input})
            _emit_sse_event(wfile, "response.custom_tool_call_input.done", {"type": "response.custom_tool_call_input.done", "item_id": item.get("id"), "output_index": index, "input": raw_input})
        elif item.get("type") == "web_search_call":
            # Codex renders one search line per item event; emit only added so
            # the transcript stays clean without duplicate query lines.
            _emit_sse_event(wfile, "response.output_item.added", {"type": "response.output_item.added", "output_index": index, "item": item})
        else:
            _emit_sse_event(wfile, "response.output_item.added", {"type": "response.output_item.added", "output_index": index, "item": item})
        if item.get("type") == "message":
            for content_index, part in enumerate(item.get("content") or []):
                if part.get("type") == "output_text":
                    _emit_sse_event(wfile, "response.output_text.delta", {"type": "response.output_text.delta", "item_id": item.get("id"), "output_index": index, "content_index": content_index, "delta": part.get("text") or ""})
        if item.get("type") != "web_search_call":
            _emit_sse_event(wfile, "response.output_item.done", {"type": "response.output_item.done", "output_index": index, "item": item})
    _emit_sse_event(wfile, "response.completed", {"type": "response.completed", "response": response})


def stream_anthropic_to_responses(lines: Iterable[bytes], wfile: Any, model: str, custom_tools: Optional[set] = None) -> Dict[str, int]:
    """Translate an Anthropic SSE stream into OpenAI Responses SSE events."""
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
    output: List[Dict[str, Any]] = []
    output_index = 0
    text_item: Optional[Dict[str, Any]] = None
    text_parts: List[str] = []
    text_index: Optional[int] = None
    tool_states: Dict[int, Dict[str, Any]] = {}
    reasoning_states: Dict[int, Dict[str, Any]] = {}
    created_sent = False

    def ensure_created() -> None:
        nonlocal created_sent
        if created_sent:
            return
        created_sent = True
        base = _responses_base(model, response_id, "in_progress", [], {})
        _emit_sse_event(wfile, "response.created", {"type": "response.created", "response": base})

    def close_text() -> None:
        nonlocal text_item, text_parts, text_index
        if text_item is None:
            return
        text = "".join(text_parts)
        item = {
            "id": text_item["id"],
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        _emit_sse_event(wfile, "response.output_text.done", {"type": "response.output_text.done", "item_id": item["id"], "output_index": text_index, "content_index": 0, "text": text})
        _emit_sse_event(wfile, "response.content_part.done", {"type": "response.content_part.done", "item_id": item["id"], "output_index": text_index, "content_index": 0, "part": item["content"][0]})
        _emit_sse_event(wfile, "response.output_item.done", {"type": "response.output_item.done", "output_index": text_index, "item": item})
        output.append(item)
        text_item = None
        text_parts = []
        text_index = None

    def close_tool(block_index: int) -> None:
        state = tool_states.pop(block_index, None)
        if not state:
            return
        raw_args = "".join(state["args"])
        if custom_tools and state["name"] in custom_tools:
            item = {
                "id": state["id"],
                "type": "custom_tool_call",
                "status": "completed",
                "call_id": state["call_id"],
                "name": state["name"],
                "input": _custom_call_input(raw_args),
            }
            _emit_sse_event(wfile, "response.custom_tool_call_input.done", {"type": "response.custom_tool_call_input.done", "item_id": item["id"], "output_index": state["output_index"], "input": item["input"]})
        else:
            item = {
                "id": state["id"],
                "type": "function_call",
                "status": "completed",
                "arguments": raw_args,
                "call_id": state["call_id"],
                "name": state["name"],
            }
            _emit_sse_event(wfile, "response.function_call_arguments.done", {"type": "response.function_call_arguments.done", "item_id": item["id"], "output_index": state["output_index"], "name": item["name"], "arguments": item["arguments"]})
        _emit_sse_event(wfile, "response.output_item.done", {"type": "response.output_item.done", "output_index": state["output_index"], "item": item})
        output.append(item)

    def close_reasoning(block_index: int) -> None:
        state = reasoning_states.pop(block_index, None)
        if not state:
            return
        text = "".join(state["parts"])
        item = {
            "id": state["id"],
            "type": "reasoning",
            "status": "completed",
            "summary": [{"type": "summary_text", "text": text}],
        }
        _emit_sse_event(wfile, "response.reasoning_summary_text.done", {"type": "response.reasoning_summary_text.done", "item_id": item["id"], "output_index": state["output_index"], "summary_index": 0, "text": text})
        _emit_sse_event(wfile, "response.output_item.done", {"type": "response.output_item.done", "output_index": state["output_index"], "item": item})
        output.append(item)

    for raw_line in lines:
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", "replace").strip() if isinstance(raw_line, bytes) else str(raw_line).strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "message_start":
            ensure_created()
            parsed = _usage_from_anthropic((event.get("message") or {}).get("usage"))
            usage["input_tokens"] = parsed["input"] or usage["input_tokens"]
            usage["cached_tokens"] = parsed["cached"] or usage["cached_tokens"]
        elif etype == "content_block_start":
            ensure_created()
            block = event.get("content_block") or {}
            btype = block.get("type")
            block_index = int(event.get("index") or 0)
            if btype == "text":
                if text_item is None:
                    text_index = output_index
                    output_index += 1
                    text_item = {"id": f"msg_{uuid.uuid4().hex[:24]}"}
                    added_item = {"id": text_item["id"], "type": "message", "status": "in_progress", "role": "assistant", "content": []}
                    _emit_sse_event(wfile, "response.output_item.added", {"type": "response.output_item.added", "output_index": text_index, "item": added_item})
                    _emit_sse_event(wfile, "response.content_part.added", {"type": "response.content_part.added", "item_id": text_item["id"], "output_index": text_index, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}})
            elif btype == "thinking":
                if block_index not in reasoning_states:
                    idx = output_index
                    output_index += 1
                    item_id = f"rs_{uuid.uuid4().hex[:24]}"
                    reasoning_states[block_index] = {"id": item_id, "output_index": idx, "parts": []}
                    added_item = {"id": item_id, "type": "reasoning", "status": "in_progress", "summary": []}
                    _emit_sse_event(wfile, "response.output_item.added", {"type": "response.output_item.added", "output_index": idx, "item": added_item})
            elif btype == "tool_use":
                close_text()
                idx = output_index
                output_index += 1
                is_custom = bool(custom_tools and str(block.get("name") or "tool") in custom_tools)
                item_id = f"{'ctc' if is_custom else 'fc'}_{uuid.uuid4().hex[:24]}"
                call_id = str(block.get("id") or f"toolu_{uuid.uuid4().hex[:20]}")
                name = str(block.get("name") or "tool")
                tool_states[block_index] = {"id": item_id, "output_index": idx, "call_id": call_id, "name": name, "args": [], "custom": is_custom}
                if is_custom:
                    added_item = {"id": item_id, "type": "custom_tool_call", "status": "in_progress", "input": "", "call_id": call_id, "name": name}
                else:
                    added_item = {"id": item_id, "type": "function_call", "status": "in_progress", "arguments": "", "call_id": call_id, "name": name}
                _emit_sse_event(wfile, "response.output_item.added", {"type": "response.output_item.added", "output_index": idx, "item": added_item})
        elif etype == "content_block_delta":
            ensure_created()
            delta = event.get("delta") or {}
            dtype = delta.get("type")
            block_index = int(event.get("index") or 0)
            if dtype == "text_delta" and delta.get("text"):
                if text_item is None:
                    text_index = output_index
                    output_index += 1
                    text_item = {"id": f"msg_{uuid.uuid4().hex[:24]}"}
                    added_item = {"id": text_item["id"], "type": "message", "status": "in_progress", "role": "assistant", "content": []}
                    _emit_sse_event(wfile, "response.output_item.added", {"type": "response.output_item.added", "output_index": text_index, "item": added_item})
                    _emit_sse_event(wfile, "response.content_part.added", {"type": "response.content_part.added", "item_id": text_item["id"], "output_index": text_index, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}})
                text = str(delta["text"])
                text_parts.append(text)
                _emit_sse_event(wfile, "response.output_text.delta", {"type": "response.output_text.delta", "item_id": text_item["id"], "output_index": text_index, "content_index": 0, "delta": text})
            elif dtype == "thinking_delta" and delta.get("thinking"):
                state = reasoning_states.get(block_index)
                if state:
                    text = str(delta["thinking"])
                    state["parts"].append(text)
                    _emit_sse_event(wfile, "response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "item_id": state["id"], "output_index": state["output_index"], "summary_index": 0, "delta": text})
            elif dtype == "input_json_delta" and delta.get("partial_json"):
                state = tool_states.get(block_index)
                if state:
                    partial = str(delta["partial_json"])
                    state["args"].append(partial)
                    if state.get("custom"):
                        _emit_sse_event(wfile, "response.custom_tool_call_input.delta", {"type": "response.custom_tool_call_input.delta", "item_id": state["id"], "output_index": state["output_index"], "delta": partial})
                    else:
                        _emit_sse_event(wfile, "response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "item_id": state["id"], "output_index": state["output_index"], "delta": partial})
        elif etype == "content_block_stop":
            block_index = int(event.get("index") or 0)
            if block_index in tool_states:
                close_tool(block_index)
            elif block_index in reasoning_states:
                close_reasoning(block_index)
            elif text_item is not None:
                close_text()
        elif etype == "message_delta":
            parsed = _usage_from_anthropic({"output_tokens": (event.get("usage") or {}).get("output_tokens")})
            if parsed["output"]:
                usage["output_tokens"] = parsed["output"]
        elif etype == "error":
            ensure_created()
            err = event.get("error") or {}
            base = _responses_base(model, response_id, "failed", output, usage)
            base["error"] = {"code": str(err.get("type") or "api_error"), "message": str(err.get("message") or "upstream error")}
            _emit_sse_event(wfile, "response.failed", {"type": "response.failed", "response": base})
            return usage
    ensure_created()
    close_text()
    for block_index in list(tool_states):
        close_tool(block_index)
    for block_index in list(reasoning_states):
        close_reasoning(block_index)
    final = _responses_base(model, response_id, "completed", output, usage)
    _emit_sse_event(wfile, "response.completed", {"type": "response.completed", "response": final})
    return usage
