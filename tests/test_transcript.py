"""Tests for the universal live transcript (normalization, capture, bridge)."""
import io
import json
import sys
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for path in (ROOT, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from hydra_cli.bridge import BridgeServer
from hydra_cli.transcript import (
    CaptureWriter,
    ResponseCapture,
    TranscriptRecorder,
    extract_file_changes,
    normalize_request,
)
from mock_openai import MockOpenAIServer


def blocks_of(entry):
    return entry.get("blocks") or []


def block_types(entry):
    return [block.get("type") for block in blocks_of(entry)]


class NormalizationTests(unittest.TestCase):
    def test_anthropic_history_with_thinking_tool_and_result(self):
        entries, system = normalize_request(
            "anthropic",
            {
                "system": "You are helpful",
                "messages": [
                    {"role": "user", "content": "Fix main.kt"},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "Plan the edit"},
                            {"type": "text", "text": "Updating the file"},
                            {
                                "type": "tool_use",
                                "id": "toolu_1",
                                "name": "Write",
                                "input": {"file_path": "src/main.kt", "content": "fun main() {}"},
                            },
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"},
                            {"type": "text", "text": "Continue"},
                        ],
                    },
                ],
            },
        )
        self.assertEqual(system, "You are helpful")
        self.assertEqual([e["role"] for e in entries], ["user", "assistant", "tool", "user"])
        self.assertEqual(entries[0]["blocks"][0]["text"], "Fix main.kt")
        assistant = entries[1]
        self.assertEqual(block_types(assistant), ["thinking", "text", "tool_use"])
        self.assertEqual(assistant["blocks"][0]["text"], "Plan the edit")
        self.assertEqual(assistant["blocks"][2]["name"], "Write")
        self.assertEqual(assistant["blocks"][2]["input"]["file_path"], "src/main.kt")
        self.assertEqual(assistant["blocks"][2]["files"], [{"path": "src/main.kt", "action": "written"}])
        tool = entries[2]
        self.assertEqual(tool["blocks"][0]["tool_use_id"], "toolu_1")
        self.assertEqual(tool["blocks"][0]["name"], "Write")
        self.assertEqual(tool["blocks"][0]["text"], "ok")
        self.assertEqual(entries[3]["blocks"][0]["text"], "Continue")

    def test_openai_chat_history_with_reasoning_and_tools(self):
        entries, system = normalize_request(
            "openai",
            {
                "messages": [
                    {"role": "system", "content": "Be brief"},
                    {"role": "user", "content": "Run ls"},
                    {
                        "role": "assistant",
                        "reasoning_content": "Need to list files",
                        "content": "Running it",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "Bash", "arguments": '{"command":"ls -la"}'},
                            },
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {"name": "Edit", "arguments": '{"file_path":"a.txt","old_string":"x","new_string":"y"}'},
                            },
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": "a.txt\nb.txt"},
                    {"role": "user", "content": "Thanks"},
                ],
            },
        )
        self.assertEqual(system, "Be brief")
        self.assertEqual([e["role"] for e in entries], ["user", "assistant", "tool", "user"])
        assistant = entries[1]
        self.assertEqual(block_types(assistant), ["thinking", "text", "tool_use", "tool_use"])
        self.assertEqual(assistant["blocks"][0]["text"], "Need to list files")
        self.assertEqual(assistant["blocks"][2]["input"], {"command": "ls -la"})
        self.assertEqual(assistant["blocks"][2].get("files", []), [])
        self.assertEqual(assistant["blocks"][3]["files"], [{"path": "a.txt", "action": "edited"}])
        result = entries[2]["blocks"][0]
        self.assertEqual(result["tool_use_id"], "call_1")
        self.assertEqual(result["name"], "Bash")
        self.assertIn("a.txt", result["text"])
        self.assertEqual(entries[3]["blocks"][0]["text"], "Thanks")

    def test_responses_history_with_reasoning_and_patch(self):
        entries, system = normalize_request(
            "responses",
            {
                "instructions": "Use tools",
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Add a file"}]},
                    {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Thinking about patch"}]},
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "apply_patch",
                        "arguments": json.dumps(
                            {"input": "*** Begin Patch\n*** Add File: src/a.py\n+print(1)\n*** End Patch"}
                        ),
                    },
                    {"type": "function_call_output", "call_id": "call_1", "output": "Success"},
                ],
            },
        )
        self.assertEqual(system, "Use tools")
        self.assertEqual([e["role"] for e in entries], ["user", "assistant", "tool"])
        assistant = entries[1]
        self.assertEqual(block_types(assistant), ["thinking", "tool_use"])
        self.assertEqual(assistant["blocks"][0]["text"], "Thinking about patch")
        tool_use = assistant["blocks"][1]
        self.assertEqual(tool_use["id"], "call_1")
        self.assertEqual(tool_use["name"], "apply_patch")
        self.assertEqual(tool_use["files"], [{"path": "src/a.py", "action": "created"}])
        result = entries[2]["blocks"][0]
        self.assertEqual(result["tool_use_id"], "call_1")
        self.assertEqual(result["name"], "apply_patch")
        self.assertEqual(result["text"], "Success")

    def test_gemini_history_with_thought_and_function_call(self):
        entries, system = normalize_request(
            "gemini",
            {
                "systemInstruction": {"parts": [{"text": "Gemini rules"}]},
                "contents": [
                    {"role": "user", "parts": [{"text": "Write a file"}]},
                    {
                        "role": "model",
                        "parts": [
                            {"text": "Let me think", "thought": True},
                            {"text": "Writing now"},
                            {"functionCall": {"name": "Write", "args": {"file_path": "out.txt", "content": "hi"}}},
                        ],
                    },
                    {
                        "role": "user",
                        "parts": [{"functionResponse": {"name": "Write", "response": {"result": "done"}}}],
                    },
                ],
            },
        )
        self.assertEqual(system, "Gemini rules")
        self.assertEqual([e["role"] for e in entries], ["user", "assistant", "tool"])
        assistant = entries[1]
        self.assertEqual(block_types(assistant), ["thinking", "text", "tool_use"])
        self.assertEqual(assistant["blocks"][0]["text"], "Let me think")
        tool_use = assistant["blocks"][2]
        self.assertEqual(tool_use["name"], "Write")
        self.assertEqual(tool_use["id"], "gemini-call-1")
        self.assertEqual(tool_use["files"], [{"path": "out.txt", "action": "written"}])
        result = entries[2]["blocks"][0]
        self.assertEqual(result["tool_use_id"], "gemini-call-1")
        self.assertEqual(result["name"], "Write")
        self.assertIn("done", result["text"])


