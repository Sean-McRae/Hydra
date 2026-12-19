"""Tiny OpenAI/Anthropic-compatible mock server used by the test suite."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class MockOpenAIServer:
    def __init__(self, max_tools: int | None = None) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.max_tools = max_tools
        self.headers: List[Dict[str, str]] = []
        self.paths: List[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def _send(self, status: int, payload: Dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/") in ("/v1/models", "/models"):
                    self._send(
                        200,
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": "mock-model",
                                    "object": "model",
                                    "context_length": 32768,
                                    "max_output_tokens": 4096,
                                },
                                {
                                    "id": "mock-small-ctx",
                                    "object": "model",
                                    "context_length": 1200,
                                    "max_output_tokens": 128,
                                },
                            ],
                        },
                    )
                else:
                    self._send(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                owner.requests.append(body)
                owner.paths.append(self.path)
                owner.headers.append({k.lower(): v for k, v in self.headers.items()})
                path = self.path.split("?", 1)[0].rstrip("/")
                if path in ("/v1/messages", "/messages"):
                    self._handle_anthropic(body)
                    return
                if path in ("/v1/responses", "/responses"):
                    self._handle_responses(body)
                    return
                if path not in ("/v1/chat/completions", "/chat/completions"):
                    self._send(404, {"error": {"message": "not found"}})
                    return
                if owner.max_tools is not None and isinstance(body.get("tools"), list) and len(body["tools"]) > owner.max_tools:
                    self._send(400, {"error": {"message": f"tools must be a list of at most {owner.max_tools} functions."}})
                    return
                tool_names = [
                    str(((tool.get("function") or {}).get("name")) or "")
                    for tool in (body.get("tools") or [])
                    if isinstance(tool, dict)
                ]
                search_name = next((name for name in ("web_search", "hydra_web_search") if name in tool_names), None)
                has_tool_result = any(
                    isinstance(m, dict) and m.get("role") == "tool"
                    for m in (body.get("messages") or [])
                )
                wants_tool = bool(body.get("tools")) and bool(tool_names)
                if search_name and not has_tool_result:
                    wants_tool = True
                elif search_name and has_tool_result:
                    wants_tool = False
                messages = body.get("messages") or []
                system_text = "\n".join(
                    str(m.get("content") or "")
                    for m in messages
                    if isinstance(m, dict) and m.get("role") == "system"
                )
                mixed_search = "mixed search" in json.dumps(messages)
                pending_search = "Web search results from the previous turn" in system_text
                is_summary = any(
                    isinstance(m, dict)
                    and m.get("role") == "system"
                    and "compact conversation history" in str(m.get("content") or "")
                    for m in messages
                )
                if not body.get("stream"):
                    if search_name and not has_tool_result:
                        tool_calls = [
                            {
                                "id": "call_search_1",
                                "type": "function",
                                "function": {"name": search_name, "arguments": '{"query": "hydra search test"}'},
                            }
                        ]
                        if mixed_search and "echo" in tool_names:
                            tool_calls.append(
                                {
                                    "id": "call_echo_1",
                                    "type": "function",
                                    "function": {"name": "echo", "arguments": '{"t": "hi"}'},
                                }
                            )
                        payload = {
                            "id": "chatcmpl-search",
                            "object": "chat.completion",
                            "model": body.get("model", "mock-model"),
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": tool_calls,
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
                        }
                    elif wants_tool:
                        payload = {
                            "id": "chatcmpl-tool",
                            "object": "chat.completion",
                            "model": body.get("model", "mock-model"),
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {"name": "echo", "arguments": '{"t": "hi"}'},
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
                        }
                    else:
                        if mixed_search and pending_search and has_tool_result:
                            text = "Mixed answer from mock"
                        else:
                            text = "Web answer from mock" if search_name and has_tool_result else ("Compacted summary." if is_summary else "Hello from mock")
                        payload = {
                            "id": "chatcmpl-text",
                            "object": "chat.completion",
                            "model": body.get("model", "mock-model"),
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": text},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
                        }
                    self._send(200, payload)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                def event(delta: Dict[str, Any], finish: Any = None, usage: Any = None) -> None:
                    payload = {
                        "id": "chatcmpl-stream",
                        "object": "chat.completion.chunk",
                        "model": body.get("model", "mock-model"),
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    if usage is not None:
                        payload["usage"] = usage
                    self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode("utf-8"))
                    self.wfile.flush()

                user_text = ""
                for message in body.get("messages") or []:
                    if message.get("role") == "user":
                        user_text = str(message.get("content") or "")
                if wants_tool:
                    event({"role": "assistant", "content": None, "tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "echo", "arguments": ""}}]})
                    event({"tool_calls": [{"index": 0, "function": {"arguments": '{"t":'}}]})
                    event({"tool_calls": [{"index": 0, "function": {"arguments": '"hi"}'}}]})
                    event({}, finish="tool_calls")
                elif is_summary:
                    event({"role": "assistant", "content": "Compacted summary."})
                    event({}, finish="stop", usage={"prompt_tokens": 11, "completion_tokens": 5})
                elif "think" in user_text.lower():
                    event({"role": "assistant", "reasoning_content": "Because "})
                    event({"content": "Answer"})
                    event({}, finish="stop")
                else:
                    event({"role": "assistant", "content": "Hel"})
                    event({"content": "lo from mock"})
                    event({}, finish="stop", usage={"prompt_tokens": 11, "completion_tokens": 5})
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                self.close_connection = True

            def _handle_responses(self, body: Dict[str, Any]) -> None:
                usage = {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}
                response = {
                    "id": "resp_mock",
                    "object": "response",
                    "status": "completed",
                    "model": body.get("model", "mock-model"),
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "Hello from responses mock"}],
                        }
                    ],
                    "usage": usage,
                }
                if not body.get("stream"):
                    self._send(200, response)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                def sse(event_name: str, payload: Dict[str, Any]) -> None:
                    self.wfile.write((f"event: {event_name}\ndata: {json.dumps(payload)}\n\n").encode("utf-8"))
                    self.wfile.flush()
                sse("response.created", {"type": "response.created", "response": {"id": "resp_mock", "status": "in_progress"}})
                sse("response.output_text.delta", {"type": "response.output_text.delta", "delta": "Hello from responses mock"})
                sse("response.completed", {"type": "response.completed", "response": response})
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                self.close_connection = True

            def _handle_anthropic(self, body: Dict[str, Any]) -> None:
                if owner.max_tools is not None and isinstance(body.get("tools"), list) and len(body["tools"]) > owner.max_tools:
                    self._send(400, {"type": "error", "error": {"type": "invalid_request_error", "message": f"tools must be a list of at most {owner.max_tools} functions."}})
                    return
                model = body.get("model", "mock-model")
                wants_tool = bool(body.get("tools"))
                if not body.get("stream"):
                    content: List[Dict[str, Any]] = []
                    stop = "end_turn"
                    if wants_tool:
                        content.append({"type": "tool_use", "id": "toolu_1", "name": "echo", "input": {"t": "hi"}})
                        stop = "tool_use"
                    else:
                        content.append({"type": "text", "text": "Hello from anthropic mock"})
                    self._send(
                        200,
                        {
                            "id": "msg_mock",
                            "type": "message",
                            "role": "assistant",
                            "model": model,
                            "content": content,
                            "stop_reason": stop,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 9, "output_tokens": 4, "cache_read_input_tokens": 2},
                        },
                    )
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                def sse(event: str, payload: Dict[str, Any]) -> None:
                    self.wfile.write((f"event: {event}\ndata: {json.dumps(payload)}\n\n").encode("utf-8"))
                    self.wfile.flush()
                sse("message_start", {"type": "message_start", "message": {"id": "msg_mock", "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 9, "output_tokens": 0, "cache_read_input_tokens": 2}}})
                sse("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
                sse("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello from anthropic mock"}})
                sse("content_block_stop", {"type": "content_block_stop", "index": 0})
                sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 4}})
                sse("message_stop", {"type": "message_stop"})
                self.close_connection = True

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def v1_url(self) -> str:
        return self.base_url + "/v1"

    def start(self) -> "MockOpenAIServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self) -> "MockOpenAIServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()
