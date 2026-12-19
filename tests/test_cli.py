import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for path in (ROOT, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from mock_openai import MockOpenAIServer


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = MockOpenAIServer().start()

    @classmethod
    def tearDownClass(cls):
        cls.mock.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = os.environ.copy()
        self.env.update(
            {
                "HYDRA_HOME": self.tmp.name,
                "NO_COLOR": "1",
                "HOME": self.tmp.name,
                "XDG_CONFIG_HOME": str(Path(self.tmp.name) / ".config"),
            }
        )
        # Add the mock provider to every test's fresh config.
        result = self.cli(["add", "mock", "--url", self.mock.v1_url, "--model", "mock-model", "--no-probe"])
        self.assertEqual(result.returncode, 0, result.stderr)

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, args, extra_env=None, input_text=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(ROOT / "hydra"), *args],
            env=env,
            cwd=self.tmp.name,
            input=input_text,
            text=True,
            capture_output=True,
            timeout=40,
        )

    def test_version_and_help(self):
        self.assertIn("hydra 0.1.0", self.cli(["version"]).stdout)
        help_text = self.cli(["--help"]).stdout
        self.assertIn("H Y D R A", help_text)
        self.assertIn("hydra discover", help_text)
        self.assertIn("hydra claude", help_text)

    def test_add_models_and_providers(self):
        # The setUp add used --no-probe and an explicit model. A fresh add probes live.
        result = self.cli(["add", "live", "--url", self.mock.base_url, "--no-activate"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("endpoint reachable", result.stdout)
        self.assertIn("selected model: mock-model", result.stdout)
        self.assertIn("context", result.stdout.lower() + result.stderr.lower())

        listing = self.cli(["providers"]).stdout
        self.assertIn("mock", listing)
        self.assertIn("live", listing)

        models = self.cli(["models", "live", "--json"])
        self.assertEqual(models.returncode, 0, models.stderr)
        payload = json.loads(models.stdout)
        self.assertEqual(payload["model"], "mock-model")
        self.assertEqual(payload["models"][0]["context"], 32768)

    def test_test_command_tools(self):
        result = self.cli(["test", "mock", "--tools"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("chat completion", result.stdout)
        self.assertIn("tool call emitted", result.stdout)
        self.assertIn("provider is ready", result.stdout)

    def test_use_and_remove(self):
        add = self.cli(["add", "second", "--url", self.mock.base_url, "--model", "mock-model", "--no-probe", "--no-activate"])
        self.assertEqual(add.returncode, 0, add.stderr)
        use = self.cli(["use", "second"])
        self.assertEqual(use.returncode, 0, use.stderr)
        cfg = json.loads((Path(self.tmp.name) / "config.json").read_text())
        self.assertEqual(cfg["active"], "second")
        remove = self.cli(["remove", "second"])
        self.assertEqual(remove.returncode, 0, remove.stderr)
        cfg = json.loads((Path(self.tmp.name) / "config.json").read_text())
        self.assertNotIn("second", cfg["providers"])
        self.assertEqual(cfg["active"], "mock")

    def test_use_detects_missing_model(self):
        add = self.cli(
            ["add", "detect", "--url", self.mock.base_url, "--no-probe", "--no-activate"]
        )
        self.assertEqual(add.returncode, 0, add.stderr)
        use = self.cli(["use", "detect"])
        self.assertEqual(use.returncode, 0, use.stderr)
        self.assertIn("detected model: mock-model", use.stdout)
        self.assertIn("model: mock-model", use.stdout)
        cfg = json.loads((Path(self.tmp.name) / "config.json").read_text())
        self.assertEqual(cfg["providers"]["detect"]["model"], "mock-model")

    def test_launch_refuses_unreachable_provider_without_model(self):
        add = self.cli(
            ["add", "dead", "--url", "http://127.0.0.1:9", "--no-probe", "--no-activate"]
        )
        self.assertEqual(add.returncode, 0, add.stderr)
        result = self.cli(["claude", "--provider", "dead", "--dry-run"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("unreachable", result.stderr)
        self.assertIn("hydra use dead", result.stderr)

    def test_dry_run_claude_uses_bridge(self):
        result = self.cli(["claude", "--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Hydra gateway", result.stdout)
        self.assertIn("Anthropic translated", result.stdout)
        self.assertIn('ANTHROPIC_BASE_URL="http://127.0.0.1:8787"', result.stdout)
        self.assertIn('ANTHROPIC_MODEL="mock-model"', result.stdout)
        self.assertIn('ANTHROPIC_AUTH_TOKEN="***"', result.stdout)
        self.assertNotIn("test-key", result.stdout)
        self.assertIn("+ claude", result.stdout)

    def test_dry_run_codex(self):
        result = self.cli(["codex", "--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('model_providers.hydra.base_url="http://127.0.0.1:8787/v1"', result.stdout)
        self.assertIn('model_providers.hydra.wire_api="responses"', result.stdout)
        self.assertIn("model_context_window=32768", result.stdout)
        self.assertIn("+ codex", result.stdout)

    def test_dry_run_pi(self):
        result = self.cli(["pi", "--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+ pi --provider hydra-mock --model mock-model", result.stdout)
        self.assertIn("would register provider hydra-mock", result.stdout)

    def test_dry_run_opencode(self):
        result = self.cli(["opencode", "--dry-run", "--bypass"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+ opencode --model hydra-mock/mock-model", result.stdout)
        self.assertIn("would write provider hydra-mock", result.stdout)
        self.assertFalse((Path(self.tmp.name) / "opencode.json").exists())

    def test_run_gets_env_and_working_bridge(self):
        script = (
            "import json,os,urllib.request\n"
            "assert os.environ['HYDRA_PROVIDER']=='mock'\n"
            "assert os.environ['OPENAI_BASE_URL'].endswith('/v1')\n"
            "assert os.environ['OPENAI_BASE_URL'] != '" + self.mock.v1_url + "'\n"
            "url=os.environ['ANTHROPIC_BASE_URL']+'/v1/messages'\n"
            "body=json.dumps({'model':'mock-model','max_tokens':16,'messages':[{'role':'user','content':'hi'}]}).encode()\n"
            "req=urllib.request.Request(url,data=body,headers={'Content-Type':'application/json'},method='POST')\n"
            "d=json.loads(urllib.request.urlopen(req,timeout=10).read())\n"
            "print(d['content'][0]['text'])\n"
        )
        result = self.cli(["run", "--", sys.executable, "-c", script])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Hydra · mock / mock-model", result.stderr)
        self.assertIn("32,768 context", result.stderr)
        self.assertIn("Hello from mock", result.stdout)

    def test_env_exports(self):
        result = self.cli(["env", "--redact"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('export HYDRA_PROVIDER="mock"', result.stdout)
        self.assertIn('export OPENAI_BASE_URL="' + self.mock.v1_url + '"', result.stdout)
        self.assertIn('export OPENAI_API_KEY="***"', result.stdout)
        self.assertIn("OpenAI-only", result.stdout)

    def test_doctor(self):
        result = self.cli(["doctor"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Hydra doctor", result.stdout)
        self.assertIn("endpoint reachable", result.stdout)

    def test_unknown_command(self):
        result = self.cli(["definitely-not-a-command"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("Unknown command", result.stderr)

    def test_add_missing_url_errors(self):
        result = self.cli(["add", "bad"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("URL is required", result.stderr)

    def test_completion(self):
        result = self.cli(["completion", "bash"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("complete -F _hydra_complete hydra", result.stdout)

    def test_install_symlink(self):
        bin_dir = Path(self.tmp.name) / "bin"
        result = self.cli(["install", "--bin-dir", str(bin_dir)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        target = bin_dir / "hydra"
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.resolve(), (ROOT / "hydra").resolve())


if __name__ == "__main__":
    unittest.main()