class ResponseCaptureTests(unittest.TestCase):
    def test_anthropic_stream_builds_thinking_text_tool_and_live(self):
        recorder = TranscriptRecorder()
        events = []
        recorder.add_listener(events.append)
        capture = recorder.accept_request(
            "anthropic",
            {"system": "S", "messages": [{"role": "user", "content": "Write a file"}]},
        )
        self.assertTrue(recorder.snapshot()["working"])

        def sse(payload):
            return ("data: " + json.dumps(payload) + "\n\n").encode("utf-8")

        capture.feed(sse({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}))
        capture.feed(sse({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Plan it"}}))
        capture.feed(sse({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}))
        capture.feed(sse({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello"}}))
        time.sleep(0.09)
        capture.feed(sse({"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_9", "name": "Write", "input": {}}}))
        capture.feed(sse({"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"file_path":"a.txt",'}}))
        capture.feed(sse({"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '"content":"hi"}'}}))
        capture.feed(sse({"type": "content_block_stop", "index": 2}))
        self.assertIsNotNone(recorder.snapshot()["live"])
        capture.finish()

        snapshot = recorder.snapshot()
        self.assertFalse(snapshot["working"])
        self.assertIsNone(snapshot["live"])
        self.assertEqual([e["role"] for e in snapshot["entries"]], ["user", "assistant"])
        assistant = snapshot["entries"][1]
        self.assertEqual(block_types(assistant), ["thinking", "text", "tool_use"])
        self.assertEqual(assistant["blocks"][0]["text"], "Plan it")
        self.assertEqual(assistant["blocks"][1]["text"], "Hello")
        tool = assistant["blocks"][2]
        self.assertEqual(tool["id"], "toolu_9")
        self.assertEqual(tool["input"], {"file_path": "a.txt", "content": "hi"})
        self.assertEqual(tool["files"], [{"path": "a.txt", "action": "written"}])

        live_messages = [m for m in events if m.get("type") == "live" and m.get("entry")]
        self.assertTrue(any("Plan it" in json.dumps(m["entry"]) for m in live_messages))
        self.assertEqual(events[-1]["type"], "transcript")
        self.assertEqual(len(events[-1]["entries"]), 2)

    def test_openai_chat_stream_tool_fragments_and_reasoning(self):
        recorder = TranscriptRecorder()
        capture = recorder.accept_request("openai", {"messages": [{"role": "user", "content": "go"}]})

        def chunk(delta):
            return ("data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n").encode("utf-8")

        capture.feed(chunk({"reasoning_content": "Think"}))
        capture.feed(chunk({"content": "Hi"}))
        capture.feed(chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "Write", "arguments": '{"file_path":'}}]}))
        capture.feed(chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"x.txt","content":"hi"}'}}]}))
        capture.feed(b"data: [DONE]\n\n")
        capture.finish()

        assistant = recorder.snapshot()["entries"][1]
        self.assertEqual(block_types(assistant), ["thinking", "text", "tool_use"])
        self.assertEqual(assistant["blocks"][0]["text"], "Think")
        self.assertEqual(assistant["blocks"][1]["text"], "Hi")
        tool = assistant["blocks"][2]
        self.assertEqual(tool["name"], "Write")
        self.assertEqual(tool["input"], {"file_path": "x.txt", "content": "hi"})
        self.assertEqual(tool["files"], [{"path": "x.txt", "action": "written"}])

    def test_responses_nonstream_body_and_gemini_stream(self):
        responses = ResponseCapture("responses")
        responses.feed(
            json.dumps(
                {
                    "output": [
                        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Plan"}]},
                        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done"}]},
                        {
                            "type": "function_call",
                            "call_id": "call_9",
                            "name": "Edit",
                            "arguments": '{"file_path":"src/a.py","old_string":"a","new_string":"b"}',
                        },
                    ]
                }
            ).encode("utf-8")
        )
        entry = responses.finish()
        self.assertEqual(block_types(entry), ["thinking", "text", "tool_use"])
        self.assertEqual(entry["blocks"][0]["text"], "Plan")
        self.assertEqual(entry["blocks"][1]["text"], "Done")
        self.assertEqual(entry["blocks"][2]["call_id"] if "call_id" in entry["blocks"][2] else entry["blocks"][2]["id"], "call_9")
        self.assertEqual(entry["blocks"][2]["files"], [{"path": "src/a.py", "action": "edited"}])

        gemini = ResponseCapture("gemini")
        gemini.feed(
            json.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "Gemini thinking", "thought": True},
                                    {"text": "Gemini answer"},
                                    {"functionCall": {"name": "Write", "args": {"file_path": "g.txt", "content": "x"}}},
                                ]
                            }
                        }
                    ]
                }
            ).encode("utf-8")
        )
        entry = gemini.finish()
        self.assertEqual(block_types(entry), ["thinking", "text", "tool_use"])
        self.assertEqual(entry["blocks"][0]["text"], "Gemini thinking")
        self.assertEqual(entry["blocks"][1]["text"], "Gemini answer")
        self.assertEqual(entry["blocks"][2]["name"], "Write")
        self.assertEqual(entry["blocks"][2]["files"], [{"path": "g.txt", "action": "written"}])

    def test_capture_writer_skips_http_headers(self):
        delegate = io.BytesIO()
        capture = ResponseCapture("openai")
        writer = CaptureWriter(delegate, capture)
        body = b'{"choices":[{"message":{"role":"assistant","content":"Hello from body"}}]}'
        writer.write(b"HTTP/1.1 200 OK\r\nServer: BaseHTTP\r\n")
        writer.write(b"Content-Type: application/json\r\n\r\n")
        writer.write(body)
        writer.flush()
        entry = capture.finish()
        self.assertEqual(entry["blocks"], [{"type": "text", "text": "Hello from body"}])
        self.assertTrue(delegate.getvalue().startswith(b"HTTP/1.1 200 OK"))
        self.assertTrue(delegate.getvalue().endswith(body))

    def test_file_change_extraction_for_patch_and_tools(self):
        patch = "*** Begin Patch\n*** Add File: a.py\n+x\n*** Update File: b.py\n@@\n-y\n+z\n*** Delete File: c.py\n*** End Patch"
        self.assertEqual(
            extract_file_changes("apply_patch", {"input": patch}),
            [
                {"path": "a.py", "action": "created"},
                {"path": "b.py", "action": "edited"},
                {"path": "c.py", "action": "deleted"},
            ],
        )
        self.assertEqual(
            extract_file_changes("Edit", {"file_path": "x.py", "old_string": "a", "new_string": "b"}),
            [{"path": "x.py", "action": "edited"}],
        )
        self.assertEqual(extract_file_changes("Read", {"file_path": "x.py"}), [])


