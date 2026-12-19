import json
import os
import sys
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for path in (ROOT, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from hydra_cli.bridge import (
    BridgeServer,
    anthropic_to_openai_request,
    convert_messages,
    convert_tools,
    estimate_tokens,
    openai_to_anthropic_response,
)
from mock_openai import MockOpenAIServer


def post_json(url, payload, headers=None):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, response.read().decode("utf-8")


def parse_sse(raw):
    events = []
    for block in raw.strip().split("\n\n"):
        event = None
        data = None
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        if event:
            events.append((event, data))
    return events


class ConversionTests(unittest.TestCase):
    def test_messages_with_tools_and_results(self):
        body = {
            "system": [{"type": "text", "text": "Be brief"}],
            "messages": [
                {"role": "user", "content": "List files"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "hidden"},
                        {"type": "text", "text": "Running ls"},
                        {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {"cmd": "ls"}},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "a.txt"}]},
                        {"type": "text", "text": "Now summarize"},
                    ],
                },
            ],
            "tools": [{"name": "bash", "description": "Run", "input_schema": {"type": "object", "properties": {"cmd": {"type": "string"}}}}],
            "tool_choice": {"type": "tool", "name": "bash"},
            "max_tokens": 200,
            "temperature": 0.2,
            "stop_sequences": ["STOP"],
        }
        req = anthropic_to_openai_request(body, {"model": "fallback"})
        self.assertEqual(req["model"], "fallback")
        self.assertEqual(req["max_tokens"], 200)
        self.assertEqual(req["temperature"], 0.2)
        self.assertEqual(req["stop"], ["STOP"])
        roles = [m["role"] for m in req["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "user"])
        assistant = req["messages"][2]
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "bash")
        self.assertEqual(json.loads(assistant["tool_calls"][0]["function"]["arguments"]), {"cmd": "ls"})
        self.assertEqual(req["messages"][3]["tool_call_id"], "toolu_1")
        self.assertEqual(req["messages"][4]["content"], "Now summarize")
        self.assertEqual(req["tools"][0]["function"]["parameters"]["type"], "object")
        self.assertEqual(req["tool_choice"], {"type": "function", "function": {"name": "bash"}})

    def test_response_conversion(self):
        payload = {
            "id": "chatcmpl-1",
            "model": "m",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Hello",
                        "tool_calls": [
                            {"id": "call_9", "type": "function", "function": {"name": "echo", "arguments": '{"t": "hi"}'}}
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        msg = openai_to_anthropic_response(payload, "m")
        self.assertEqual(msg["stop_reason"], "tool_use")
        self.assertEqual(msg["content"][0], {"type": "text", "text": "Hello"})
        self.assertEqual(msg["content"][1]["input"], {"t": "hi"})
        self.assertEqual(msg["usage"], {"input_tokens": 10, "output_tokens": 3})

    def test_estimate_tokens_positive(self):
        self.assertGreater(estimate_tokens({"messages": [{"role": "user", "content": "hello"}]}), 0)


class BridgeIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = MockOpenAIServer().start()
        cls.provider = {
            "id": "mock",
            "label": "Mock",
            "url": cls.mock.v1_url,
            "protocol": "openai",
            "model": "mock-model",
            "auth": "bearer",
            "api_key": "test-key",
        }
        cls.bridge = BridgeServer(cls.provider, timeout=10).start()

    @classmethod
    def tearDownClass(cls):
        cls.bridge.stop()
        cls.mock.stop()

    def setUp(self):
        self.mock.requests.clear()
        self.mock.headers.clear()

    def test_health_and_models(self):
        with urllib.request.urlopen(self.bridge.url + "/health", timeout=5) as response:
            data = json.loads(response.read())
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["provider"], "mock")
        with urllib.request.urlopen(self.bridge.url + "/v1/models", timeout=5) as response:
            data = json.loads(response.read())
        self.assertEqual(data["data"][0]["id"], "mock-model")

    def test_nonstream_text(self):
        status, raw = post_json(
            self.bridge.url + "/v1/messages",
            {"model": "mock-model", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["type"], "message")
        self.assertEqual(data["content"][0]["text"], "Hello from mock")
        self.assertEqual(data["stop_reason"], "end_turn")
        self.assertEqual(data["usage"], {"input_tokens": 11, "output_tokens": 5})
        self.assertEqual(self.mock.requests[0]["model"], "mock-model")
        self.assertEqual(self.mock.headers[0].get("authorization"), "Bearer test-key")

    def test_nonstream_tool(self):
        status, raw = post_json(
            self.bridge.url + "/v1/messages",
            {
                "model": "mock-model",
                "max_tokens": 64,
                "tools": [{"name": "echo", "input_schema": {"type": "object", "properties": {"t": {"type": "string"}}}}],
                "messages": [{"role": "user", "content": "call echo"}],
            },
        )
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["stop_reason"], "tool_use")
        tool = [b for b in data["content"] if b["type"] == "tool_use"][0]
        self.assertEqual(tool["name"], "echo")
        self.assertEqual(tool["input"], {"t": "hi"})

    def test_streaming_text(self):
        status, raw = post_json(
            self.bridge.url + "/v1/messages",
            {"model": "mock-model", "max_tokens": 32, "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 200)
        events = parse_sse(raw)
        names = [name for name, _ in events]
        self.assertEqual(names[0], "message_start")
        self.assertIn("content_block_start", names)
        self.assertIn("content_block_delta", names)
        self.assertEqual(names[-2:], ["message_delta", "message_stop"])
        text = "".join(
            data["delta"]["text"]
            for name, data in events
            if name == "content_block_delta" and data["delta"]["type"] == "text_delta"
        )
        self.assertEqual(text, "Hello from mock")
        delta = [data for name, data in events if name == "message_delta"][0]
        self.assertEqual(delta["delta"]["stop_reason"], "end_turn")
        self.assertEqual(delta["usage"]["output_tokens"], 5)

    def test_streaming_tool_call(self):
        status, raw = post_json(
            self.bridge.url + "/v1/messages",
            {
                "model": "mock-model",
                "max_tokens": 64,
                "stream": True,
                "tools": [{"name": "echo", "input_schema": {"type": "object", "properties": {"t": {"type": "string"}}}}],
                "messages": [{"role": "user", "content": "call echo"}],
            },
        )
        self.assertEqual(status, 200)
        events = parse_sse(raw)
        starts = [data["content_block"] for name, data in events if name == "content_block_start"]
        self.assertEqual(starts[0]["type"], "tool_use")
        self.assertEqual(starts[0]["name"], "echo")
        fragments = [
            data["delta"]["partial_json"]
            for name, data in events
            if name == "content_block_delta" and data["delta"]["type"] == "input_json_delta"
        ]
        self.assertEqual(json.loads("".join(fragments)), {"t": "hi"})
        delta = [data for name, data in events if name == "message_delta"][0]
        self.assertEqual(delta["delta"]["stop_reason"], "tool_use")
        self.assertEqual(events[-1][0], "message_stop")

    def test_streaming_thinking(self):
        status, raw = post_json(
            self.bridge.url + "/v1/messages",
            {"model": "mock-model", "max_tokens": 32, "stream": True, "messages": [{"role": "user", "content": "think please"}]},
        )
        self.assertEqual(status, 200)
        events = parse_sse(raw)
        types = [data["delta"]["type"] for name, data in events if name == "content_block_delta"]
        self.assertEqual(types, ["thinking_delta", "text_delta"])
        self.assertEqual(events[-1][0], "message_stop")

    def test_count_tokens(self):
        status, raw = post_json(
            self.bridge.url + "/v1/messages/count_tokens",
            {"model": "mock-model", "messages": [{"role": "user", "content": "hello there"}]},
        )
        self.assertEqual(status, 200)
        self.assertGreater(json.loads(raw)["input_tokens"], 0)

    def test_tool_result_history_roundtrip(self):
        status, _ = post_json(
            self.bridge.url + "/v1/messages",
            {
                "model": "mock-model",
                "max_tokens": 32,
                "messages": [
                    {"role": "user", "content": "run"},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "toolu_x", "name": "echo", "input": {"t": "hi"}}
                        ],
                    },
                    {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "toolu_x", "content": "hi"}],
                    },
                ],
            },
        )
        self.assertEqual(status, 200)
        sent = self.mock.requests[0]
        roles = [m["role"] for m in sent["messages"]]
        self.assertEqual(roles, ["user", "assistant", "tool"])
        self.assertEqual(sent["messages"][2]["tool_call_id"], "toolu_x")
        self.assertEqual(sent["messages"][2]["content"], "hi")

    def test_upstream_error_is_translated(self):
        bad = BridgeServer({**self.provider, "url": "http://127.0.0.1:1/v1"}, timeout=2).start()
        try:
            request = urllib.request.Request(
                bad.url + "/v1/messages",
                data=json.dumps({"model": "m", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 502)
            body = json.loads(ctx.exception.read())
            self.assertEqual(body["type"], "error")
        finally:
            bad.stop()


if __name__ == "__main__":
    unittest.main()
