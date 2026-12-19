"""Gemini API compatibility for the Hydra gateway.

Antigravity CLI (``agy``) speaks the Gemini ``generateContent`` /
``streamGenerateContent`` RPCs. Hydra translates those requests to OpenAI Chat
Completions (and from there to Anthropic when the provider is Anthropic-only),
then translates the response or SSE stream back into Gemini format.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple


def _text_from_parts(parts: Any) -> str:
    if not isinstance(parts, list):
        return ""
    texts: List[str] = []
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(part["text"])
    return "\n".join(t for t in texts if t)


def _parse_args(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return {}


def _tool_response_content(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, dict) and set(response.keys()) == {"output"} and isinstance(response.get("output"), str):
        return response["output"]
    if response is None:
        return ""
    return json.dumps(response, ensure_ascii=False)


def gemini_to_openai_request(body: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a Gemini generateContent body into an OpenAI chat body."""
    messages: List[Dict[str, Any]] = []

    system_instruction = body.get("systemInstruction") or body.get("system_instruction")
    system_text = _text_from_parts((system_instruction or {}).get("parts") if isinstance(system_instruction, dict) else None)
    if system_text:
        messages.append({"role": "system", "content": system_text})

    call_ids: Dict[str, List[str]] = {}

    def next_call_id(name: str, explicit: Any = None) -> str:
        if explicit:
            return str(explicit)
        queue = call_ids.setdefault(name, [])
        if queue:
            return queue.pop(0)
        return f"call_{uuid.uuid4().hex[:20]}"

    for item in body.get("contents") or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user")
        parts = item.get("parts") if isinstance(item.get("parts"), list) else []
        tool_messages: List[Dict[str, Any]] = []
        text_parts: List[str] = []
        reasoning_parts: List[str] = []
        content_parts: List[Dict[str, Any]] = []
        tool_calls: List[Dict[str, Any]] = []

        for part in parts:
            if not isinstance(part, dict):
                if isinstance(part, str):
                    text_parts.append(part)
                continue
            if "functionCall" in part or "function_call" in part:
                call = part.get("functionCall") or part.get("function_call") or {}
                name = str(call.get("name") or "tool")
                call_id = str(call.get("id") or f"call_{uuid.uuid4().hex[:20]}")
                call_ids.setdefault(name, []).append(call_id)
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                    }
                )
                continue
            if "functionResponse" in part or "function_response" in part:
                result = part.get("functionResponse") or part.get("function_response") or {}
                name = str(result.get("name") or "tool")
                call_id = next_call_id(name, result.get("id"))
                tool_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": _tool_response_content(result.get("response")),
                    }
                )
                continue
            if isinstance(part.get("text"), str):
                if part.get("thought"):
                    reasoning_parts.append(part["text"])
                else:
                    text_parts.append(part["text"])
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                if mime.startswith("image/"):
                    content_parts.append(
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{inline['data']}"}}
                    )
                continue
            file_data = part.get("fileData") or part.get("file_data")
            if isinstance(file_data, dict) and file_data.get("fileUri"):
                text_parts.append(f"[file: {file_data.get('fileUri')}]")

        if role == "model":
            content: Any = "\n".join(text_parts) or None
            message: Dict[str, Any] = {"role": "assistant", "content": content}
            if reasoning_parts:
                message["reasoning_content"] = "\n".join(reasoning_parts)
            if tool_calls:
                message["tool_calls"] = tool_calls
            if content or reasoning_parts or tool_calls:
                messages.append(message)
            # Antigravity/Gemini clients can send functionResponse turns with
            # role "model"; always turn them into OpenAI tool messages.
            if tool_messages:
                messages.extend(tool_messages)
            continue

        # user turns: tool results first, then any text/images.
        messages.extend(tool_messages)
        if content_parts or text_parts:
            if content_parts:
                parts_out: List[Dict[str, Any]] = []
                if text_parts:
                    parts_out.append({"type": "text", "text": "\n".join(text_parts)})
                parts_out.extend(content_parts)
                messages.append({"role": "user", "content": parts_out})
            else:
                messages.append({"role": "user", "content": "\n".join(text_parts)})

    tools: List[Dict[str, Any]] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        declarations = tool.get("functionDeclarations") or tool.get("function_declarations") or []
        if not isinstance(declarations, list):
            continue
        for decl in declarations:
            if not isinstance(decl, dict):
                continue
            name = decl.get("name")
            if not name:
                continue
            parameters = (
                decl.get("parametersJsonSchema")
                or decl.get("parameters_json_schema")
                or decl.get("parameters")
                or {"type": "object", "properties": {}}
            )
            if not isinstance(parameters, dict):
                parameters = {"type": "object", "properties": {}}
            fn: Dict[str, Any] = {"name": str(name), "parameters": parameters}
            if decl.get("description"):
                fn["description"] = str(decl["description"])
            tools.append({"type": "function", "function": fn})

    chat: Dict[str, Any] = {"model": "", "messages": messages}
    generation = body.get("generationConfig") or body.get("generation_config") or {}
    if isinstance(generation, dict):
        if isinstance(generation.get("maxOutputTokens"), int) and generation["maxOutputTokens"] > 0:
            chat["max_tokens"] = generation["maxOutputTokens"]
        elif isinstance(generation.get("max_output_tokens"), int) and generation["max_output_tokens"] > 0:
            chat["max_tokens"] = generation["max_output_tokens"]
        for gkey, okey in (
            ("temperature", "temperature"),
            ("topP", "top_p"),
            ("top_p", "top_p"),
            ("presencePenalty", "presence_penalty"),
            ("frequencyPenalty", "frequency_penalty"),
        ):
            value = generation.get(gkey)
            if isinstance(value, (int, float)) and okey not in chat:
                chat[okey] = value
        stop = generation.get("stopSequences") or generation.get("stop_sequences")
        if isinstance(stop, list) and stop:
            chat["stop"] = stop
    if tools:
        chat["tools"] = tools
        tool_config = body.get("toolConfig") or body.get("tool_config") or {}
        try:
            mode = str(((tool_config or {}).get("functionCallingConfig") or (tool_config or {}).get("function_calling_config") or {}).get("mode") or "").upper()
        except Exception:
            mode = ""
        if mode == "NONE":
            chat["tool_choice"] = "none"
        elif mode == "ANY":
            chat["tool_choice"] = "required"
        elif mode == "AUTO":
            chat["tool_choice"] = "auto"
    return chat


