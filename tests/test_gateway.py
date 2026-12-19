import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for path in (ROOT, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from hydra_cli.bridge import BridgeServer, COMPACT_MARKER
from hydra_cli.catalog import get_catalog, limits_for, resolve_model
from hydra_cli.usage import read_usage, reset_usage
from mock_openai import MockOpenAIServer


def request_json(url, payload=None, method=None, headers=None):
    if method is None:
        method = "GET" if payload is None else "POST"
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

    def tearDown(self):
        self.mock.stop()
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def _start(self, provider=None, catalog=None):
        bridge = BridgeServer(provider or self.provider, timeout=10, catalog=catalog).start()
        self.addCleanup(bridge.stop)
        return bridge

    def test_catalog_discovers_multiple_models_and_limits(self):
        rows = get_catalog(self.provider)
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(by_id["mock-model"]["context"], 32768)
        self.assertEqual(by_id["mock-model"]["max_output"], 4096)
        self.assertEqual(by_id["mock-small-ctx"]["context"], 1200)
        self.assertEqual(by_id["mock-small-ctx"]["max_output"], 128)
        self.assertEqual(resolve_model(self.provider, "mock-small-ctx", rows), "mock-small-ctx")
        self.assertEqual(resolve_model(self.provider, "hydra-mock/mock-model", rows), "mock-model")
        self.assertEqual(limits_for(self.provider, "mock-small-ctx", rows), (1200, 128))
        with self.assertRaises(Exception):
            resolve_model(self.provider, "does-not-exist", rows)

    def test_single_model_provider_accepts_cloud_aliases(self):
        provider = {**self.provider, "protocol": "anthropic"}
        rows = [{"id": "mock-model", "context": 32768, "max_output": 4096}]
        self.assertEqual(resolve_model(provider, "claude-sonnet-4-5", rows), "mock-model")
        self.assertEqual(resolve_model(provider, "sonnet", rows), "mock-model")
        self.assertEqual(resolve_model(provider, "", rows), "mock-model")

    def test_models_endpoint_has_catalog_and_limits(self):
        bridge = self._start()
        status, payload, _ = request_json(bridge.url + "/v1/models")
        self.assertEqual(status, 200)
        self.assertFalse(payload["has_more"])
        by_id = {row["id"]: row for row in payload["data"]}
        self.assertEqual(by_id["mock-small-ctx"]["context_window"], 1200)
        self.assertEqual(by_id["mock-small-ctx"]["max_output_tokens"], 128)
        self.assertEqual(by_id["mock-model"]["type"], "model")
        status, health, _ = request_json(bridge.url + "/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["models"], 2)

    def test_openai_proxy_switches_model_clamps_output_and_counts_usage(self):
        bridge = self._start()
        status, payload, headers = request_json(
            bridge.url + "/v1/chat/completions",
            {
                "model": "mock-small-ctx",
                "max_tokens": 9999,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["choices"][0]["message"]["content"], "Hello from mock")
        sent = self.mock.requests[-1]
        self.assertEqual(sent["model"], "mock-small-ctx")
        self.assertEqual(sent["max_tokens"], 128)
        self.assertIn("X-Hydra-Model", headers)
        self.assertEqual(headers["X-Hydra-Model"], "mock-small-ctx")
        usage = read_usage()
        self.assertEqual(usage["requests"], 1)
        self.assertEqual(usage["input_tokens"], 11)
        self.assertEqual(usage["output_tokens"], 5)
        self.assertIn("mock-small-ctx", usage["models"])
        self.assertEqual(usage["last"]["model"], "mock-small-ctx")
        self.assertIsNotNone(usage["last"]["context_utilization_pct"])
        status, stats, _ = request_json(bridge.url + "/stats")
        self.assertEqual(status, 200)
        self.assertEqual(stats["session"]["requests"], 1)

    def test_anthropic_translation_clamps_and_switches(self):
        bridge = self._start()
        status, payload, headers = request_json(
            bridge.url + "/v1/messages",
            {
                "model": "mock-small-ctx",
                "max_tokens": 9999,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["content"][0]["text"], "Hello from mock")
        self.assertEqual(payload["usage"]["input_tokens"], 11)
        sent = self.mock.requests[-1]
        self.assertEqual(sent["model"], "mock-small-ctx")
        self.assertEqual(sent["max_tokens"], 128)
        self.assertEqual(headers["X-Hydra-Max-Output"], "128")

    def test_unknown_model_errors_clearly(self):
        bridge = self._start()
        status, payload, _ = request_json(
            bridge.url + "/v1/messages",
            {"model": "missing-model", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["type"], "invalid_request_error")
        self.assertIn("Available", payload["error"]["message"])
        status, payload, _ = request_json(
            bridge.url + "/v1/chat/completions",
            {"model": "missing-model", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 400)
        self.assertIn("Unknown model", payload["error"]["message"])

    def _long_messages(self):
        messages = [{"role": "system", "content": "Keep all file paths and commands."}]
        for index in range(6):
            messages.append({"role": "user", "content": f"user turn {index} " + ("x" * 600)})
            messages.append({"role": "assistant", "content": f"assistant turn {index} " + ("y" * 600)})
        messages.append({"role": "user", "content": "Final question."})
        return messages

    def test_compaction_on_openai_route(self):
        bridge = self._start()
        status, payload, headers = request_json(
            bridge.url + "/v1/chat/completions",
            {
                "model": "mock-small-ctx",
                "max_tokens": 64,
                "messages": self._long_messages(),
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(headers["X-Hydra-Compacted"], "1")
        self.assertTrue(
            any(
                any(
                    m.get("role") == "system" and "compact conversation history" in str(m.get("content") or "")
                    for m in req.get("messages") or []
                )
                for req in self.mock.requests
            ),
            "a summary call should be made",
        )
        final = self.mock.requests[-1]
        self.assertTrue(any(COMPACT_MARKER in str(m.get("content") or "") for m in final.get("messages") or []) )
        self.assertLess(len(final["messages"]), len(self._long_messages()))
        self.assertIn("Compacted summary.", json.dumps(final["messages"]))
        usage = read_usage()
        self.assertEqual(usage["compactions"], 1)
        self.assertTrue(usage["last"]["compacted"])

    def test_compaction_on_anthropic_route(self):
        bridge = self._start()
        status, payload, headers = request_json(
            bridge.url + "/v1/messages",
            {
                "model": "mock-small-ctx",
                "max_tokens": 64,
                "system": "Keep all file paths and commands.",
                "messages": self._long_messages()[1:],
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(headers["X-Hydra-Compacted"], "1")
        final = self.mock.requests[-1]
        self.assertTrue(any(COMPACT_MARKER in str(m.get("content") or "") for m in final.get("messages") or []))
        self.assertLess(len(final["messages"]), len(self._long_messages()))
        self.assertEqual(read_usage()["compactions"], 1)

    def test_anthropic_native_passthrough_and_streaming_usage(self):
        provider = {
            "id": "anth",
            "label": "Anthropic Mock",
            "url": self.mock.base_url,
            "protocol": "anthropic",
            "model": "mock-model",
            "auth": "none",
        }
        bridge = self._start(provider, catalog=[{"id": "mock-model", "context": 32768, "max_output": 4096}])
        status, payload, _ = request_json(
            bridge.url + "/v1/messages",
            {"model": "mock-model", "max_tokens": 9999, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["content"][0]["text"], "Hello from anthropic mock")
        self.assertEqual(self.mock.paths[-1], "/v1/messages")
        self.assertEqual(self.mock.requests[-1]["max_tokens"], 4096)
        usage = read_usage()
        self.assertEqual(usage["requests"], 1)
        self.assertEqual(usage["input_tokens"], 11)
        self.assertEqual(usage["cached_tokens"], 2)
        self.assertEqual(usage["output_tokens"], 4)

        # Streaming native passthrough relays Anthropic SSE and counts usage.
        request = urllib.request.Request(
            bridge.url + "/v1/messages",
            data=json.dumps({"model": "mock-model", "max_tokens": 16, "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode()
        self.assertIn("event: message_start", raw)
        self.assertIn("Hello from anthropic mock", raw)
        self.assertEqual(read_usage()["requests"], 2)
        self.assertEqual(read_usage()["output_tokens"], 8)

    def test_openai_clients_against_anthropic_only_provider(self):
        provider = {
            "id": "anth",
            "label": "Anthropic Mock",
            "url": self.mock.base_url,
            "protocol": "anthropic",
            "model": "mock-model",
            "auth": "none",
        }
        bridge = self._start(provider, catalog=[{"id": "mock-model", "context": 32768, "max_output": 4096}])

        # Chat completions, translated to Anthropic and back.
        status, payload, headers = request_json(
            bridge.url + "/v1/chat/completions",
            {"model": "mock-model", "max_tokens": 9999, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["object"], "chat.completion")
        self.assertEqual(payload["choices"][0]["message"]["content"], "Hello from anthropic mock")
        self.assertEqual(self.mock.paths[-1], "/v1/messages")
        sent = self.mock.requests[-1]
        self.assertEqual(sent["model"], "mock-model")
        self.assertEqual(sent["max_tokens"], 4096)
        self.assertEqual(sent["messages"][0]["content"][0]["type"], "text")
        self.assertEqual(headers["X-Hydra-Max-Output"], "4096")

        # Tool calls convert in both directions.
        status, payload, _ = request_json(
            bridge.url + "/v1/chat/completions",
            {
                "model": "mock-model",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "use a tool"}],
                "tools": [{"type": "function", "function": {"name": "echo", "parameters": {"type": "object", "properties": {"t": {"type": "string"}}}}}],
            },
        )
        self.assertEqual(status, 200, payload)
        message = payload["choices"][0]["message"]
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "echo")
        self.assertEqual(json.loads(message["tool_calls"][0]["function"]["arguments"]), {"t": "hi"})
        self.assertEqual(payload["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(self.mock.requests[-1]["tools"][0]["name"], "echo")

        # Streaming chat SSE.
        request = urllib.request.Request(
            bridge.url + "/v1/chat/completions",
            data=json.dumps({"model": "mock-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode()
        self.assertIn("Hello from anthropic mock", raw)
        self.assertIn("chat.completion.chunk", raw)
        self.assertIn("data: [DONE]", raw)

        # OpenAI Responses, translated to Anthropic and back, with tools history.
        status, payload, _ = request_json(
            bridge.url + "/v1/responses",
            {
                "model": "mock-model",
                "max_output_tokens": 9999,
                "instructions": "Be brief.",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["object"], "response")
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["output"][0]["content"][0]["text"], "Hello from anthropic mock")
        self.assertEqual(self.mock.paths[-1], "/v1/messages")
        self.assertEqual(self.mock.requests[-1]["max_tokens"], 4096)
        self.assertEqual(self.mock.requests[-1]["system"], "Be brief.")

        # Streaming Responses SSE for Codex-style clients.
        request = urllib.request.Request(
            bridge.url + "/v1/responses",
            data=json.dumps({"model": "mock-model", "stream": True, "input": "hi"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode()
        self.assertIn("event: response.created", raw)
        self.assertIn("event: response.output_text.delta", raw)
        self.assertIn("Hello from anthropic mock", raw)
        self.assertIn("event: response.completed", raw)
        usage = read_usage()
        self.assertGreaterEqual(usage["requests"], 5)
        self.assertEqual(usage["models"]["mock-model"]["provider"], "anth")
        self.assertEqual(usage["cached_tokens"], 2 * 5)

    def test_responses_proxy_limits_and_counts(self):
        bridge = self._start()
        status, payload, headers = request_json(
            bridge.url + "/v1/responses",
            {"model": "mock-small-ctx", "input": "hi", "max_output_tokens": 9999, "stream": False},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(self.mock.paths[-1], "/v1/responses")
        sent = self.mock.requests[-1]
        self.assertEqual(sent["model"], "mock-small-ctx")
        self.assertEqual(sent["max_output_tokens"], 128)
        self.assertEqual(headers["X-Hydra-Model"], "mock-small-ctx")
        usage = read_usage()
        self.assertEqual(usage["requests"], 1)
        self.assertEqual(usage["input_tokens"], 10)
        self.assertEqual(usage["output_tokens"], 4)

    def test_no_room_for_answer_is_clear_error_not_one_token(self):
        provider = {
            "id": "tiny",
            "label": "Tiny",
            "url": self.mock.v1_url,
            "protocol": "openai",
            "model": "tiny-model",
            "auth": "bearer",
        }
        bridge = self._start(provider, catalog=[{"id": "tiny-model", "context": 300, "max_output": 128}])
        status, payload, _ = request_json(
            bridge.url + "/v1/chat/completions",
            {
                "model": "tiny-model",
                "max_tokens": 128,
                "messages": [
                    {"role": "system", "content": "rules " * 600},
                    {"role": "user", "content": "hi"},
                ],
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("context window", payload["error"]["message"])
        self.assertIn("300", payload["error"]["message"])
        self.assertFalse(
            any(req.get("messages") and len(req["messages"]) == 2 and req["messages"][0].get("role") == "system" and "rules" in str(req["messages"][0].get("content")) and not any("compact conversation history" in str(m.get("content") or "") for m in req["messages"]) for req in self.mock.requests),
            "the oversized request must not be forwarded with a 1-token budget",
        )
        self.assertTrue(read_usage()["last"]["error"])

    def test_tool_limit_adaptation_keeps_core_tools(self):
        capped = MockOpenAIServer(max_tools=2).start()
        self.addCleanup(capped.stop)
        provider = {
            "id": "capped",
            "label": "Capped",
            "url": capped.v1_url,
            "protocol": "openai",
            "model": "mock-model",
            "auth": "bearer",
        }
        bridge = self._start(provider, catalog=[{"id": "mock-model", "context": 32768, "max_output": 4096}])
        tools = [
            {"type": "function", "function": {"name": "extra_a", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "write", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "extra_b", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}},
        ]
        status, payload, _ = request_json(
            bridge.url + "/v1/chat/completions",
            {"model": "mock-model", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}], "tools": tools},
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(capped.requests[0]["tools"] and len(capped.requests[0]["tools"]), 4)
        self.assertEqual(len(capped.requests[-1]["tools"]), 2)
        kept = [tool["function"]["name"] for tool in capped.requests[-1]["tools"]]
        self.assertEqual(kept, ["write", "bash"])

        # Anthropic translation path adapts as well.
        status, payload, _ = request_json(
            bridge.url + "/v1/messages",
            {
                "model": "mock-model",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [
                    {"name": "extra_a", "input_schema": {"type": "object"}},
                    {"name": "read", "input_schema": {"type": "object"}},
                    {"name": "extra_b", "input_schema": {"type": "object"}},
                ],
            },
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual([tool["function"]["name"] for tool in capped.requests[-1]["tools"]], ["read", "extra_a"])

    def test_usage_and_model_commands(self):
        bridge = self._start()
        status, _, _ = request_json(
            bridge.url + "/v1/chat/completions",
            {"model": "mock-small-ctx", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 200)
        env = {
            **self.old_env,
            "HYDRA_HOME": self.tmp.name,
            "NO_COLOR": "1",
            "HOME": self.tmp.name,
        }
        result = subprocess.run([sys.executable, str(ROOT / "hydra"), "usage", "--json"], env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertGreaterEqual(payload["requests"], 1)
        self.assertIn("mock-small-ctx", payload["models"])
        text = subprocess.run([sys.executable, str(ROOT / "hydra"), "usage"], env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("Hydra utilization", text.stdout)
        self.assertIn("mock-small-ctx", text.stdout)

        # Configure the provider and test `hydra model`.
        add = subprocess.run([sys.executable, str(ROOT / "hydra"), "add", "mock", "--url", self.mock.v1_url, "--no-probe"], env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(add.returncode, 0, add.stderr)
        selected = subprocess.run([sys.executable, str(ROOT / "hydra"), "model", "mock-small-ctx", "--json"], env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(selected.returncode, 0, selected.stderr)
        data = json.loads(selected.stdout)
        self.assertEqual(data["model"], "mock-small-ctx")
        self.assertEqual(data["context"], 1200)
        self.assertEqual(data["max_output"], 128)
        self.assertTrue(data["changed"])
        cfg = json.loads((Path(self.tmp.name) / "config.json").read_text())
        self.assertEqual(cfg["providers"]["mock"]["model"], "mock-small-ctx")
        self.assertEqual(cfg["providers"]["mock"]["context_window"], 1200)
        self.assertEqual(cfg["providers"]["mock"]["max_output"], 128)


if __name__ == "__main__":
    unittest.main()
