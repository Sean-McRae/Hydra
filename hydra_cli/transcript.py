"""Universal live transcript for Hydra Remote sessions.

Every agent CLI launched through Hydra talks to Hydra's local gateway.  This
module turns the gateway's client-facing requests and responses (Anthropic
Messages, OpenAI Chat Completions, OpenAI Responses, and Gemini generateContent)
into one normalized transcript: user messages, assistant text, thinking,
tool calls, tool results, and the files those tools change.

The transcript is independent of the CLI's terminal rendering, so Hydra Android
can show the full conversation the same way for every agent, including
thinking and tool calls that a small phone terminal cannot display well.
"""
from __future__ import annotations

import codecs
import copy
import hashlib
import json
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

VERSION = 1
MAX_TEXT = 50_000
MAX_ENTRIES = 600
LIVE_MIN_INTERVAL_S = 0.08
_GENERATED_ID_PREFIXES = ("gemini-call-",)

PathLike = List[Dict[str, str]]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _truncate(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [{len(text) - limit:,} more characters truncated]"


def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return "…"
    if isinstance(value, str):
        return _truncate(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return {str(key): _sanitize(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, depth + 1) for item in value]
    return _truncate(str(value))


def _json_or_raw(value: Any, raw_override: Optional[str] = None) -> Tuple[Dict[str, Any], str]:
    """Return (input dict, raw string) for a tool call's arguments."""
    if isinstance(value, dict):
        return value, raw_override or ""
    if isinstance(value, list):
        return {"value": value}, raw_override or ""
    if isinstance(value, str):
        raw = raw_override if raw_override is not None else value
        text = value.strip()
        if not text:
            return {}, raw
        try:
            parsed = json.loads(text)
        except Exception:
            return {"input": value}, raw
        if isinstance(parsed, dict):
            return parsed, raw
        return {"value": parsed}, raw
    if value is None:
        return {}, raw_override or ""
    return {"value": value}, raw_override or ""


def _content_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        btype = str(value.get("type") or "")
        if btype in ("text", "input_text", "output_text", "summary_text", "reasoning_text", "refusal"):
            if "text" in value:
                return str(value.get("text") or "")
            if "refusal" in value:
                return str(value.get("refusal") or "")
        if isinstance(value.get("text"), str):
            return str(value["text"])
        if "content" in value:
            return _content_text(value["content"])
        return ""
    if isinstance(value, list):
        parts = [_content_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    return ""


def _result_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                btype = str(item.get("type") or "")
                if btype in ("image", "image_url", "input_image"):
                    parts.append("[image]")
                elif isinstance(item.get("text"), str):
                    parts.append(str(item["text"]))
                elif "content" in item:
                    parts.append(_result_text(item["content"]))
                else:
                    parts.append(json.dumps(_sanitize(item), ensure_ascii=False))
            elif item is not None:
                parts.append(str(item))
        return "\n".join(part for part in parts if part != "")
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return str(value["text"])
        return json.dumps(_sanitize(value), ensure_ascii=False, indent=2)
    return str(value)


def _system_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_content_text(item) for item in value if _content_text(item))
    if isinstance(value, dict):
        return _content_text(value)
    return ""


def _system_key(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return "default"
    return hashlib.sha1(cleaned.encode("utf-8", "replace")).hexdigest()[:16]


def _add_block(blocks: List[Dict[str, Any]], block: Dict[str, Any]) -> None:
    if block.get("type") in ("text", "thinking", "error"):
        if not str(block.get("text") or "").strip():
            return
    blocks.append(block)


# ---------------------------------------------------------------------------
# File change extraction
# ---------------------------------------------------------------------------

_PATCH_ADD = re.compile(r"^\*\*\*\s+(?:Add|Create)\s+File:\s*(.+?)\s*$")
_PATCH_UPDATE = re.compile(r"^\*\*\*\s+Update\s+File:\s*(.+?)\s*$")
_PATCH_DELETE = re.compile(r"^\*\*\*\s+Delete\s+File:\s*(.+?)\s*$")
_PATCH_MOVE = re.compile(r"^\*\*\*\s+Move\s+to:\s*(.+?)\s*$")
_PATH_KEYS = (
    "file_path",
    "filePath",
    "filepath",
    "path",
    "filename",
    "file_name",
    "target_file",
    "absolute_path",
    "file",
    "target",
    "destination",
    "destination_path",
    "output_file",
    "source_path",
)


def _collect_paths(value: Any, depth: int = 0) -> List[str]:
    found: List[str] = []
    if depth > 3:
        return found
    if isinstance(value, dict):
        for key in _PATH_KEYS:
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                found.append(item.strip())
        files = value.get("files")
        if isinstance(files, list):
            for item in files:
                if isinstance(item, str) and item.strip():
                    found.append(item.strip())
                elif isinstance(item, dict):
                    found.extend(_collect_paths(item, depth + 1))
        for key, item in value.items():
            if key in ("content", "old_string", "new_string", "patch", "input", "command", "cmd"):
                continue
            if isinstance(item, (dict, list)):
                found.extend(_collect_paths(item, depth + 1))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                found.extend(_collect_paths(item, depth + 1))
    return found


def _patch_changes(raw: str) -> PathLike:
    changes: List[Dict[str, str]] = []
    current_update: Optional[str] = None
    for line in raw.splitlines():
        match = _PATCH_ADD.match(line)
        if match:
            changes.append({"path": match.group(1), "action": "created"})
            current_update = None
            continue
        match = _PATCH_UPDATE.match(line)
        if match:
            current_update = match.group(1)
            changes.append({"path": current_update, "action": "edited"})
            continue
        match = _PATCH_DELETE.match(line)
        if match:
            changes.append({"path": match.group(1), "action": "deleted"})
            current_update = None
            continue
        match = _PATCH_MOVE.match(line)
        if match:
            changes.append({"path": match.group(1), "action": "edited"})
            continue
    return changes


def _action_for_tool(name: str, input_data: Any) -> Optional[str]:
    lowered = name.lower()
    compact = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
    command = ""
    if isinstance(input_data, dict):
        command = str(input_data.get("command") or input_data.get("cmd") or "").lower()
    if "str_replace_editor" in compact:
        if command == "create":
            return "created"
        if command in ("str_replace", "insert"):
            return "edited"
        if command == "view":
            return None
    if any(word in compact for word in ("delete", "remove", "unlink", "destroy")) or compact.endswith("_rm"):
        return "deleted"
    write_words = ("write", "edit", "replace", "create", "patch", "update", "insert", "apply", "modify", "rename", "move")
    read_words = ("read", "view", "show", "list", "glob", "grep", "search", "find", "stat", "inspect", "open")
    if any(word in compact for word in read_words) and not any(word in compact for word in write_words):
        return None
    if any(word in compact for word in ("create", "new_file", "add_file", "make_file")):
        return "created"
    if any(word in compact for word in ("write", "save", "put_file", "upload")):
        return "written"
    if any(word in compact for word in ("edit", "update", "replace", "patch", "modify", "insert", "rename", "move", "apply")):
        return "edited"
    if isinstance(input_data, dict):
        if any(key in input_data for key in ("old_string", "new_string", "edits", "old_str", "new_str")):
            return "edited"
        if "content" in input_data and any(key in input_data for key in ("path", "file_path", "filename")):
            return "written"
    return None


def extract_file_changes(tool_name: str, input_data: Any = None, raw_input: Optional[str] = None) -> PathLike:
    """Detect files created, written, edited, or deleted by a tool call."""
    name = str(tool_name or "")
    lowered = name.lower()
    compact = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
    raw = raw_input if isinstance(raw_input, str) else ""
    if isinstance(input_data, str):
        raw = raw or input_data
        input_obj: Any = {}
    else:
        input_obj = input_data
    patch_text = raw
    if isinstance(input_obj, dict):
        for key in ("patch", "diff", "input"):
            value = input_obj.get(key)
            if isinstance(value, str) and ("*** Begin Patch" in value or "*** Add File:" in value or "*** Update File:" in value or "*** Delete File:" in value):
                patch_text = value
                break
        if not patch_text:
            for key in ("command", "cmd"):
                value = input_obj.get(key)
                if isinstance(value, list):
                    value = " ".join(str(part) for part in value)
                if isinstance(value, str) and "apply_patch" in value and "*** " in value:
                    patch_text = value
                    break
    if not raw:
        raw = patch_text
    is_patch_tool = "patch" in compact or patch_text.lstrip().startswith("*** Begin Patch") or any(
        marker in patch_text for marker in ("*** Add File:", "*** Update File:", "*** Delete File:")
    )
    if is_patch_tool and patch_text and any(marker in patch_text for marker in ("*** Add File:", "*** Update File:", "*** Delete File:", "*** Move to:")):
        changes = _patch_changes(patch_text)
        if changes:
            return _dedupe_changes(changes)
    action = _action_for_tool(name, input_obj)
    if not action:
        return []
    paths = _collect_paths(input_obj)
    if not paths and raw:
        # Some CLIs send a custom tool payload as a plain path. Never treat a
        # JSON arguments object as a path.
        candidate = raw.strip()
        if (
            candidate
            and not candidate.startswith(("{", "["))
            and "\n" not in candidate
            and len(candidate) < 500
            and ("/" in candidate or "." in candidate)
        ):
            paths = [candidate]
    return _dedupe_changes([{"path": path, "action": action} for path in paths])


def _dedupe_changes(changes: Iterable[Dict[str, str]]) -> PathLike:
    seen: Dict[str, str] = {}
    order: List[str] = []
    for item in changes:
        path = str(item.get("path") or "").strip()
        action = str(item.get("action") or "").strip()
        if not path or not action:
            continue
        key = path
        if key not in seen:
            order.append(key)
            seen[key] = action
        elif seen[key] != action:
            seen[key] = action
    return [{"path": path, "action": seen[path]} for path in order]


def _tool_use_block(call_id: Any, name: Any, input_value: Any, raw_input: Optional[str] = None) -> Dict[str, Any]:
    tool_name = str(name or "tool")
    input_obj, raw = _json_or_raw(input_value, raw_input)
    files = extract_file_changes(tool_name, input_obj, raw or None)
    block: Dict[str, Any] = {
        "type": "tool_use",
        "id": str(call_id or ""),
        "name": tool_name,
        "input": _sanitize(input_obj),
    }
    if raw and not isinstance(input_value, dict):
        block["raw_input"] = _truncate(raw)
    if files:
        block["files"] = files
    return block


def _tool_result_block(tool_use_id: Any, name: Any, value: Any, is_error: bool = False) -> Dict[str, Any]:
    block: Dict[str, Any] = {
        "type": "tool_result",
        "tool_use_id": str(tool_use_id or ""),
        "name": str(name or ""),
        "text": _truncate(_result_text(value)),
        "is_error": bool(is_error),
    }
    return block


# ---------------------------------------------------------------------------
# Request normalization -> normalized entries
# ---------------------------------------------------------------------------

def _user_entries_anthropic(content: Any) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    if isinstance(content, str):
        text = content.strip()
        if text:
            entries.append({"role": "user", "blocks": [{"type": "text", "text": _truncate(content)}]})
        return entries
    if not isinstance(content, list):
        return entries
    pending_text: List[str] = []
    pending_images = 0

    def flush() -> None:
        nonlocal pending_images
        text = "\n\n".join(part for part in pending_text if part.strip()).strip()
        blocks: List[Dict[str, Any]] = []
        if text:
            blocks.append({"type": "text", "text": _truncate(text)})
        if pending_images:
            blocks.append({"type": "image", "text": f"{pending_images} image{'s' if pending_images != 1 else ''}"})
        if blocks:
            entries.append({"role": "user", "blocks": blocks})
        pending_text.clear()
        pending_images = 0

    for item in content:
        if isinstance(item, str):
            pending_text.append(item)
            continue
        if not isinstance(item, dict):
            continue
        btype = str(item.get("type") or "")
        if btype == "tool_result":
            flush()
            entries.append(
                {
                    "role": "tool",
                    "blocks": [
                        _tool_result_block(
                            item.get("tool_use_id"),
                            item.get("name"),
                            item.get("content"),
                            bool(item.get("is_error")),
                        )
                    ],
                }
            )
        elif btype in ("text", "input_text", "output_text"):
            pending_text.append(str(item.get("text") or ""))
        elif btype in ("image", "image_url", "input_image"):
            pending_images += 1
        else:
            text = _content_text(item)
            if text:
                pending_text.append(text)
    flush()
    return entries


def _assistant_blocks_anthropic(content: Any) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    if isinstance(content, str):
        if content.strip():
            blocks.append({"type": "text", "text": _truncate(content)})
        return blocks
    if not isinstance(content, list):
        return blocks
    for item in content:
        if isinstance(item, str):
            if item.strip():
                blocks.append({"type": "text", "text": _truncate(item)})
            continue
        if not isinstance(item, dict):
            continue
        btype = str(item.get("type") or "")
        if btype == "thinking":
            text = str(item.get("thinking") or item.get("text") or "")
            _add_block(blocks, {"type": "thinking", "text": _truncate(text)})
        elif btype in ("text", "output_text"):
            text = str(item.get("text") or "")
            _add_block(blocks, {"type": "text", "text": _truncate(text)})
        elif btype == "tool_use":
            blocks.append(_tool_use_block(item.get("id"), item.get("name"), item.get("input") or {}))
        elif btype == "server_tool_use":
            blocks.append(_tool_use_block(item.get("id"), item.get("name") or "web_search", item.get("input") or {}))
        elif btype in ("web_search_tool_result", "mcp_tool_result"):
            blocks.append(
                _tool_result_block(
                    item.get("tool_use_id"),
                    item.get("name") or "web_search",
                    item.get("content"),
                    bool(item.get("is_error")),
                )
            )
        elif btype == "redacted_thinking":
            continue
        else:
            text = _content_text(item)
            _add_block(blocks, {"type": "text", "text": _truncate(text)})
    return blocks


def normalize_anthropic_request(body: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
    system = _system_text(body.get("system"))
    entries: List[Dict[str, Any]] = []
    messages = body.get("messages")
    if not isinstance(messages, list):
        return entries, system
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        content = message.get("content")
        if role == "assistant":
            blocks = _assistant_blocks_anthropic(content)
            if blocks:
                entries.append({"role": "assistant", "blocks": blocks})
        elif role in ("user", "tool"):
            entries.extend(_user_entries_anthropic(content))
    return _resolve_tool_names(entries), system


def normalize_openai_chat_request(body: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
    entries: List[Dict[str, Any]] = []
    system_parts: List[str] = []
    messages = body.get("messages")
    if not isinstance(messages, list):
        return entries, _system_text(body.get("system"))
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        content = message.get("content")
        if role in ("system", "developer"):
            text = _system_text(content)
            if text.strip():
                system_parts.append(text)
            continue
        if role == "assistant":
            blocks: List[Dict[str, Any]] = []
            reasoning = message.get("reasoning_content")
            if not isinstance(reasoning, str) or not reasoning:
                reasoning = message.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                _add_block(blocks, {"type": "thinking", "text": _truncate(reasoning)})
            if isinstance(content, str):
                _add_block(blocks, {"type": "text", "text": _truncate(content)})
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, str):
                        _add_block(blocks, {"type": "text", "text": _truncate(item)})
                    elif isinstance(item, dict):
                        btype = str(item.get("type") or "")
                        if btype in ("text", "output_text", "input_text"):
                            _add_block(blocks, {"type": "text", "text": _truncate(str(item.get("text") or ""))})
                        elif btype in ("reasoning", "thinking"):
                            _add_block(blocks, {"type": "thinking", "text": _truncate(str(item.get("text") or item.get("thinking") or ""))})
                        elif btype == "tool_use":
                            blocks.append(_tool_use_block(item.get("id"), item.get("name"), item.get("input") or {}))
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                blocks.append(
                    _tool_use_block(
                        call.get("id"),
                        fn.get("name") or call.get("name") or "tool",
                        fn.get("arguments"),
                        fn.get("arguments") if isinstance(fn.get("arguments"), str) else None,
                    )
                )
            legacy = message.get("function_call")
            if isinstance(legacy, dict):
                blocks.append(
                    _tool_use_block(
                        message.get("tool_call_id") or legacy.get("id"),
                        legacy.get("name") or "tool",
                        legacy.get("arguments"),
                        legacy.get("arguments") if isinstance(legacy.get("arguments"), str) else None,
                    )
                )
            if blocks:
                entries.append({"role": "assistant", "blocks": blocks})
        elif role in ("tool", "function"):
            text = _result_text(content)
            entries.append(
                {
                    "role": "tool",
                    "blocks": [
                        _tool_result_block(
                            message.get("tool_call_id") or message.get("name"),
                            message.get("name"),
                            text,
                            str(message.get("status") or "").lower() == "error",
                        )
                    ],
                }
            )
        else:  # user
            blocks: List[Dict[str, Any]] = []
            if isinstance(content, str):
                _add_block(blocks, {"type": "text", "text": _truncate(content)})
            elif isinstance(content, list):
                has_tool_result = any(
                    isinstance(item, dict) and item.get("type") == "tool_result" for item in content
                )
                if has_tool_result:
                    entries.extend(_user_entries_anthropic(content))
                    continue
                texts: List[str] = []
                images = 0
                for item in content:
                    if isinstance(item, str):
                        texts.append(item)
                    elif isinstance(item, dict):
                        btype = str(item.get("type") or "")
                        if btype in ("text", "input_text", "output_text"):
                            texts.append(str(item.get("text") or ""))
                        elif btype in ("image", "image_url", "input_image"):
                            images += 1
                        elif btype == "tool_result":
                            pass
                        else:
                            text = _content_text(item)
                            if text:
                                texts.append(text)
                joined = "\n\n".join(part for part in texts if part.strip()).strip()
                if joined:
                    _add_block(blocks, {"type": "text", "text": _truncate(joined)})
                if images:
                    blocks.append({"type": "image", "text": f"{images} image{'s' if images != 1 else ''}"})
            if blocks:
                entries.append({"role": "user", "blocks": blocks})
    return _resolve_tool_names(entries), "\n\n".join(system_parts)


def _response_item_text(item: Dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                btype = str(part.get("type") or "")
                if btype in ("output_text", "input_text", "text", "summary_text", "reasoning_text"):
                    parts.append(str(part.get("text") or ""))
                elif isinstance(part.get("text"), str):
                    parts.append(str(part.get("text") or ""))
        return "\n".join(part for part in parts if part)
    return _content_text(content)


def _response_tool_output_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _result_text(value)
    if isinstance(value, list):
        return _result_text(value)
    return _result_text(value)


def normalize_responses_request(body: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
    entries: List[Dict[str, Any]] = []
    system_parts: List[str] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        system_parts.append(instructions)
    raw_input = body.get("input")
    if isinstance(raw_input, str):
        text = raw_input.strip()
        if text:
            entries.append({"role": "user", "blocks": [{"type": "text", "text": _truncate(raw_input)}]})
        return entries, "\n\n".join(system_parts)
    if not isinstance(raw_input, list):
        return entries, "\n\n".join(system_parts)

    assistant_blocks: List[Dict[str, Any]] = []

    def flush_assistant() -> None:
        if assistant_blocks:
            entries.append({"role": "assistant", "blocks": list(assistant_blocks)})
            assistant_blocks.clear()

    def add_assistant_block(block: Dict[str, Any]) -> None:
        if block.get("type") in ("text", "thinking", "error"):
            if not str(block.get("text") or "").strip():
                return
        assistant_blocks.append(block)

    for item in raw_input:
        if isinstance(item, str):
            flush_assistant()
            if item.strip():
                entries.append({"role": "user", "blocks": [{"type": "text", "text": _truncate(item)}]})
            continue
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "")
        role = str(item.get("role") or "")
        if itype in ("", "message"):
            if role in ("system", "developer"):
                flush_assistant()
                text = _system_text(item.get("content"))
                if text.strip():
                    system_parts.append(text)
                continue
            if role == "assistant":
                text = _response_item_text(item)
                add_assistant_block({"type": "text", "text": _truncate(text)})
                continue
            flush_assistant()
            content = item.get("content")
            blocks: List[Dict[str, Any]] = []
            if isinstance(content, str):
                _add_block(blocks, {"type": "text", "text": _truncate(content)})
            elif isinstance(content, list):
                texts: List[str] = []
                images = 0
                for part in content:
                    if isinstance(part, str):
                        texts.append(part)
                    elif isinstance(part, dict):
                        btype = str(part.get("type") or "")
                        if btype in ("input_text", "text", "output_text"):
                            texts.append(str(part.get("text") or ""))
                        elif btype in ("input_image", "image", "image_url"):
                            images += 1
                        else:
                            text = _content_text(part)
                            if text:
                                texts.append(text)
                joined = "\n\n".join(part for part in texts if part.strip()).strip()
                if joined:
                    _add_block(blocks, {"type": "text", "text": _truncate(joined)})
                if images:
                    blocks.append({"type": "image", "text": f"{images} image{'s' if images != 1 else ''}"})
            if blocks:
                entries.append({"role": "user", "blocks": blocks})
            continue
        if itype == "reasoning":
            summary = item.get("summary")
            text = _content_text(summary) if summary else ""
            if not text:
                text = _response_item_text(item)
            if not text:
                text = str(item.get("text") or "")
            add_assistant_block({"type": "thinking", "text": _truncate(text)})
            continue
        if itype in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call", "computer_call", "tool_call"):
            call_id = item.get("call_id") or item.get("id")
            name = str(item.get("name") or "")
            if itype == "custom_tool_call":
                raw = item.get("input")
                if not isinstance(raw, str):
                    raw = json.dumps(raw or {}, ensure_ascii=False)
                add_assistant_block(_tool_use_block(call_id, name or "custom_tool", raw, raw))
            elif itype == "function_call":
                raw = item.get("arguments")
                if not isinstance(raw, str):
                    raw = json.dumps(raw or {}, ensure_ascii=False)
                add_assistant_block(_tool_use_block(call_id, name or "tool", raw, raw))
            elif itype == "local_shell_call":
                action = item.get("action") if isinstance(item.get("action"), dict) else item
                add_assistant_block(_tool_use_block(call_id, name or "local_shell", action))
            elif itype == "web_search_call":
                action = item.get("action") if isinstance(item.get("action"), dict) else item
                add_assistant_block(_tool_use_block(call_id, name or "web_search", action))
            elif itype == "computer_call":
                add_assistant_block(_tool_use_block(call_id, name or "computer", item.get("action") or item))
            else:
                add_assistant_block(_tool_use_block(call_id, name or "tool", item.get("input") or item.get("arguments") or item))
            continue
        if itype in ("function_call_output", "custom_tool_call_output", "local_shell_call_output", "computer_call_output", "tool_output"):
            flush_assistant()
            call_id = item.get("call_id") or item.get("id")
            output = item.get("output")
            if output is None:
                output = item.get("content")
            is_error = str(item.get("status") or "").lower() == "failed"
            entries.append(
                {
                    "role": "tool",
                    "blocks": [_tool_result_block(call_id, item.get("name"), _response_tool_output_text(output), is_error)],
                }
            )
            continue
        if itype in ("item_reference",):
            continue
        # Unknown item type: keep any text visible as a user/system note.
        flush_assistant()
        text = _content_text(item)
        if text.strip():
            entries.append({"role": "user", "blocks": [{"type": "text", "text": _truncate(text)}]})
    flush_assistant()
    return _resolve_tool_names(entries), "\n\n".join(system_parts)


def _gemini_parts_text(parts: Any) -> str:
    if not isinstance(parts, list):
        return ""
    texts = []
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif isinstance(part, str):
            texts.append(part)
    return "\n".join(texts)


def normalize_gemini_request(body: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
    system = body.get("systemInstruction") or body.get("system_instruction")
    if isinstance(system, dict):
        system_text = _gemini_parts_text(system.get("parts")) or _system_text(system)
    else:
        system_text = _system_text(system)
    entries: List[Dict[str, Any]] = []
    contents = body.get("contents")
    if not isinstance(contents, list):
        return entries, system_text
    pending_calls: Dict[str, List[str]] = {}
    call_counter = 0
    for content in contents:
        if not isinstance(content, dict):
            continue
        role = str(content.get("role") or "user").lower()
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        if role in ("model", "assistant"):
            blocks: List[Dict[str, Any]] = []
            for part in parts:
                if not isinstance(part, dict):
                    if isinstance(part, str):
                        _add_block(blocks, {"type": "text", "text": _truncate(part)})
                    continue
                thought = bool(part.get("thought"))
                if "functionCall" in part or "function_call" in part:
                    call = part.get("functionCall") or part.get("function_call") or {}
                    call_counter += 1
                    call_id = f"gemini-call-{call_counter}"
                    name = str(call.get("name") or "tool")
                    pending_calls.setdefault(name, []).append(call_id)
                    args = call.get("args")
                    if args is None:
                        args = call.get("arguments") or {}
                    blocks.append(_tool_use_block(call_id, name, args))
                elif thought:
                    _add_block(blocks, {"type": "thinking", "text": _truncate(str(part.get("text") or ""))})
                elif "text" in part:
                    _add_block(blocks, {"type": "text", "text": _truncate(str(part.get("text") or ""))})
                elif "inlineData" in part or "inline_data" in part:
                    blocks.append({"type": "image", "text": "Attachment"})
            if blocks:
                entries.append({"role": "assistant", "blocks": blocks})
            continue
        # user / function role
        pending_text: List[str] = []
        images = 0

        def flush() -> None:
            nonlocal images
            joined = "\n\n".join(text for text in pending_text if text.strip()).strip()
            block_list: List[Dict[str, Any]] = []
            if joined:
                block_list.append({"type": "text", "text": _truncate(joined)})
            if images:
                block_list.append({"type": "image", "text": f"{images} image{'s' if images != 1 else ''}"})
            if block_list:
                entries.append({"role": "user", "blocks": block_list})
            pending_text.clear()
            images = 0

        for part in parts:
            if not isinstance(part, dict):
                if isinstance(part, str):
                    pending_text.append(part)
                continue
            if "functionResponse" in part or "function_response" in part:
                flush()
                response = part.get("functionResponse") or part.get("function_response") or {}
                name = str(response.get("name") or "")
                queue = pending_calls.get(name) or []
                call_id = queue.pop(0) if queue else ""
                result = response.get("response")
                is_error = isinstance(result, dict) and bool(result.get("error"))
                entries.append(
                    {
                        "role": "tool",
                        "blocks": [_tool_result_block(call_id, name, result, is_error)],
                    }
                )
            elif "inlineData" in part or "inline_data" in part:
                images += 1
            elif "text" in part:
                pending_text.append(str(part.get("text") or ""))
        flush()
    return _resolve_tool_names(entries), system_text


def _resolve_tool_names(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    names: Dict[str, str] = {}
    for entry in entries:
        for block in entry.get("blocks") or []:
            if block.get("type") == "tool_use":
                tool_id = str(block.get("id") or "")
                if tool_id:
                    names[tool_id] = str(block.get("name") or "tool")
    for entry in entries:
        if entry.get("role") != "tool":
            continue
        for block in entry.get("blocks") or []:
            if block.get("type") == "tool_result":
                tool_id = str(block.get("tool_use_id") or "")
                if not block.get("name") and tool_id in names:
                    block["name"] = names[tool_id]
    return entries


def normalize_request(protocol: str, body: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
    proto = protocol.lower()
    if proto == "anthropic":
        return normalize_anthropic_request(body)
    if proto == "openai":
        return normalize_openai_chat_request(body)
    if proto == "responses":
        return normalize_responses_request(body)
    if proto == "gemini":
        return normalize_gemini_request(body)
    return [], ""


# ---------------------------------------------------------------------------
# Response parsing -> one normalized assistant entry
# ---------------------------------------------------------------------------

def _finalize_blocks(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for block in blocks:
        btype = block.get("type")
        if btype in ("text", "thinking", "error"):
            text = str(block.get("text") or "")
            if not text.strip():
                continue
            result.append({"type": btype, "text": _truncate(text)})
        elif btype == "tool_use":
            item = dict(block)
            item.pop("_args", None)
            item.pop("_raw_input", None)
            if "input" not in item or not isinstance(item.get("input"), dict):
                item["input"] = {}
            if item.get("id") is None:
                item["id"] = ""
            result.append(item)
        elif btype == "tool_result":
            result.append(block)
        elif btype == "image":
            result.append(block)
    return result


class ResponseCapture:
    """Capture a client-facing gateway response and turn it into a live entry."""

    def __init__(
        self,
        protocol: str,
        on_live: Optional[Callable[[Optional[Dict[str, Any]]], None]] = None,
        on_done: Optional[Callable[[Optional[Dict[str, Any]]], None]] = None,
    ) -> None:
        self.protocol = protocol.lower()
        self.on_live = on_live
        self.on_done = on_done
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._buffer = ""
        self._saw_sse = False
        self._raw_parts: List[str] = []
        self._finished = False
        self._error = ""
        self._anthropic_blocks: Dict[int, Dict[str, Any]] = {}
        self._anthropic_state: Dict[int, Dict[str, Any]] = {}
        self._blocks: List[Dict[str, Any]] = []
        self._last_kind = ""
        self._openai_tools: Dict[int, Dict[str, Any]] = {}
        self._gemini_calls = 0
        self._resp_items: Dict[str, Dict[str, Any]] = {}
        self._resp_order: List[str] = []
        self._resp_final: Optional[List[Dict[str, Any]]] = None

    # -- feeding -----------------------------------------------------------

    def feed(self, chunk: bytes) -> None:
        if self._finished or not chunk:
            return
        try:
            text = self._decoder.decode(chunk)
        except Exception:
            return
        if not text:
            return
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._handle_line(line)
        self._emit_live()

    def _handle_line(self, line: str) -> None:
        stripped = line.rstrip("\r")
        if stripped.startswith("data:"):
            self._saw_sse = True
            payload = stripped[5:].strip()
            if not payload or payload == "[DONE]":
                return
            try:
                event = json.loads(payload)
            except Exception:
                return
            if isinstance(event, dict):
                try:
                    self._handle_event(event)
                except Exception:
                    pass
            return
        if self._saw_sse:
            return
        # Non-streaming JSON body: gather lines for parsing at finish.
        if len(self._raw_parts) < 20000:
            self._raw_parts.append(stripped)

    def finish(self) -> Optional[Dict[str, Any]]:
        if self._finished:
            return None
        self._finished = True
        try:
            tail = self._decoder.decode(b"", final=True)
        except Exception:
            tail = ""
        if tail:
            self._buffer += tail
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._handle_line(line)
        if self._buffer:
            self._handle_line(self._buffer)
            self._buffer = ""
        if not self._saw_sse:
            raw = "\n".join(self._raw_parts).strip()
            if raw:
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = None
                if isinstance(payload, dict):
                    try:
                        self._handle_nonstream(payload)
                    except Exception:
                        pass
        entry = self._entry()
        if self.on_done is not None:
            try:
                self.on_done(entry)
            except Exception:
                pass
        return entry

    def _emit_live(self) -> None:
        if self.on_live is None:
            return
        entry = self._entry()
        if entry is None:
            return
        try:
            self.on_live(entry)
        except Exception:
            pass

    def _openai_snapshot(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for block in self._blocks:
            if block.get("type") != "tool_use" or "_args" not in block:
                out.append(copy.deepcopy(block))
                continue
            raw = str(block.get("_args") or "")
            if raw.strip():
                if raw.strip()[0] in "{[":
                    parsed, _ = _json_or_raw(raw)
                    rebuilt = _tool_use_block(block.get("id"), block.get("name"), parsed)
                else:
                    rebuilt = _tool_use_block(block.get("id"), block.get("name"), raw, raw)
            else:
                rebuilt = _tool_use_block(block.get("id"), block.get("name"), block.get("input") or {})
            out.append(rebuilt)
        return out

    def _entry(self) -> Optional[Dict[str, Any]]:
        if self.protocol == "anthropic":
            blocks = [self._anthropic_blocks[index] for index in sorted(self._anthropic_blocks)]
        elif self.protocol == "responses" and self._resp_final is not None:
            blocks = self._resp_final
        elif self.protocol == "responses":
            blocks = []
            for key in self._resp_order:
                state = self._resp_items.get(key)
                if not state:
                    continue
                block = self._resp_state_to_block(state)
                if block:
                    blocks.append(block)
        elif self.protocol == "openai":
            blocks = self._openai_snapshot()
        else:
            blocks = self._blocks
        blocks = _finalize_blocks(blocks)
        if self._error:
            blocks = list(blocks) + [{"type": "error", "text": _truncate(self._error)}]
        if not blocks:
            return None
        return {"role": "assistant", "blocks": blocks}

    # -- event dispatch ----------------------------------------------------

    def _handle_event(self, event: Dict[str, Any]) -> None:
        if self.protocol == "anthropic":
            self._event_anthropic(event)
        elif self.protocol == "openai":
            self._event_openai(event)
        elif self.protocol == "responses":
            self._event_responses(event)
        elif self.protocol == "gemini":
            self._event_gemini(event)

    def _handle_nonstream(self, payload: Dict[str, Any]) -> None:
        if self.protocol == "anthropic":
            if payload.get("type") == "error" or isinstance(payload.get("error"), dict):
                err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
                self._error = str(err.get("message") or err.get("error") or "Request failed")
                return
            content = payload.get("content")
            if isinstance(content, list):
                self._anthropic_blocks.clear()
                self._anthropic_state.clear()
                for index, item in enumerate(content):
                    self._anthropic_add_block(index, item)
            return
        if self.protocol == "openai":
            if isinstance(payload.get("error"), dict):
                self._error = str(payload["error"].get("message") or "Request failed")
                return
            choices = payload.get("choices")
            if not isinstance(choices, list) or not choices:
                return
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            if not isinstance(message, dict):
                return
            self._blocks.clear()
            reasoning = message.get("reasoning_content") or message.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                self._append_text("thinking", reasoning)
            content = message.get("content")
            if isinstance(content, str) and content:
                self._append_text("text", content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in ("text", "output_text") and part.get("text"):
                        self._append_text("text", str(part["text"]))
            for index, call in enumerate(message.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                self._openai_tool_delta(index, call.get("id"), fn.get("name"), fn.get("arguments"))
            return
        if self.protocol == "responses":
            if isinstance(payload.get("error"), dict) and not payload.get("output"):
                self._error = str(payload["error"].get("message") or "Request failed")
                return
            output = payload.get("output")
            if isinstance(output, list):
                self._resp_final = self._responses_output_blocks(output)
            return
        if self.protocol == "gemini":
            if isinstance(payload.get("error"), dict):
                self._error = str(payload["error"].get("message") or "Request failed")
                return
            self._gemini_chunk(payload)

    # -- Anthropic ---------------------------------------------------------

    def _anthropic_add_block(self, index: int, item: Dict[str, Any]) -> None:
        btype = str(item.get("type") or "")
        if btype == "thinking":
            self._anthropic_state[index] = {"type": "thinking"}
            self._anthropic_blocks[index] = {"type": "thinking", "text": str(item.get("thinking") or item.get("text") or "")}
        elif btype in ("text", "output_text"):
            self._anthropic_state[index] = {"type": "text"}
            self._anthropic_blocks[index] = {"type": "text", "text": str(item.get("text") or "")}
        elif btype == "tool_use":
            self._anthropic_state[index] = {"type": "tool_use", "args": ""}
            call_input = item.get("input")
            if isinstance(call_input, dict) and call_input:
                self._anthropic_blocks[index] = _tool_use_block(item.get("id"), item.get("name"), call_input)
                self._anthropic_state[index]["done"] = True
            else:
                self._anthropic_blocks[index] = {
                    "type": "tool_use",
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or "tool"),
                    "input": {},
                }
        elif btype == "server_tool_use":
            self._anthropic_state[index] = {"type": "tool_use", "args": "", "done": True}
            self._anthropic_blocks[index] = _tool_use_block(item.get("id"), item.get("name") or "web_search", item.get("input") or {})
        elif btype in ("web_search_tool_result", "mcp_tool_result"):
            self._anthropic_state[index] = {"type": "tool_result"}
            self._anthropic_blocks[index] = _tool_result_block(
                item.get("tool_use_id"), item.get("name") or "web_search", item.get("content"), bool(item.get("is_error"))
            )
        elif btype == "redacted_thinking":
            self._anthropic_state[index] = {"type": "skip"}
        else:
            self._anthropic_state[index] = {"type": "skip"}

    def _event_anthropic(self, event: Dict[str, Any]) -> None:
        etype = str(event.get("type") or "")
        if etype == "content_block_start":
            try:
                index = int(event.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            block = event.get("content_block")
            if isinstance(block, dict):
                self._anthropic_add_block(index, block)
            return
        if etype == "content_block_delta":
            try:
                index = int(event.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            delta = event.get("delta")
            if not isinstance(delta, dict):
                return
            dtype = str(delta.get("type") or "")
            block = self._anthropic_blocks.get(index)
            state = self._anthropic_state.get(index) or {}
            if dtype == "text_delta":
                if block is None or block.get("type") != "text":
                    block = {"type": "text", "text": ""}
                    self._anthropic_blocks[index] = block
                    self._anthropic_state[index] = {"type": "text"}
                block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
            elif dtype == "thinking_delta":
                if block is None or block.get("type") != "thinking":
                    block = {"type": "thinking", "text": ""}
                    self._anthropic_blocks[index] = block
                    self._anthropic_state[index] = {"type": "thinking"}
                block["text"] = str(block.get("text") or "") + str(delta.get("thinking") or "")
            elif dtype == "input_json_delta" and state.get("type") == "tool_use":
                state["args"] = str(state.get("args") or "") + str(delta.get("partial_json") or "")
            return
        if etype == "content_block_stop":
            try:
                index = int(event.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            state = self._anthropic_state.get(index) or {}
            if state.get("type") == "tool_use" and not state.get("done"):
                block = self._anthropic_blocks.get(index)
                if isinstance(block, dict):
                    raw = str(state.get("args") or "")
                    if raw.strip():
                        if raw.strip()[0] in "{[":
                            parsed, _ = _json_or_raw(raw)
                            updated = _tool_use_block(block.get("id"), block.get("name"), parsed)
                        else:
                            updated = _tool_use_block(block.get("id"), block.get("name"), raw, raw)
                    else:
                        updated = _tool_use_block(block.get("id"), block.get("name"), {})
                    self._anthropic_blocks[index] = updated
                    state["done"] = True
            return
        if etype == "error":
            err = event.get("error") if isinstance(event.get("error"), dict) else {}
            self._error = str(err.get("message") or event.get("message") or "Request failed")
            return

    # -- OpenAI Chat Completions ------------------------------------------

    def _append_text(self, kind: str, text: str) -> None:
        if not text:
            return
        if self._blocks and self._last_kind == kind and self._blocks[-1].get("type") == kind:
            self._blocks[-1]["text"] = str(self._blocks[-1].get("text") or "") + text
            return
        block = {"type": kind, "text": text}
        self._blocks.append(block)
        self._last_kind = kind

    def _openai_tool_delta(self, index: int, call_id: Any, name: Any, arguments: Any) -> None:
        block = self._openai_tools.get(index)
        if block is None:
            block = {
                "type": "tool_use",
                "id": str(call_id or ""),
                "name": str(name or "tool"),
                "input": {},
                "_args": "",
            }
            self._openai_tools[index] = block
            self._blocks.append(block)
            self._last_kind = "tool"
        if call_id and not block.get("id"):
            block["id"] = str(call_id)
        if name and (not block.get("name") or block.get("name") == "tool"):
            block["name"] = str(name)
        if arguments:
            if isinstance(arguments, dict):
                block["_args"] = str(block.get("_args") or "") + json.dumps(arguments, ensure_ascii=False)
            else:
                block["_args"] = str(block.get("_args") or "") + str(arguments)

    def _event_openai(self, event: Dict[str, Any]) -> None:
        if isinstance(event.get("error"), dict):
            self._error = str(event["error"].get("message") or "Request failed")
            return
        for choice in event.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                delta = choice.get("message")
            if not isinstance(delta, dict):
                continue
            reasoning = delta.get("reasoning_content")
            if not isinstance(reasoning, str) or not reasoning:
                reasoning = delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                self._append_text("thinking", reasoning)
            content = delta.get("content")
            if isinstance(content, str) and content:
                self._append_text("text", content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in ("text", "output_text") and part.get("text"):
                        self._append_text("text", str(part["text"]))
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                try:
                    index = int(call.get("index") or 0)
                except (TypeError, ValueError):
                    index = 0
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                self._openai_tool_delta(index, call.get("id"), fn.get("name"), fn.get("arguments"))

    # -- OpenAI Responses --------------------------------------------------

    def _resp_key(self, event: Dict[str, Any], item: Optional[Dict[str, Any]] = None) -> str:
        if item is not None:
            item_id = str(item.get("id") or "")
            if item_id:
                return item_id
        item_id = str(event.get("item_id") or "")
        if item_id:
            return item_id
        output_index = event.get("output_index")
        return f"__index_{output_index}"

    def _resp_register(self, key: str, item: Dict[str, Any]) -> Dict[str, Any]:
        if key in self._resp_items:
            state = self._resp_items[key]
            state["item"].update(item)
            return state
        itype = str(item.get("type") or "message")
        state = {"type": itype, "item": copy.deepcopy(item), "text": "", "args": "", "raw_input": ""}
        if itype == "message":
            state["text"] = _response_item_text(item)
        elif itype == "reasoning":
            state["text"] = self._reasoning_text(item)
        elif itype in ("function_call", "custom_tool_call"):
            state["args"] = str(item.get("arguments") or "")
            state["raw_input"] = str(item.get("input") or "")
        self._resp_items[key] = state
        self._resp_order.append(key)
        return state

    @staticmethod
    def _reasoning_text(item: Dict[str, Any]) -> str:
        summary = item.get("summary")
        text = _content_text(summary) if summary else ""
        if not text:
            text = _response_item_text(item)
        if not text:
            text = str(item.get("text") or "")
        return text

    def _event_responses(self, event: Dict[str, Any]) -> None:
        etype = str(event.get("type") or "")
        if etype in ("response.failed", "error"):
            err = event.get("error")
            if not isinstance(err, dict):
                response = event.get("response")
                err = response.get("error") if isinstance(response, dict) and isinstance(response.get("error"), dict) else {}
            self._error = str(err.get("message") or "Request failed")
            return
        if etype == "response.output_item.added":
            item = event.get("item")
            if isinstance(item, dict):
                self._resp_register(self._resp_key(event, item), item)
            return
        if etype == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict):
                key = self._resp_key(event, item)
                state = self._resp_register(key, item)
                state["item"] = copy.deepcopy(item)
                if state["type"] == "reasoning":
                    state["text"] = self._reasoning_text(item) or state.get("text", "")
                elif state["type"] == "message":
                    text = _response_item_text(item)
                    if text:
                        state["text"] = text
                elif state["type"] == "function_call":
                    args = item.get("arguments")
                    if isinstance(args, str) and args:
                        state["args"] = args
                elif state["type"] == "custom_tool_call":
                    raw = item.get("input")
                    if isinstance(raw, str) and raw:
                        state["raw_input"] = raw
            return
        if etype in ("response.output_text.delta", "response.refusal.delta"):
            key = self._resp_key(event)
            state = self._resp_items.get(key)
            if state is None:
                state = self._resp_register(key, {"id": key, "type": "message"})
            state["text"] = str(state.get("text") or "") + str(event.get("delta") or "")
            return
        if etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            key = self._resp_key(event)
            state = self._resp_items.get(key)
            if state is None:
                state = self._resp_register(key, {"id": key, "type": "reasoning"})
            state["text"] = str(state.get("text") or "") + str(event.get("delta") or "")
            return
        if etype == "response.function_call_arguments.delta":
            key = self._resp_key(event)
            state = self._resp_items.get(key)
            if state is None:
                state = self._resp_register(key, {"id": key, "type": "function_call"})
            state["args"] = str(state.get("args") or "") + str(event.get("delta") or "")
            return
        if etype == "response.custom_tool_call_input.delta":
            key = self._resp_key(event)
            state = self._resp_items.get(key)
            if state is None:
                state = self._resp_register(key, {"id": key, "type": "custom_tool_call"})
            state["raw_input"] = str(state.get("raw_input") or "") + str(event.get("delta") or "")
            return
        if etype == "response.completed":
            response = event.get("response")
            if isinstance(response, dict):
                output = response.get("output")
                if isinstance(output, list):
                    self._resp_final = self._responses_output_blocks(output)
            return

    def _resp_state_to_block(self, state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        itype = str(state.get("type") or "")
        item = state.get("item") if isinstance(state.get("item"), dict) else {}
        if itype == "reasoning":
            text = str(state.get("text") or "")
            if not text.strip():
                return None
            return {"type": "thinking", "text": _truncate(text)}
        if itype in ("message", ""):
            text = str(state.get("text") or "")
            if not text.strip():
                return None
            return {"type": "text", "text": _truncate(text)}
        if itype == "function_call":
            raw = str(state.get("args") or "")
            parsed, _ = _json_or_raw(raw)
            block = _tool_use_block(item.get("call_id") or item.get("id"), item.get("name") or "tool", parsed, raw if raw.strip() and raw.strip()[0] not in "{[" else None)
            return block
        if itype == "custom_tool_call":
            raw = str(state.get("raw_input") or "")
            return _tool_use_block(item.get("call_id") or item.get("id"), item.get("name") or "custom_tool", raw, raw)
        if itype in ("local_shell_call", "web_search_call", "computer_call", "tool_call"):
            payload = item.get("action") or item.get("input") or item.get("arguments") or item
            return _tool_use_block(item.get("call_id") or item.get("id"), item.get("name") or itype.replace("_call", ""), payload)
        return None

    def _responses_output_blocks(self, output: List[Any]) -> List[Dict[str, Any]]:
        blocks: List[Dict[str, Any]] = []
        for item in output:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "message")
            if itype == "reasoning":
                text = self._reasoning_text(item)
                if text.strip():
                    blocks.append({"type": "thinking", "text": _truncate(text)})
            elif itype == "message":
                text = _response_item_text(item)
                if text.strip():
                    blocks.append({"type": "text", "text": _truncate(text)})
            elif itype == "function_call":
                raw = item.get("arguments")
                if not isinstance(raw, str):
                    raw = json.dumps(raw or {}, ensure_ascii=False)
                blocks.append(_tool_use_block(item.get("call_id") or item.get("id"), item.get("name") or "tool", raw, raw))
            elif itype == "custom_tool_call":
                raw = item.get("input")
                if not isinstance(raw, str):
                    raw = json.dumps(raw or {}, ensure_ascii=False)
                blocks.append(_tool_use_block(item.get("call_id") or item.get("id"), item.get("name") or "custom_tool", raw, raw))
            elif itype in ("local_shell_call", "web_search_call", "computer_call", "tool_call"):
                payload = item.get("action") or item.get("input") or item.get("arguments") or item
                blocks.append(_tool_use_block(item.get("call_id") or item.get("id"), item.get("name") or itype.replace("_call", ""), payload))
        return blocks

    # -- Gemini ------------------------------------------------------------

    def _gemini_chunk(self, payload: Dict[str, Any]) -> None:
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return
        candidate = candidates[0]
        if not isinstance(candidate, dict):
            return
        content = candidate.get("content")
        if not isinstance(content, dict):
            return
        parts = content.get("parts")
        if not isinstance(parts, list):
            return
        for part in parts:
            if not isinstance(part, dict):
                continue
            if "functionCall" in part or "function_call" in part:
                call = part.get("functionCall") or part.get("function_call") or {}
                self._gemini_calls += 1
                self._blocks.append(
                    _tool_use_block(f"gemini-call-{self._gemini_calls}", call.get("name") or "tool", call.get("args") or {})
                )
                self._last_kind = "tool"
            elif bool(part.get("thought")):
                self._append_text("thinking", str(part.get("text") or ""))
            elif "text" in part:
                self._append_text("text", str(part.get("text") or ""))

    def _event_gemini(self, event: Dict[str, Any]) -> None:
        if isinstance(event.get("error"), dict):
            self._error = str(event["error"].get("message") or "Request failed")
            return
        self._gemini_chunk(event)


# ---------------------------------------------------------------------------
# Timeline reconciliation
# ---------------------------------------------------------------------------

def _entry_role(entry: Dict[str, Any]) -> str:
    return str(entry.get("role") or "")


def _entry_text(entry: Dict[str, Any]) -> str:
    parts = []
    for block in entry.get("blocks") or []:
        if block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "\n".join(parts).strip()


def _semantic_blocks(entry: Dict[str, Any]) -> List[Tuple[Any, ...]]:
    result: List[Tuple[Any, ...]] = []
    for block in entry.get("blocks") or []:
        btype = str(block.get("type") or "")
        if btype in ("thinking", "image"):
            continue
        if btype == "text":
            text = str(block.get("text") or "").strip()
            if text:
                result.append(("text", text))
        elif btype == "tool_use":
            tool_id = str(block.get("id") or "")
            name = str(block.get("name") or "")
            input_value = block.get("input")
            input_sig = json.dumps(input_value, sort_keys=True, ensure_ascii=False) if tool_id.startswith(_GENERATED_ID_PREFIXES) or not tool_id else ""
            result.append(("tool_use", tool_id, name, input_sig))
        elif btype == "tool_result":
            result.append(("tool_result", str(block.get("tool_use_id") or "")))
        elif btype == "error":
            result.append(("error", str(block.get("text") or "")[:80]))
    return result


def _entry_equiv(existing: Dict[str, Any], incoming: Dict[str, Any]) -> bool:
    if _entry_role(existing) != _entry_role(incoming):
        return False
    role = _entry_role(existing)
    if role == "user":
        return _entry_text(existing) == _entry_text(incoming)
    if role == "tool":
        a_blocks = [b for b in existing.get("blocks") or [] if b.get("type") == "tool_result"]
        b_blocks = [b for b in incoming.get("blocks") or [] if b.get("type") == "tool_result"]
        if len(a_blocks) != len(b_blocks):
            return False
        for a, b in zip(a_blocks, b_blocks):
            a_id = str(a.get("tool_use_id") or "")
            b_id = str(b.get("tool_use_id") or "")
            if a_id and b_id and not a_id.startswith(_GENERATED_ID_PREFIXES) and not b_id.startswith(_GENERATED_ID_PREFIXES):
                if a_id != b_id:
                    return False
                continue
            if str(a.get("name") or "") != str(b.get("name") or ""):
                return False
            a_text = str(a.get("text") or "").strip()
            b_text = str(b.get("text") or "").strip()
            if a_text != b_text and not (a_text[:120] == b_text[:120]):
                return False
        return True
    if role == "assistant":
        a_sig = _semantic_blocks(existing)
        b_sig = _semantic_blocks(incoming)
        if len(a_sig) != len(b_sig):
            return False
        for a, b in zip(a_sig, b_sig):
            if a[0] != b[0]:
                return False
            if a[0] == "text":
                if a[1] != b[1]:
                    return False
            elif a[0] == "tool_use":
                if a[1] and b[1] and not a[1].startswith(_GENERATED_ID_PREFIXES) and not b[1].startswith(_GENERATED_ID_PREFIXES):
                    if a[1] != b[1]:
                        return False
                elif a[2] != b[2]:
                    return False
                if a[3] and b[3] and a[3] != b[3]:
                    return False
            elif a != b:
                return False
        return True
    return _entry_text(existing) == _entry_text(incoming)


def _merge_thinking(existing: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(incoming)
    if _entry_role(incoming) != "assistant":
        return merged
    existing_thinking = [
        copy.deepcopy(block)
        for block in existing.get("blocks") or []
        if block.get("type") == "thinking" and str(block.get("text") or "").strip()
    ]
    if not existing_thinking:
        return merged
    incoming_blocks = merged.get("blocks") or []
    incoming_thinking = [
        block for block in incoming_blocks if block.get("type") == "thinking" and str(block.get("text") or "").strip()
    ]
    if incoming_thinking:
        existing_len = sum(len(str(block.get("text") or "")) for block in existing_thinking)
        incoming_len = sum(len(str(block.get("text") or "")) for block in incoming_thinking)
        if existing_len <= incoming_len:
            return merged
        without = [block for block in incoming_blocks if block.get("type") != "thinking"]
        merged["blocks"] = copy.deepcopy(existing_thinking) + without
        return merged
    merged["blocks"] = copy.deepcopy(existing_thinking) + copy.deepcopy(incoming_blocks)
    return merged


def _reconcile_entries(existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    prefix = 0
    limit = min(len(existing), len(incoming))
    while prefix < limit and _entry_equiv(existing[prefix], incoming[prefix]):
        prefix += 1
    result: List[Dict[str, Any]] = []
    for index in range(prefix):
        merged = _merge_thinking(existing[index], incoming[index])
        if existing[index].get("id"):
            merged["id"] = existing[index]["id"]
        result.append(merged)
    for index in range(prefix, len(incoming)):
        result.append(copy.deepcopy(incoming[index]))
    return result, prefix


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------

class TranscriptRecorder:
    """Thread-safe transcript store with live updates for remote clients."""

    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._entries: List[Dict[str, Any]] = []
        self._live: Optional[Dict[str, Any]] = None
        self._working = False
        self._revision = 0
        self._next_id = 1
        self._primary_system = "default"
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._last_live_emit = 0.0
        self._truncated = False
        self.updated_at = time.time()

    # -- listeners ---------------------------------------------------------

    def add_listener(self, listener: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

    def _broadcast(self, message: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(message)
            except Exception:
                pass

    # -- snapshot ----------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "version": VERSION,
                "revision": self._revision,
                "entries": copy.deepcopy(self._entries),
                "live": copy.deepcopy(self._live),
                "working": self._working,
                "truncated": self._truncated,
                "updated_at": self.updated_at,
            }

    def _message(self) -> Dict[str, Any]:
        data = self.snapshot()
        return {"type": "transcript", **data}

    def _next_entry_id(self) -> str:
        value = f"e{self._next_id}"
        self._next_id += 1
        return value

    def _assign_ids(self, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = []
        for entry in entries:
            item = copy.deepcopy(entry)
            if not item.get("id"):
                item["id"] = self._next_entry_id()
            out.append(item)
        return out

    def _trim(self, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(entries) <= self.max_entries:
            return entries
        dropped = len(entries) - self.max_entries
        self._truncated = True
        return entries[dropped:]

    # -- request / response hooks -----------------------------------------

    def accept_request(self, protocol: str, body: Dict[str, Any]) -> ResponseCapture:
        try:
            incoming, system_text = normalize_request(protocol, body)
        except Exception:
            incoming, system_text = [], ""
        system = _system_key(system_text)
        visible = True
        with self._lock:
            existing = self._entries
            self._live = None
            if not existing:
                if not incoming:
                    visible = False
                else:
                    merged = self._assign_ids(incoming)
                    self._entries = self._trim(merged)
                    self._primary_system = system
            else:
                prefix = 0
                limit = min(len(existing), len(incoming))
                while prefix < limit and _entry_equiv(existing[prefix], incoming[prefix]):
                    prefix += 1
                same_system = system == self._primary_system
                if prefix > 0 or same_system:
                    merged, _matched = _reconcile_entries(existing, incoming)
                    if merged:
                        merged = self._assign_ids(merged)
                        self._entries = self._trim(merged)
                    if prefix > 0 or same_system:
                        self._primary_system = system
                else:
                    visible = False
            visible = visible and bool(incoming)
            message: Optional[Dict[str, Any]] = None
            if visible:
                self._working = True
                self._revision += 1
                self.updated_at = time.time()
                message = self._message()
        if message is not None:
            self._broadcast(message)

        def on_live(entry: Optional[Dict[str, Any]]) -> None:
            if not visible:
                return
            self._set_live(entry)

        def on_done(entry: Optional[Dict[str, Any]]) -> None:
            if not visible:
                return
            self._finish_turn(entry)

        return ResponseCapture(protocol, on_live=on_live, on_done=on_done)

    def _set_live(self, entry: Optional[Dict[str, Any]]) -> None:
        now = time.time()
        emit = False
        with self._lock:
            self._live = copy.deepcopy(entry) if entry else None
            if entry is None:
                emit = True
            elif now - self._last_live_emit >= LIVE_MIN_INTERVAL_S:
                self._last_live_emit = now
                emit = True
            if emit:
                self._revision += 1
                self.updated_at = now
                message = {
                    "type": "live",
                    "revision": self._revision,
                    "entry": copy.deepcopy(self._live),
                    "working": self._working,
                }
        if emit:
            self._broadcast(message)

    def _finish_turn(self, entry: Optional[Dict[str, Any]]) -> None:
        with self._lock:
            self._live = None
            self._working = False
            blocks = _finalize_blocks((entry or {}).get("blocks") or []) if isinstance(entry, dict) else []
            if blocks:
                new_entry = {"id": self._next_entry_id(), "role": "assistant", "blocks": blocks}
                self._entries = self._trim(self._entries + [new_entry])
            self._revision += 1
            self.updated_at = time.time()
            message = self._message()
        self._broadcast(message)


class CaptureWriter:
    """File-like tee that forwards bytes to the client and the capture parser.

    BaseHTTPRequestHandler writes HTTP response headers through ``wfile`` too,
    so the tee skips the header block and only feeds the response body.
    """

    def __init__(self, delegate: Any, capture: Optional[ResponseCapture]) -> None:
        self._delegate = delegate
        self._capture = capture
        self._header_buffer = bytearray()
        self._headers_done = False

    def _feed(self, raw: bytes) -> None:
        if self._capture is None or not raw:
            return
        if not self._headers_done:
            self._header_buffer.extend(raw)
            index = bytes(self._header_buffer).find(b"\r\n\r\n")
            if index >= 0:
                body = bytes(self._header_buffer[index + 4 :])
                self._header_buffer.clear()
                self._headers_done = True
                if body:
                    self._capture.feed(body)
                return
            if len(self._header_buffer) > 65536:
                body = bytes(self._header_buffer)
                self._header_buffer.clear()
                self._headers_done = True
                self._capture.feed(body)
            return
        self._capture.feed(raw)

    def write(self, data: Any) -> int:
        result = self._delegate.write(data)
        if self._capture is not None and data:
            try:
                if isinstance(data, str):
                    self._feed(data.encode("utf-8", "replace"))
                elif isinstance(data, (bytes, bytearray, memoryview)):
                    self._feed(bytes(data))
            except Exception:
                pass
        return result

    def writelines(self, lines: Iterable[Any]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        return self._delegate.flush()

    def close(self) -> None:
        return self._delegate.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)
