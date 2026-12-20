"""Tests for Hydra remote PTY sessions, discovery, pairing, and WebSocket streaming."""
import base64
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hydra_cli.remote import (
    DISCOVERY_MAGIC,
    PtySession,
    WebSocketReader,
    _set_wslconfig_mirrored,
    _windows_path_to_wsl,
    disable_session_remote,
    enable_session_remote,
    format_pairing_code,
    list_live_sessions,
    wsl_network_status,
    wsl_remote_guidance,
    ws_encode_frame,
)


def free_udp_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def masked_frame(opcode, payload):
    mask = b"\x12\x34\x56\x78"
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return bytes(header) + mask + masked


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"HYDRA_HOME": self.temp.name, "NO_COLOR": "1"})
        self.env.start()
        script = (
            "import sys\n"
            "print('READY', flush=True)\n"
            "for line in sys.stdin:\n"
            "    text = line.strip()\n"
            "    if text == 'exit':\n"
            "        break\n"
            "    print('ECHO:' + text, flush=True)\n"
        )
        self.session = PtySession(
            cmd=[sys.executable, "-u", "-c", script],
            env=os.environ.copy(),
            cwd=self.temp.name,
            agent="claude",
            agent_label="Claude Code",
        )
        self.thread = threading.Thread(target=self.session.run_local, daemon=True)
        self.thread.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            if list_live_sessions():
                break
            time.sleep(0.05)
        sessions = list_live_sessions()
        self.assertEqual(len(sessions), 1, "session host did not register")
        self.record = sessions[0]
        self.port = free_udp_port()
        response = enable_session_remote(
            self.record,
            port=0,
            discovery_port=self.port,
            bind="127.0.0.1",
            pairing=True,
        )
        self.remote = response["remote"]
        self.http_port = self.remote["port"]

    def tearDown(self):
        try:
            sessions = list_live_sessions()
            for record in sessions:
                try:
                    disable_session_remote(record)
                except Exception:
                    pass
        finally:
            try:
                self.session.write_input(b"exit\n")
            except Exception:
                pass
            self.thread.join(timeout=4)
            if self.thread.is_alive():
                try:
                    os.kill(self.session.pid, 9)
                except Exception:
                    pass
                self.thread.join(timeout=2)
            self.env.stop()
            self.temp.cleanup()

    def get_json(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.http_port}{path}", timeout=3) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def post_json(self, path, payload):
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.http_port}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_session_registry_and_remote_info(self):
        self.assertEqual(self.remote["session"]["id"], self.session.id)
        self.assertEqual(self.remote["session"]["agent_label"], "Claude Code")
        self.assertTrue(self.remote["pairing"])
        self.assertEqual(len(self.remote["pairing_code"]), 6)
        self.assertIn("://127.0.0.1:", self.remote["url"])
        self.assertEqual(format_pairing_code("123456"), "123 456")
        live = list_live_sessions()
        self.assertEqual(len(live), 1)
        self.assertTrue(live[0]["status"]["remote"]["enabled"])

    def test_info_hides_pairing_code(self):
        status, info = self.get_json("/api/info")
        self.assertEqual(status, 200)
        self.assertEqual(info["service"], "hydra-remote")
        self.assertTrue(info["pairing"])
        self.assertNotIn("pairing_code", json.dumps(info))
        self.assertEqual(info["session"]["id"], self.session.id)
        _, ping = self.get_json("/api/ping")
        self.assertEqual(ping["session_id"], self.session.id)

    def test_udp_discovery(self):
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(3)
        try:
            client.sendto(DISCOVERY_MAGIC, ("127.0.0.1", self.port))
            data, _ = client.recvfrom(4096)
        finally:
            client.close()
        reply = json.loads(data.decode("utf-8"))
        self.assertEqual(reply["service"], "hydra-remote")
        self.assertEqual(reply["session"]["id"], self.session.id)
        self.assertEqual(reply["port"], self.http_port)
        self.assertEqual(reply["pairing"], True)
        self.assertNotIn("pairing_code", reply)
        self.assertTrue(reply["url"].startswith("http://127.0.0.1:"))

    def test_pairing_and_auth(self):
        with self.assertRaises(urllib.error.HTTPError) as wrong:
            self.post_json("/api/pair", {"code": "000000", "device": "Test"})
        self.assertEqual(wrong.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as unauth:
            self.get_json("/api/auth?token=bad")
        self.assertEqual(unauth.exception.code, 401)
        status, paired = self.post_json(
            "/api/pair",
            {"code": format_pairing_code(self.remote["pairing_code"]), "device": "Test"},
        )
        self.assertEqual(status, 200)
        token = paired["token"]
        self.assertTrue(token)
        _, auth = self.get_json(f"/api/auth?token={token}")
        self.assertTrue(auth["ok"])
        with self.assertRaises(urllib.error.HTTPError) as bad_ws:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.http_port}/ws?token=bad", timeout=3):
                pass
        self.assertEqual(bad_ws.exception.code, 401)

    def test_websocket_terminal_snapshot_input_and_resize(self):
        _, paired = self.post_json(
            "/api/pair",
            {"code": self.remote["pairing_code"], "device": "Test"},
        )
        token = paired["token"]
        sock = socket.create_connection(("127.0.0.1", self.http_port), timeout=4)
        try:
            key = base64.b64encode(b"hydra-test-key-01").decode()
            request = (
                f"GET /ws?token={token} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.http_port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(request.encode())
            raw = b""
            while b"\r\n\r\n" not in raw:
                raw += sock.recv(1)
            self.assertIn(b"101 Switching Protocols", raw)
            reader = WebSocketReader(sock)
            opcode, payload = reader.recv_message()
            self.assertEqual(opcode, 0x1)
            hello = json.loads(payload.decode())
            self.assertEqual(hello["type"], "hello")
            self.assertEqual(hello["session"]["id"], self.session.id)

            output = bytearray()
            deadline = time.time() + 4
            while b"READY" not in output and time.time() < deadline:
                opcode, payload = reader.recv_message()
                if opcode == 0x2:
                    output.extend(payload)
            self.assertIn(b"READY", output)

            send_input = {"type": "input", "data": base64.b64encode(b"hello\n").decode()}
            sock.sendall(masked_frame(0x1, json.dumps(send_input).encode()))
            deadline = time.time() + 4
            while b"ECHO:hello" not in output and time.time() < deadline:
                opcode, payload = reader.recv_message()
                if opcode == 0x2:
                    output.extend(payload)
            self.assertIn(b"ECHO:hello", output)

            sock.sendall(masked_frame(0x1, json.dumps({"type": "resize", "cols": 101, "rows": 33}).encode()))
            deadline = time.time() + 2
            while time.time() < deadline and (self.session.cols, self.session.rows) != (101, 33):
                time.sleep(0.02)
            self.assertEqual((self.session.cols, self.session.rows), (101, 33))
            sock.sendall(masked_frame(0x8, b""))
        finally:
            sock.close()

    def test_websocket_transcript_snapshot_live_and_input(self):
        _, paired = self.post_json(
            "/api/pair",
            {"code": self.remote["pairing_code"], "device": "Test"},
        )
        token = paired["token"]
        sock = socket.create_connection(("127.0.0.1", self.http_port), timeout=4)
        try:
            key = base64.b64encode(b"hydra-test-key-02").decode()
            request = (
                f"GET /ws?token={token}&terminal=0 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.http_port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(request.encode())
            raw = b""
            while b"\r\n\r\n" not in raw:
                raw += sock.recv(1)
            self.assertIn(b"101 Switching Protocols", raw)
            reader = WebSocketReader(sock)

            opcode, payload = reader.recv_message()
            self.assertEqual(opcode, 0x1)
            hello = json.loads(payload.decode())
            self.assertEqual(hello["type"], "hello")
            self.assertIn("transcript", hello["capabilities"])
            self.assertFalse(hello["terminal"])

            opcode, payload = reader.recv_message()
            self.assertEqual(opcode, 0x1)
            snapshot = json.loads(payload.decode())
            self.assertEqual(snapshot["type"], "transcript")
            self.assertEqual(snapshot["entries"], [])
            self.assertEqual(snapshot["revision"], 0)

            # Input works on the transcript socket too, because the phone sends
            # prompts through it while the terminal view owns the display socket.
            queue, _ = self.session.subscribe()
            send_input = {"type": "input", "data": base64.b64encode(b"from transcript\n").decode()}
            sock.sendall(masked_frame(0x1, json.dumps(send_input).encode()))
            output = bytearray()
            deadline = time.time() + 4
            while b"ECHO:from transcript" not in output and time.time() < deadline:
                try:
                    output.extend(queue.get(timeout=0.2))
                except Exception:
                    pass
            self.assertIn(b"ECHO:from transcript", output)

            capture = self.session.transcript.accept_request(
                "anthropic",
                {"system": "S", "messages": [{"role": "user", "content": "hello transcript"}]},
            )
            capture.feed(b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n')
            capture.feed(b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Live reply"}}\n\n')
            capture.finish()

            seen_types = []
            final = None
            deadline = time.time() + 4
            while final is None and time.time() < deadline:
                opcode, payload = reader.recv_message()
                self.assertEqual(opcode, 0x1)
                message = json.loads(payload.decode())
                seen_types.append(message.get("type"))
                if message.get("type") == "transcript" and message.get("entries") and not message.get("working"):
                    final = message
            self.assertIsNotNone(final, "no final transcript received")
            self.assertIn("transcript", seen_types)
            self.assertEqual([e["role"] for e in final["entries"]], ["user", "assistant"])
            self.assertEqual(final["entries"][1]["blocks"][0]["text"], "Live reply")
            self.assertFalse(final["working"])
            self.assertIsNone(final["live"])
            sock.sendall(masked_frame(0x8, b""))
        finally:
            sock.close()

    def test_remote_command_lists_sessions(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from hydra_cli.cli import cmd_remote

        out = StringIO()
        with redirect_stdout(out):
            code = cmd_remote(["--list"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn(self.session.id, text)
        self.assertIn("remote :", text)
        self.assertIn("Claude Code", text)

    def test_remote_command_disable_by_id(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from hydra_cli.cli import cmd_remote

        out = StringIO()
        with redirect_stdout(out):
            code = cmd_remote(["--off", self.session.id])
        self.assertEqual(code, 0)
        self.assertIn("Remote access disabled", out.getvalue())
        self.assertIsNone(self.session.remote)

    def test_paired_device_token_persists_for_later_sessions(self):
        _, paired = self.post_json(
            "/api/pair",
            {"code": self.remote["pairing_code"], "device": "Test Pixel"},
        )
        token = paired["token"]
        disable_session_remote(self.record)
        response = enable_session_remote(
            self.record,
            port=0,
            discovery_port=free_udp_port(),
            bind="127.0.0.1",
            pairing=True,
        )
        self.remote = response["remote"]
        self.http_port = self.remote["port"]
        status, auth = self.get_json(f"/api/auth?token={token}")
        self.assertEqual(status, 200)
        self.assertTrue(auth["ok"])
        devices_file = Path(self.temp.name) / "remote-devices.json"
        self.assertTrue(devices_file.exists())
        self.assertEqual(devices_file.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(token, devices_file.read_text(encoding="utf-8"))
        # A new device still needs the new pairing code.
        with self.assertRaises(urllib.error.HTTPError) as wrong:
            self.post_json("/api/pair", {"code": "not-a-code", "device": "New Phone"})
        self.assertEqual(wrong.exception.code, 403)

    def test_disable_remote_and_stale_record_cleanup(self):
        disable_session_remote(self.record)
        live = list_live_sessions()
        self.assertEqual(len(live), 1)
        self.assertIsNone(live[0]["status"]["remote"])
        with self.assertRaises(urllib.error.URLError):
            urllib.request.urlopen(f"http://127.0.0.1:{self.http_port}/api/info", timeout=1)
        # A stale registry file with a dead PID should be cleaned up.
        stale = Path(self.temp.name) / "sessions" / "deadbeef.json"
        stale.write_text(json.dumps({"id": "deadbeef", "pid": 999999, "socket": "/nonexistent.sock"}))
        live = list_live_sessions()
        self.assertEqual([item["id"] for item in live], [self.session.id])
        self.assertFalse(stale.exists())


class WslHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"HYDRA_HOME": self.temp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_wslconfig_creates_section(self):
        text, changed = _set_wslconfig_mirrored("")
        self.assertTrue(changed)
        self.assertEqual(text, "[wsl2]\nnetworkingMode=mirrored\n")

    def test_wslconfig_inserts_in_existing_wsl2_section(self):
        original = "[wsl2]\nmemory=8GB\n\n[user]\ndefault=Ubuntu\n"
        text, changed = _set_wslconfig_mirrored(original)
        self.assertTrue(changed)
        self.assertIn("[wsl2]\nmemory=8GB\nnetworkingMode=mirrored\n", text)
        self.assertIn("[user]\ndefault=Ubuntu\n", text)

    def test_wslconfig_replaces_other_networking_mode(self):
        text, changed = _set_wslconfig_mirrored("[wsl2]\nnetworkingMode=bridged\n")
        self.assertTrue(changed)
        self.assertEqual(text, "[wsl2]\nnetworkingMode=mirrored\n")

    def test_wslconfig_already_mirrored_is_unchanged(self):
        original = "[wsl2]\nnetworkingMode=mirrored\n"
        text, changed = _set_wslconfig_mirrored(original)
        self.assertFalse(changed)
        self.assertEqual(text, original)

    def test_windows_path_to_wsl(self):
        self.assertEqual(_windows_path_to_wsl("C:\\Users\\Sean\\.wslconfig"), Path("/mnt/c/Users/Sean/.wslconfig"))
        self.assertIsNone(_windows_path_to_wsl("not-a-windows-path"))

    def test_wsl_network_status_detects_nat_and_mirrored(self):
        with mock.patch("hydra_cli.remote.is_wsl", return_value=True), mock.patch(
            "hydra_cli.remote.all_local_ips", return_value=["172.25.16.223"]
        ), mock.patch("hydra_cli.remote.windows_host_lan_ips", return_value=["192.168.68.20"]):
            status = wsl_network_status()
        self.assertTrue(status["is_nat"])
        self.assertEqual(status["shared_ips"], [])
        with mock.patch("hydra_cli.remote.is_wsl", return_value=True), mock.patch(
            "hydra_cli.remote.all_local_ips", return_value=["192.168.68.20"]
        ), mock.patch("hydra_cli.remote.windows_host_lan_ips", return_value=["192.168.68.20"]):
            status = wsl_network_status()
        self.assertFalse(status["is_nat"])
        self.assertEqual(status["shared_ips"], ["192.168.68.20"])

    def test_wsl_network_status_does_not_flag_lan_ip_when_host_lookup_fails(self):
        with mock.patch("hydra_cli.remote.is_wsl", return_value=True), mock.patch(
            "hydra_cli.remote.all_local_ips", return_value=["192.168.68.79"]
        ), mock.patch("hydra_cli.remote.windows_host_lan_ips", return_value=[]), mock.patch(
            "hydra_cli.remote.wsl_networking_mode", return_value=""
        ):
            status = wsl_network_status()
        self.assertFalse(status["is_nat"])
        with mock.patch("hydra_cli.remote.is_wsl", return_value=True), mock.patch(
            "hydra_cli.remote.all_local_ips", return_value=["192.168.68.79"]
        ), mock.patch("hydra_cli.remote.windows_host_lan_ips", return_value=[]), mock.patch(
            "hydra_cli.remote.wsl_networking_mode", return_value="mirrored"
        ):
            status = wsl_network_status()
        self.assertFalse(status["is_nat"])

    def test_wsl_network_status_nat_without_windows_lookup(self):
        with mock.patch("hydra_cli.remote.is_wsl", return_value=True), mock.patch(
            "hydra_cli.remote.all_local_ips", return_value=["172.25.16.223"]
        ), mock.patch("hydra_cli.remote.windows_host_lan_ips", return_value=[]), mock.patch(
            "hydra_cli.remote.wsl_networking_mode", return_value=""
        ):
            status = wsl_network_status()
        self.assertTrue(status["is_nat"])

    def test_wsl_firewall_setup_script_includes_hyperv_rule(self):
        from hydra_cli.remote import WSL_VMCREATOR_ID, _wsl_firewall_setup_script

        script = _wsl_firewall_setup_script(8765, 8766)
        self.assertIn("New-NetFirewallRule", script)
        self.assertIn("New-NetFirewallHyperVRule", script)
        self.assertIn(WSL_VMCREATOR_ID, script)
        self.assertIn("-LocalPorts 8765", script)
        self.assertIn("-LocalPorts 8766", script)

    def test_ensure_wsl_firewall_runs_elevated_once_and_marks(self):
        from hydra_cli.remote import ensure_wsl_firewall

        with mock.patch("hydra_cli.remote.is_wsl", return_value=True), mock.patch(
            "hydra_cli.remote.wsl_firewall_ready", return_value=False
        ), mock.patch(
            "hydra_cli.remote._run_windows_powershell_elevated", return_value={"ok": True}
        ) as elevated:
            result = ensure_wsl_firewall(8765, 8766)
        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        elevated.assert_called_once()

    def test_wsl_guidance_has_mirrored_and_portproxy_steps(self):
        lines = "\n".join(
            wsl_remote_guidance(
                port=8765,
                discovery_port=8766,
                wsl_host="172.25.16.223",
                windows_lan_ips=["192.168.68.20"],
            )
        )
        self.assertIn("networkingMode=mirrored", lines)
        self.assertIn("connectaddress=172.25.16.223 connectport=8765", lines)
        self.assertIn("192.168.68.20:8765", lines)
        self.assertIn("LocalPort 8766", lines)


if __name__ == "__main__":
    unittest.main()
