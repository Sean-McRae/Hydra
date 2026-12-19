"""Focused tests for Gemini routes, web-search emulation, and custom tools."""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for path in (ROOT, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from hydra_cli.bridge import BridgeServer
from hydra_cli.gemini import gemini_to_openai_request, openai_to_gemini_response
from hydra_cli.translate import (
    anthropic_to_responses_response,
    emit_responses_as_stream,
    openai_chat_to_responses_response,
    responses_custom_tool_names,
    responses_to_openai_chat,
)
from mock_openai import MockOpenAIServer


def request_json(url, payload=None, method=None, headers=None):
    method = method or ("GET" if payload is None else "POST")
    data = None
    hdrs = {"Accept": "application/json", **(headers or {})}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
            return response.status, parsed, dict(response.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
        return exc.code, parsed, dict(exc.headers)


def request_text(url, payload):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8")


class TranslationFeatureTests(unittest.TestCase):
    def test_gemini_model_role_tool_result_becomes_tool_message(self):
        body = {
            "contents": [
                {"role": "user", "parts": [{"text": "read the file"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"path": "a.txt"}}}]},
                {"role": "model", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "hello"}}}]},
            ],
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "read_file",
                            "description": "Read a file",
                            "parametersJsonSchema": {
                                "type": "object",
                                "properties": {"path": {"type": "string"}},
                                "required": ["path"],
                            },
                        }
                    ]
                }
            ],
        }
        chat = gemini_to_openai_request(body)
        messages = chat["messages"]
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertEqual(messages[2]["role"], "tool")
        self.assertEqual(messages[2]["content"], "hello")
        self.assertEqual(messages[2]["tool_call_id"], messages[1]["tool_calls"][0]["id"])
        self.assertEqual(chat["tools"][0]["function"]["name"], "read_file")

    def test_gemini_response_converts_tool_call(self):
        payload = {
            "id": "chatcmpl-1",
            "model": "mock-model",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "call_1", "type": "function", "function": {"name": "echo", "arguments": '{"t":"hi"}'}}
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
        gem = openai_to_gemini_response(payload, "mock-model")
        parts = gem["candidates"][0]["content"]["parts"]
        self.assertEqual(parts[0]["functionCall"], {"name": "echo", "args": {"t": "hi"}})
        self.assertEqual(gem["usageMetadata"]["totalTokenCount"], 8)

    def test_custom_tool_history_and_response_roundtrip(self):
        body = {
            "model": "mock-model",
            "tools": [
                {"type": "custom", "name": "apply_patch", "description": "Edit files"},
                {"type": "function", "name": "exec_command", "parameters": {"type": "object", "properties": {}}},
            ],
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "create a file"}]},
                {
                    "type": "custom_tool_call",
                    "call_id": "call_patch",
                    "name": "apply_patch",
                    "input": "*** Begin Patch\n*** Add File: a.txt\n+hi\n*** End Patch",
                },
                {"type": "custom_tool_call_output", "call_id": "call_patch", "output": "Success"},
                {"role": "user", "content": [{"type": "input_text", "text": "now reply"}]},
            ],
        }
        self.assertEqual(responses_custom_tool_names(body), {"apply_patch"})
        chat = responses_to_openai_chat(body)
        tool = next(t for t in chat["tools"] if t["function"]["name"] == "apply_patch")
        self.assertEqual(tool["type"], "function")
        self.assertEqual(tool["function"]["parameters"]["properties"]["input"]["type"], "string")
        self.assertEqual(tool["function"]["parameters"]["required"], ["input"])
        assistant = chat["messages"][1]
        self.assertEqual(assistant["role"], "assistant")
        call = assistant["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "apply_patch")
        self.assertEqual(json.loads(call["function"]["arguments"])["input"].splitlines()[0], "*** Begin Patch")
        self.assertEqual(chat["messages"][2], {"role": "tool", "tool_call_id": "call_patch", "content": "Success"})

        payload = {
            "id": "chatcmpl-patch",
            "model": "mock-model",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_patch2",
                                "type": "function",
                                "function": {"name": "apply_patch", "arguments": json.dumps({"input": "*** Begin Patch\n*** End Patch"})},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        response = openai_chat_to_responses_response(payload, "mock-model", custom_tools={"apply_patch"})
        item = response["output"][0]
        self.assertEqual(item["type"], "custom_tool_call")
        self.assertEqual(item["name"], "apply_patch")
        self.assertEqual(item["input"], "*** Begin Patch\n*** End Patch")
        self.assertEqual(item["call_id"], "call_patch2")

        stream = io.BytesIO()
        emit_responses_as_stream(stream, response)
        text = stream.getvalue().decode("utf-8")
        self.assertIn("response.custom_tool_call_input.delta", text)
        self.assertIn("response.custom_tool_call_input.done", text)
        self.assertIn('"type":"custom_tool_call"', text)

    def test_anthropic_to_responses_custom_tool(self):
        payload = {
            "model": "mock-model",
            "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "apply_patch", "input": {"input": "*** Begin Patch\n*** End Patch"}}
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 3, "output_tokens": 2},
        }
        response = anthropic_to_responses_response(payload, "mock-model", custom_tools={"apply_patch"})
        item = response["output"][0]
        self.assertEqual(item["type"], "custom_tool_call")
        self.assertEqual(item["input"], "*** Begin Patch\n*** End Patch")


class GatewayFeatureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = os.environ.copy()
        os.environ["HYDRA_HOME"] = self.tmp.name
        self.mock = MockOpenAIServer().start()
        self.provider = {
            "id": "mock",
            "label": "Mock",
            "url": self.mock.v1_url,
            "protocol": "openai",
            "model": "mock-model",
            "auth": "bearer",
            "api_key": "test-key",
        }
        self.catalog = [{"id": "mock-model", "context": 32768, "max_output": 4096}]

    def tearDown(self):
        self.mock.stop()
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def _start(self, provider=None, catalog=None):
        bridge = BridgeServer(provider or self.provider, timeout=10, catalog=catalog or self.catalog).start()
        self.addCleanup(bridge.stop)
        return bridge

    def test_gemini_generate_stream_and_tools(self):
        bridge = self._start()
        status, payload, _ = request_json(
            bridge.url + "/v1beta/models/mock-model:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["candidates"][0]["content"]["parts"][0]["text"], "Hello from mock")
        self.assertGreater(payload["usageMetadata"]["totalTokenCount"], 0)

        raw = request_text(
            bridge.url + "/v1beta/models/mock-model:streamGenerateContent?alt=sse",
            {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        chunks = []
        for line in raw.splitlines():
            if line.startswith("data:"):
                event = json.loads(line[5:].strip())
                for part in event["candidates"][0]["content"]["parts"]:
                    if "text" in part:
                        chunks.append(part["text"])
        self.assertEqual("".join(chunks), "Hello from mock")

        status, payload, _ = request_json(
            bridge.url + "/v1beta/models/mock-model:generateContent",
            {
                "contents": [{"role": "user", "parts": [{"text": "call a tool"}]}],
                "tools": [
                    {
                        "functionDeclarations": [
                            {
                                "name": "echo",
                                "description": "Echo text",
                                "parametersJsonSchema": {
                                    "type": "object",
                                    "properties": {"t": {"type": "string"}},
                                    "required": ["t"],
                                },
                            }
                        ]
                    }
                ],
            },
        )
        self.assertEqual(status, 200, payload)
        call = payload["candidates"][0]["content"]["parts"][0]["functionCall"]
        self.assertEqual(call["name"], "echo")
        self.assertEqual(call["args"], {"t": "hi"})
        self.assertEqual(self.mock.requests[-1]["tools"][0]["function"]["name"], "echo")

        status, payload, _ = request_json(
            bridge.url + "/v1beta/models/mock-model:countTokens",
            {"contents": [{"role": "user", "parts": [{"text": "hello world"}]}]},
        )
        self.assertEqual(status, 200, payload)
        self.assertGreater(payload["totalTokens"], 0)

    def test_anthropic_server_web_search_emulation(self):
        bridge = self._start()
        results = [{"title": "Hydra Docs", "url": "https://example.test/hydra", "snippet": "Hydra search works."}]
        with mock.patch("hydra_cli.bridge.websearch.run_search", return_value=results) as search:
            status, payload, _ = request_json(
                bridge.url + "/v1/messages",
                {
                    "model": "mock-model",
                    "max_tokens": 512,
                    "messages": [{"role": "user", "content": "Perform a web search for the query: hydra web search"}],
                    "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 8}],
                },
            )
            self.assertEqual(status, 200, payload)
            types = [block.get("type") for block in payload["content"]]
            self.assertEqual(types, ["server_tool_use", "web_search_tool_result", "text"])
            self.assertEqual(payload["content"][0]["input"], {"query": "hydra web search"})
            self.assertEqual(payload["content"][1]["content"][0]["url"], "https://example.test/hydra")
            self.assertIn("Hydra Docs", payload["content"][2]["text"])
            self.assertEqual(payload["stop_reason"], "end_turn")
            self.assertEqual(payload["usage"]["server_tool_use"]["web_search_requests"], 1)
            search.assert_called_once()

            raw = request_text(
                bridge.url + "/v1/messages",
                {
                    "model": "mock-model",
                    "max_tokens": 512,
                    "stream": True,
                    "messages": [{"role": "user", "content": "Perform a web search for the query: hydra streaming"}],
                    "tools": [{"type": "web_search_20250305", "name": "web_search"}],
                },
            )
            self.assertIn("server_tool_use", raw)
            self.assertIn("web_search_tool_result", raw)
            self.assertIn("Hydra Docs", raw)
            self.assertIn("message_stop", raw)
        self.assertEqual(self.mock.requests, [])

    def test_responses_web_search_loop_preserves_custom_tools(self):
        bridge = self._start()
        results = [{"title": "Hydra Search Result", "url": "https://example.test/result", "snippet": "Found it."}]
        with mock.patch("hydra_cli.bridge.websearch.run_search", return_value=results) as search:
            status, payload, _ = request_json(
                bridge.url + "/v1/responses",
                {
                    "model": "mock-model",
                    "stream": False,
                    "input": [
                        {"role": "user", "content": [{"type": "input_text", "text": "Search the web for hydra"}]}
                    ],
                    "tools": [
                        {"type": "web_search"},
                        {"type": "custom", "name": "apply_patch", "description": "Edit files"},
                    ],
                },
            )
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["status"], "completed")
            types = [item.get("type") for item in payload["output"]]
            self.assertIn("web_search_call", types)
            self.assertIn("message", types)
            search_item = next(item for item in payload["output"] if item["type"] == "web_search_call")
            self.assertEqual(search_item["action"]["query"], "hydra search test")
            message = next(item for item in payload["output"] if item["type"] == "message")
            self.assertEqual(message["content"][0]["text"], "Web answer from mock")
            search.assert_called_once()
            self.assertGreaterEqual(len(self.mock.requests), 2)
            first = self.mock.requests[0]
            names = [tool["function"]["name"] for tool in first["tools"]]
            self.assertIn("web_search", names)
            self.assertIn("apply_patch", names)
            patch_tool = next(tool for tool in first["tools"] if tool["function"]["name"] == "apply_patch")
            self.assertEqual(patch_tool["function"]["parameters"]["required"], ["input"])
            second = self.mock.requests[-1]
            tool_messages = [m for m in second["messages"] if m.get("role") == "tool"]
            self.assertTrue(tool_messages)
            self.assertIn("https://example.test/result", tool_messages[-1]["content"])

    def test_responses_mixed_web_search_and_client_tool(self):
        bridge = self._start()
        results = [{"title": "Hydra Mixed Result", "url": "https://example.test/mixed", "snippet": "Found it."}]
        with mock.patch("hydra_cli.bridge.websearch.run_search", return_value=results) as search:
            first_status, first, _ = request_json(
                bridge.url + "/v1/responses",
                {
                    "model": "mock-model",
                    "stream": False,
                    "prompt_cache_key": "mixed-session",
                    "input": [
                        {"role": "user", "content": [{"type": "input_text", "text": "mixed search hydra"}]}
                    ],
                    "tools": [
                        {"type": "web_search"},
                        {"type": "function", "name": "echo", "description": "echo", "parameters": {"type": "object"}},
                    ],
                },
            )
            self.assertEqual(first_status, 200, first)
            types = [item.get("type") for item in first["output"]]
            self.assertIn("web_search_call", types)
            self.assertIn("function_call", types)
            function_calls = [item for item in first["output"] if item["type"] == "function_call"]
            self.assertEqual([item["name"] for item in function_calls], ["echo"])
            search.assert_called_once()

            second_status, second, _ = request_json(
                bridge.url + "/v1/responses",
                {
                    "model": "mock-model",
                    "stream": False,
                    "prompt_cache_key": "mixed-session",
                    "input": [
                        {"role": "user", "content": [{"type": "input_text", "text": "mixed search hydra"}]},
                        {
                            "type": "function_call",
                            "call_id": "call_echo_1",
                            "name": "echo",
                            "arguments": '{"t": "hi"}',
                        },
                        {"type": "function_call_output", "call_id": "call_echo_1", "output": "hi"},
                    ],
                    "tools": [
                        {"type": "web_search"},
                        {"type": "function", "name": "echo", "description": "echo", "parameters": {"type": "object"}},
                    ],
                },
            )
            self.assertEqual(second_status, 200, second)
            message = next(item for item in second["output"] if item["type"] == "message")
            self.assertEqual(message["content"][0]["text"], "Mixed answer from mock")
            upstream_second = self.mock.requests[-1]
            system_text = "\n".join(
                str(m.get("content") or "")
                for m in upstream_second["messages"]
                if isinstance(m, dict) and m.get("role") == "system"
            )
            self.assertIn("Web search results from the previous turn", system_text)
            self.assertIn("https://example.test/mixed", system_text)


if __name__ == "__main__":
    unittest.main()