def _usage_from_openai(usage: Any) -> Dict[str, int]:
    if not isinstance(usage, dict):
        return {"input": 0, "output": 0, "cached": 0}
    input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    cached = 0
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
    if isinstance(details, dict):
        cached = int(details.get("cached_tokens") or 0)
    return {"input": input_tokens, "output": output_tokens, "cached": cached}


def _gemini_usage(usage: Dict[str, int]) -> Dict[str, int]:
    payload: Dict[str, int] = {
        "promptTokenCount": int(usage.get("input") or 0),
        "candidatesTokenCount": int(usage.get("output") or 0),
        "totalTokenCount": int(usage.get("input") or 0) + int(usage.get("output") or 0),
    }
    if usage.get("cached"):
        payload["cachedContentTokenCount"] = int(usage["cached"])
    return payload


_GEMINI_FINISH = {
    "stop": "STOP",
    "length": "MAX_TOKENS",
    "tool_calls": "STOP",
    "function_call": "STOP",
    "content_filter": "SAFETY",
    "safety": "SAFETY",
    None: "STOP",
}


def openai_to_gemini_response(payload: Dict[str, Any], model: str) -> Dict[str, Any]:
    choices = payload.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    parts: List[Dict[str, Any]] = []
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        parts.append({"thought": True, "text": reasoning})
    content = message.get("content")
    if isinstance(content, str) and content:
        parts.append({"text": content})
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("text", "output_text") and part.get("text"):
                parts.append({"text": str(part["text"])})
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        name = str(fn.get("name") or "tool")
        args = _parse_args(fn.get("arguments"))
        parts.append({"functionCall": {"name": name, "args": args}})
    finish = _GEMINI_FINISH.get(choice.get("finish_reason"), "STOP")
    usage = _usage_from_openai(payload.get("usage"))
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": finish,
                "index": 0,
            }
        ],
        "usageMetadata": _gemini_usage(usage),
        "modelVersion": str(payload.get("model") or model),
        "responseId": f"resp_{uuid.uuid4().hex[:24]}",
    }


