import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hydra_cli.config import (
    anthropic_base,
    auth_headers,
    load_config,
    openai_base,
    parse_models,
    resolve_key,
    save_config,
)
from hydra_cli.discovery import add_discovered, detected_to_provider


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_home = os.environ.get("HYDRA_HOME")
        os.environ["HYDRA_HOME"] = self.tmp.name

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("HYDRA_HOME", None)
        else:
            os.environ["HYDRA_HOME"] = self.old_home
        self.tmp.cleanup()

    def test_roundtrip_and_permissions(self):
        cfg = load_config()
        self.assertEqual(cfg["active"], None)
        cfg["providers"]["demo"] = {"url": "http://127.0.0.1:1234", "protocol": "openai", "model": "m"}
        cfg["active"] = "demo"
        save_config(cfg)
        loaded = load_config()
        self.assertEqual(loaded["active"], "demo")
        mode = stat_mode(Path(self.tmp.name) / "config.json")
        self.assertEqual(mode & 0o077, 0)

    def test_url_normalization(self):
        p = {"url": "http://127.0.0.1:8080"}
        self.assertEqual(openai_base(p), "http://127.0.0.1:8080/v1")
        self.assertEqual(anthropic_base(p), "http://127.0.0.1:8080")
        p2 = {"url": "http://127.0.0.1:9000/v1/"}
        self.assertEqual(openai_base(p2), "http://127.0.0.1:9000/v1")
        self.assertEqual(anthropic_base(p2), "http://127.0.0.1:9000")
        p3 = {"url": "https://api.example.com", "openai_url": "https://api.example.com/v1", "anthropic_url": "https://api.example.com"}
        self.assertEqual(openai_base(p3), "https://api.example.com/v1")
        self.assertEqual(anthropic_base(p3), "https://api.example.com")

    def test_parse_models_variants(self):
        openai = {"data": [{"id": "qwen", "context_length": 32768, "max_output_tokens": 4096}]}
        rows = parse_models(openai)
        self.assertEqual(rows[0], {"id": "qwen", "context": 32768, "max_output": 4096})
        ollama = {"models": [{"name": "llama3:8b", "details": {"parameter_size": "8B"}}]}
        self.assertEqual(parse_models(ollama)[0]["id"], "llama3:8b")
        mapping = {"models": {"a": {"context": "8192"}, "b": {"max_tokens": 512}}}
        rows = parse_models(mapping)
        self.assertEqual({r["id"] for r in rows}, {"a", "b"})

    def test_key_resolution_and_headers(self):
        p = {"protocol": "openai", "url": "http://x", "api_key": "${MY_TEST_KEY}"}
        os.environ["MY_TEST_KEY"] = "secret-value"
        try:
            self.assertEqual(resolve_key(p), "secret-value")
            headers = auth_headers(p, "openai")
            self.assertEqual(headers["authorization"], "Bearer secret-value")
        finally:
            os.environ.pop("MY_TEST_KEY", None)
        local = {"protocol": "anthropic", "url": "http://x", "auth": "none"}
        headers = auth_headers(local, "anthropic")
        self.assertNotIn("x-api-key", headers)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")

    def test_add_discovered_prefers_highest_priority(self):
        cfg = load_config()
        results = [
            {"id": "crucible", "label": "Crucible", "url": "http://127.0.0.1:8731", "protocol": "both", "status": "ok", "models": [{"id": "crucible", "context": 524288, "max_output": 32000}], "priority": 0},
            {"id": "ollama", "label": "Ollama", "url": "http://127.0.0.1:11434", "protocol": "openai", "status": "ok", "models": [{"id": "qwen3:8b"}], "priority": 1},
        ]
        added = add_discovered(cfg, results)
        self.assertEqual(added, ["crucible", "ollama"])
        self.assertEqual(cfg["active"], "crucible")
        self.assertEqual(cfg["providers"]["crucible"]["model"], "crucible")
        self.assertEqual(cfg["providers"]["ollama"]["protocol"], "openai")
        # Adding again does not duplicate or overwrite.
        self.assertEqual(add_discovered(cfg, results), [])

    def test_detected_auth_required(self):
        result = {"id": "engine", "label": "Engine", "url": "http://127.0.0.1:8745", "protocol": "openai", "status": "ok", "models": [{"id": "m"}], "auth_required": True}
        p = detected_to_provider(result)
        self.assertEqual(p["api_key_env"], "HYDRA_API_KEY")
        self.assertEqual(p["auth"], "bearer")


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


if __name__ == "__main__":
    unittest.main()