class RecorderTests(unittest.TestCase):
    def test_reconciliation_preserves_thinking_when_cli_omits_it(self):
        recorder = TranscriptRecorder()
        first = recorder.accept_request(
            "anthropic",
            {"system": "S", "messages": [{"role": "user", "content": "hi"}]},
        )
        first.feed(b'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n')
        first.feed(b'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Hidden plan"}}\n\n')
        first.feed(b'data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}\n\n')
        first.feed(b'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Hello"}}\n\n')
        first.finish()

        second = recorder.accept_request(
            "anthropic",
            {
                "system": "S",
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": [{"type": "text", "text": "Hello"}]},
                    {"role": "user", "content": "next"},
                ],
            },
        )
        snapshot = recorder.snapshot()
        assistant = [e for e in snapshot["entries"] if e["role"] == "assistant"][0]
        self.assertEqual(block_types(assistant), ["thinking", "text"])
        self.assertEqual(assistant["blocks"][0]["text"], "Hidden plan")
        self.assertEqual(assistant["blocks"][1]["text"], "Hello")
        self.assertEqual([e["role"] for e in snapshot["entries"]], ["user", "assistant", "user"])
        second.feed(b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n')
        second.feed(b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Next"}}\n\n')
        second.finish()
        self.assertEqual(len(recorder.snapshot()["entries"]), 4)

    def test_subagent_side_conversation_is_hidden(self):
        recorder = TranscriptRecorder()
        main = recorder.accept_request(
            "anthropic",
            {"system": "Main system", "messages": [{"role": "user", "content": "main question"}]},
        )
        main.feed(b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n')
        main.feed(b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Main answer"}}\n\n')
        main.finish()
        before = recorder.snapshot()

        sub = recorder.accept_request(
            "anthropic",
            {"system": "Subagent system", "messages": [{"role": "user", "content": "secret subagent task"}]},
        )
        sub.feed(b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n')
        sub.feed(b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"secret subagent answer"}}\n\n')
        sub.finish()
        after = recorder.snapshot()
        self.assertEqual(after["entries"], before["entries"])
        self.assertNotIn("subagent", json.dumps(after))

        followup = recorder.accept_request(
            "anthropic",
            {
                "system": "Main system",
                "messages": [
                    {"role": "user", "content": "main question"},
                    {"role": "assistant", "content": [{"type": "text", "text": "Main answer"}]},
                    {"role": "user", "content": "follow up"},
                ],
            },
        )
        self.assertTrue(recorder.snapshot()["working"])
        followup.finish()
        self.assertEqual(len(recorder.snapshot()["entries"]), 3)
        self.assertNotIn("subagent", json.dumps(recorder.snapshot()))

    def test_entries_are_trimmed_and_flagged(self):
        recorder = TranscriptRecorder(max_entries=2)
        history = []
        for index in range(3):
            history.append({"role": "user", "content": f"q{index}"})
            capture = recorder.accept_request("anthropic", {"system": "S", "messages": history})
            text = f"a{index}"
            capture.feed(
                (
                    'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                    'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"' + text + '"}}\n\n'
                ).encode()
            )
            capture.finish()
            history.append({"role": "assistant", "content": [{"type": "text", "text": text}]})
        snapshot = recorder.snapshot()
        self.assertEqual(len(snapshot["entries"]), 2)
        self.assertTrue(snapshot["truncated"])
        self.assertEqual([e["role"] for e in snapshot["entries"]], ["user", "assistant"])
        self.assertEqual(snapshot["entries"][0]["blocks"][0]["text"], "q2")
        self.assertEqual(snapshot["entries"][1]["blocks"][0]["text"], "a2")


class BridgeTranscriptIntegrationTests(unittest.TestCase):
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

    @classmethod
    def tearDownClass(cls):
        cls.mock.stop()

    def setUp(self):
        self.mock.requests.clear()
        self.mock.headers.clear()
        self.recorder = TranscriptRecorder()
        self.bridge = BridgeServer(self.provider, timeout=10, transcript=self.recorder).start()

    def tearDown(self):
        self.bridge.stop()

    def wait_settled(self, timeout=2.0):
        deadline = time.time() + timeout
        snapshot = self.recorder.snapshot()
        while time.time() < deadline and (snapshot.get("working") or snapshot.get("live") is not None):
            time.sleep(0.02)
            snapshot = self.recorder.snapshot()
        return snapshot

    def post(self, path, payload):
        request = urllib.request.Request(
            self.bridge.url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode("utf-8")

    def test_anthropic_stream_tool_captured(self):
        status, _ = self.post(
            "/v1/messages",
            {
                "model": "mock-model",
                "max_tokens": 64,
                "stream": True,
                "tools": [{"name": "echo", "input_schema": {"type": "object"}}],
                "messages": [{"role": "user", "content": "call echo"}],
            },
        )
        self.assertEqual(status, 200)
        snapshot = self.wait_settled()
        self.assertFalse(snapshot["working"])
        self.assertIsNone(snapshot["live"])
        self.assertEqual([e["role"] for e in snapshot["entries"]], ["user", "assistant"])
        assistant = snapshot["entries"][1]
        self.assertEqual(block_types(assistant), ["tool_use"])
        self.assertEqual(assistant["blocks"][0]["name"], "echo")
        self.assertEqual(assistant["blocks"][0]["input"], {"t": "hi"})

    def test_openai_chat_nonstream_tool_captured(self):
        status, _ = self.post(
            "/v1/chat/completions",
            {
                "model": "mock-model",
                "stream": False,
                "tools": [{"type": "function", "function": {"name": "echo", "parameters": {"type": "object"}}}],
                "messages": [
                    {"role": "system", "content": "S"},
                    {"role": "user", "content": "echo please"},
                ],
            },
        )
        self.assertEqual(status, 200)
        snapshot = self.wait_settled()
        self.assertEqual([e["role"] for e in snapshot["entries"]], ["user", "assistant"])
        assistant = snapshot["entries"][1]
        self.assertEqual(block_types(assistant), ["tool_use"])
        self.assertEqual(assistant["blocks"][0]["name"], "echo")
        self.assertEqual(assistant["blocks"][0]["input"], {"t": "hi"})

    def test_anthropic_thinking_stream_captured(self):
        status, _ = self.post(
            "/v1/messages",
            {
                "model": "mock-model",
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "think please"}],
            },
        )
        self.assertEqual(status, 200)
        assistant = self.wait_settled()["entries"][1]
        self.assertEqual(block_types(assistant), ["thinking", "text"])
        self.assertEqual(assistant["blocks"][1]["text"], "Answer")

    def test_responses_stream_captured(self):
        status, _ = self.post(
            "/v1/responses",
            {"model": "mock-model", "stream": True, "input": "hi"},
        )
        self.assertEqual(status, 200)
        snapshot = self.wait_settled()
        self.assertEqual([e["role"] for e in snapshot["entries"]], ["user", "assistant"])
        assistant = snapshot["entries"][1]
        self.assertEqual(block_types(assistant), ["text"])
        self.assertEqual(assistant["blocks"][0]["text"], "Hello from responses mock")


if __name__ == "__main__":
    unittest.main()