class GeminiStreamWriter:
    """Translate OpenAI chat-completion SSE chunks into Gemini SSE chunks."""

    def __init__(self, wfile: Any, model: str) -> None:
        self.wfile = wfile
        self.model = model
        self._tool_calls: Dict[int, Dict[str, Any]] = {}
        self._finish = "STOP"
        self._usage = {"input": 0, "output": 0, "cached": 0}
        self._output_chars = 0
        self._sent_any = False

    def _emit(self, parts: List[Dict[str, Any]], finish: Optional[str] = None, include_usage: bool = False) -> None:
        candidate: Dict[str, Any] = {
            "content": {"role": "model", "parts": parts},
            "index": 0,
        }
        if finish:
            candidate["finishReason"] = finish
        chunk: Dict[str, Any] = {
            "candidates": [candidate],
            "modelVersion": self.model,
        }
        if include_usage:
            chunk["usageMetadata"] = _gemini_usage(self._usage)
        data = "data: " + json.dumps(chunk, ensure_ascii=False, separators=(",", ":")) + "\n\n"
        self.wfile.write(data.encode("utf-8"))
        self.wfile.flush()
        if parts:
            self._sent_any = True

    def feed(self, event: Dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        if event.get("error"):
            err = event["error"]
            message = err.get("message") if isinstance(err, dict) else str(err)
            self.wfile.write(("data: " + json.dumps({"error": {"code": 502, "message": message, "status": "UNAVAILABLE"}}) + "\n\n").encode("utf-8"))
            self.wfile.flush()
            return
        usage = _usage_from_openai(event.get("usage"))
        for key in ("input", "output", "cached"):
            if usage.get(key):
                self._usage[key] = usage[key]
        for choice in event.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            parts: List[Dict[str, Any]] = []
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                parts.append({"thought": True, "text": reasoning})
                self._output_chars += len(reasoning)
            content = delta.get("content")
            if isinstance(content, str) and content:
                parts.append({"text": content})
                self._output_chars += len(content)
            if parts:
                self._emit(parts)
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                index = int(call.get("index") or 0)
                state = self._tool_calls.setdefault(index, {"name": "", "args": []})
                fn = call.get("function") or {}
                if fn.get("name"):
                    state["name"] = str(fn["name"])
                if fn.get("arguments"):
                    state["args"].append(str(fn["arguments"]))
                    self._output_chars += len(str(fn["arguments"]))
            finish = choice.get("finish_reason")
            if finish:
                self._finish = _GEMINI_FINISH.get(str(finish), "STOP")

    def finish(self) -> Dict[str, int]:
        parts: List[Dict[str, Any]] = []
        for index in sorted(self._tool_calls):
            state = self._tool_calls[index]
            args = _parse_args("".join(state.get("args") or []))
            parts.append({"functionCall": {"name": state.get("name") or "tool", "args": args}})
        if not self._sent_any and not parts:
            parts = [{"text": ""}]
        if not self._usage["output"] and self._output_chars:
            self._usage["output"] = max(1, (self._output_chars + 3) // 4)
        self._emit(parts, finish=self._finish or "STOP", include_usage=True)
        return {
            "input_tokens": self._usage["input"],
            "output_tokens": self._usage["output"],
            "cached_tokens": self._usage["cached"],
        }


def stream_openai_to_gemini(lines: Iterable[bytes], wfile: Any, model: str) -> Dict[str, int]:
    writer = GeminiStreamWriter(wfile, model)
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
        writer.feed(event)
    return writer.finish()


class OpenAISSEToGeminiSink:
    """File-like sink: receives OpenAI SSE bytes and streams Gemini chunks."""

    def __init__(self, wfile: Any, model: str) -> None:
        self.writer = GeminiStreamWriter(wfile, model)
        self._buffer = ""

    def write(self, data: Any) -> int:
        if isinstance(data, bytes):
            text = data.decode("utf-8", "replace")
        else:
            text = str(data)
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                continue
            self.writer.feed(event)
        return len(data) if isinstance(data, (bytes, str)) else 0

    def flush(self) -> None:
        return None

    def finish(self) -> Dict[str, int]:
        return self.writer.finish()


def emit_gemini_as_stream(wfile: Any, response: Dict[str, Any]) -> None:
    wfile.write(("data: " + json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode("utf-8"))
    wfile.flush()
