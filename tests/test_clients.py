import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hydra_cli.clients import LaunchOptions, plan_agy, plan_aider, plan_claude, plan_codex, plan_goose, plan_omp, plan_opencode, plan_pi, plan_qwen


class ClientPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.old_env = os.environ.copy()
        os.environ["HOME"] = str(self.home)
        os.environ["HYDRA_HOME"] = str(Path(self.tmp.name) / "hydra-home")
        self.project = Path(self.tmp.name) / "project"
        self.project.mkdir()
        self.provider = {
            "id": "mock",
            "label": "Mock Server",
            "url": "http://127.0.0.1:9999/v1",
            "protocol": "openai",
            "model": "mock-model",
            "small_model": "mock-small",
            "context_window": 32768,
            "max_output": 4096,
            "auth": "bearer",
            "api_key": "super-secret",
        }

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def test_claude_plan_bridge_and_isolation(self):
        src = self.home / ".claude"
        src.mkdir()
        (src / "settings.json").write_text(json.dumps({"model": "cloud-model", "theme": "dark"}))
        (src / "skills").mkdir()
        plan = plan_claude(
            self.provider,
            "mock",
            LaunchOptions(bypass=True, isolate=True, passthrough=["-p", "hi"]),
            "mock-model",
            "mock-small",
            "http://127.0.0.1:8788",
            write=True,
        )
        self.assertEqual(plan.cmd, ["claude", "--permission-mode", "bypassPermissions", "-p", "hi"])
        env = plan.env
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:8788")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "super-secret")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["ANTHROPIC_MODEL"], "mock-model")
        self.assertEqual(env["ANTHROPIC_SMALL_FAST_MODEL"], "mock-small")
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "mock-small")
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "mock-model")
        self.assertEqual(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "32768")
        self.assertEqual(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "32768")
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", env)
        self.assertEqual(env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], "4096")
        self.assertEqual(env["API_FORCE_IDLE_TIMEOUT"], "0")
        isolated = Path(env["CLAUDE_CONFIG_DIR"])
        self.assertTrue(isolated.is_dir())
        settings = json.loads((isolated / "settings.json").read_text())
        self.assertEqual(settings["theme"], "dark")
        self.assertNotIn("model", settings)
        self.assertTrue((isolated / "skills").is_symlink())
        # The user's real settings are untouched.
        self.assertEqual(json.loads((src / "settings.json").read_text())["model"], "cloud-model")

    def test_claude_x_api_key_auth(self):
        p = {**self.provider, "protocol": "anthropic", "url": "http://127.0.0.1:8888", "auth": "x-api-key", "api_key": "sk-test"}
        plan = plan_claude(p, "mock", LaunchOptions(isolate=False), "mock-model", "mock-model", "http://127.0.0.1:8888", write=False)
        self.assertEqual(plan.env["ANTHROPIC_API_KEY"], "sk-test")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", plan.env)
        self.assertNotIn("CLAUDE_CONFIG_DIR", plan.env)

    def test_pi_writes_models_and_settings(self):
        pi_dir = self.home / ".pi" / "agent"
        pi_dir.mkdir(parents=True)
        (pi_dir / "models.json").write_text(json.dumps({"providers": {"mine": {"api": "x"}}}))
        plan = plan_pi(self.provider, "mock", LaunchOptions(bypass=True, passthrough=["-p", "hi"]), "mock-model", "mock-small", write=True)
        self.assertEqual(plan.cmd, ["pi", "--provider", "hydra-mock", "--model", "mock-model", "--approve", "-p", "hi"])
        data = json.loads((pi_dir / "models.json").read_text())
        self.assertIn("mine", data["providers"])
        block = data["providers"]["hydra-mock"]
        self.assertEqual(block["api"], "openai-completions")
        self.assertEqual(block["baseUrl"], "http://127.0.0.1:9999/v1")
        self.assertEqual(block["apiKey"], "super-secret")
        entries = {m["id"]: m for m in block["models"]}
        self.assertEqual(entries["mock-model"]["contextWindow"], 32768)
        self.assertEqual(entries["mock-small"]["maxTokens"], 4096)
        settings = json.loads((pi_dir / "settings.json").read_text())
        self.assertEqual(settings["subagents"]["defaultModel"], "hydra-mock/mock-model")
        self.assertTrue((pi_dir / "models.json.hydra-bak").exists())

    def test_omp_plan(self):
        plan = plan_omp(self.provider, "mock", LaunchOptions(bypass=True), "mock-model", "mock-model", write=True)
        self.assertEqual(plan.cmd, ["omp", "--model", "hydra-mock/mock-model", "--approval-mode", "yolo"])
        self.assertEqual(plan.env["PI_SMOL_MODEL"], "hydra-mock/mock-model")
        self.assertEqual(plan.env["PI_PLAN_MODEL"], "hydra-mock/mock-model")
        data = json.loads((self.home / ".omp" / "agent" / "models.yml").read_text())
        self.assertIn("hydra-mock", data["providers"])
        self.assertEqual(data["providers"]["hydra-mock"]["api"], "openai-completions")

    def test_opencode_merges_project_config(self):
        cfg = self.project / "opencode.json"
        cfg.write_text(json.dumps({"theme": "dark", "provider": {"other": {"name": "Other"}}}))
        plan = plan_opencode(self.provider, "mock", LaunchOptions(bypass=True, project=str(self.project)), "mock-model", "mock-model", write=True)
        self.assertEqual(plan.cmd, ["opencode", "--model", "hydra-mock/mock-model"])
        data = json.loads(cfg.read_text())
        self.assertEqual(data["theme"], "dark")
        self.assertIn("other", data["provider"])
        block = data["provider"]["hydra-mock"]
        self.assertEqual(block["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(block["options"]["baseURL"], "http://127.0.0.1:9999/v1")
        self.assertEqual(data["permission"], {"edit": "allow", "bash": "allow", "webfetch": "allow"})
        self.assertTrue((self.project / "opencode.json.hydra-bak").exists())
        self.assertEqual(plan.env["PARITY_PROVIDER_ID"], "hydra-mock")

    def test_aider_and_goose(self):
        aider = plan_aider(self.provider, "mock", LaunchOptions(bypass=True), "mock-model", "mock-model", write=False)
        self.assertEqual(
            aider.cmd,
            [
                "aider",
                "--model",
                "openai/mock-model",
                "--no-gitignore",
                "--no-show-model-warnings",
                "--no-check-update",
                "--yes-always",
            ],
        )
        self.assertEqual(aider.env["OPENAI_API_BASE"], "http://127.0.0.1:9999/v1")
        goose = plan_goose(self.provider, "mock", LaunchOptions(bypass=True), "mock-model", "mock-model", write=False)
        self.assertEqual(goose.cmd, ["goose", "session"])
        self.assertEqual(goose.env["GOOSE_PROVIDER"], "openai")
        self.assertEqual(goose.env["OPENAI_HOST"], "http://127.0.0.1:9999")
        self.assertEqual(goose.env["OPENAI_BASE_PATH"], "v1/chat/completions")
        self.assertEqual(goose.env["GOOSE_MODE"], "auto")

    def test_qwen_and_codex(self):
        qwen = plan_qwen(self.provider, "mock", LaunchOptions(bypass=True), "mock-model", "mock-model", write=False)
        self.assertEqual(qwen.cmd, ["qwen", "--yolo"])
        self.assertEqual(qwen.env["OPENAI_MODEL"], "mock-model")
        self.assertEqual(qwen.env["QWEN_CODE_SUPPRESS_YOLO_WARNING"], "1")
        codex = plan_codex(self.provider, "mock", LaunchOptions(bypass=True), "mock-model", "mock-model", write=False)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", codex.cmd)
        self.assertEqual(codex.env["HYDRA_PROVIDER_KEY"], "super-secret")

    def test_anthropic_only_provider_routes(self):
        p = {**self.provider, "protocol": "anthropic", "url": "http://127.0.0.1:8888", "auth": "none", "api_key": ""}
        aider = plan_aider(p, "mock", LaunchOptions(), "m", "m", write=False)
        self.assertEqual(aider.cmd[2], "anthropic/m")
        goose = plan_goose(p, "mock", LaunchOptions(), "m", "m", write=False)
        self.assertEqual(goose.env["GOOSE_PROVIDER"], "anthropic")
        plan = plan_pi(p, "mock", LaunchOptions(), "m", "m", write=False)
        self.assertIn("--provider", plan.cmd)

    def test_all_models_registered_for_slash_model_switching(self):
        gateway = {
            **self.provider,
            "protocol": "both",
            "openai_url": "http://127.0.0.1:8787/v1",
            "anthropic_url": "http://127.0.0.1:8787",
            "_upstream_protocol": "openai",
            "_catalog": [
                {"id": "mock-model", "context": 32768, "max_output": 4096},
                {"id": "mock-small-ctx", "context": 1200, "max_output": 128},
                {"id": "other-model", "context": 131072, "max_output": 8192},
            ],
        }
        pi_plan = plan_pi(gateway, "mock", LaunchOptions(), "mock-model", "mock-model", write=True)
        self.assertEqual(pi_plan.cmd[:4], ["pi", "--provider", "hydra-mock", "--model"])
        data = json.loads((self.home / ".pi" / "agent" / "models.json").read_text())
        block = data["providers"]["hydra-mock"]
        self.assertEqual(block["api"], "openai-completions")
        self.assertEqual(block["baseUrl"], "http://127.0.0.1:8787/v1")
        entries = {m["id"]: m for m in block["models"]}
        self.assertEqual(entries["mock-small-ctx"]["contextWindow"], 1200)
        self.assertEqual(entries["mock-small-ctx"]["maxTokens"], 128)
        self.assertEqual(entries["other-model"]["contextWindow"], 131072)

        project = Path(self.tmp.name) / "project2"
        project.mkdir()
        opencode_plan = plan_opencode(gateway, "mock", LaunchOptions(project=str(project)), "mock-model", "mock-model", write=True)
        self.assertEqual(opencode_plan.cmd[:3], ["opencode", "--model", "hydra-mock/mock-model"])
        self.assertEqual(opencode_plan.cwd, str(project.resolve()))
        oc = json.loads((project / "opencode.json").read_text())
        oc_block = oc["provider"]["hydra-mock"]
        self.assertEqual(oc_block["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(oc_block["options"]["baseURL"], "http://127.0.0.1:8787/v1")
        self.assertEqual(oc_block["models"]["mock-small-ctx"]["limit"], {"context": 1200, "output": 128})
        self.assertEqual(oc_block["models"]["other-model"]["limit"]["output"], 8192)

        omp_plan = plan_omp(gateway, "mock", LaunchOptions(), "mock-model", "mock-model", write=True)
        self.assertIn("hydra-mock/mock-model", omp_plan.cmd)
        omp = json.loads((self.home / ".omp" / "agent" / "models.yml").read_text())
        omp_entries = {m["id"]: m for m in omp["providers"]["hydra-mock"]["models"]}
        self.assertEqual(omp_entries["mock-small-ctx"]["maxTokens"], 128)

    def test_agy_plan_writes_settings_and_preserves_user_entries(self):
        cfg = self.home / ".gemini" / "antigravity-cli" / "settings.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(
            json.dumps(
                {
                    "theme": "dark",
                    "customModelsConfig": {
                        "customModels": {
                            "mine": {"modelName": "x"},
                            "hydra:old-model": {"modelName": "old"},
                        }
                    },
                }
            )
        )
        gateway = {
            **self.provider,
            "protocol": "both",
            "_gateway_url": "http://127.0.0.1:8787",
            "_catalog": [
                {"id": "mock-model", "context": 32768, "max_output": 4096},
                {"id": "mock-small-ctx", "context": 1200, "max_output": 128},
            ],
        }
        plan = plan_agy(gateway, "mock", LaunchOptions(bypass=True, project=str(self.project)), "mock-model", "mock-small-ctx", write=True)
        self.assertEqual(plan.cmd[:3], ["agy", "--model", "mock-model"])
        self.assertIn("--dangerously-skip-permissions", plan.cmd)
        self.assertEqual(plan.cwd, str(self.project.resolve()))
        self.assertEqual(plan.env["GEMINI_API_KEY"], "super-secret")
        self.assertEqual(plan.env["GOOGLE_GEMINI_BASE_URL"], "http://127.0.0.1:8787")
        self.assertEqual(plan.env["GEMINI_MODEL"], "mock-model")
        self.assertTrue(plan.writes_config)
        data = json.loads(cfg.read_text())
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["modelProvider"], "gemini")
        self.assertEqual(data["model"], "mock-model")
        custom = data["customModelsConfig"]["customModels"]
        self.assertIn("mine", custom)
        self.assertNotIn("hydra:old-model", custom)
        self.assertEqual(custom["hydra:mock-model"]["modelName"], "gemini-api://mock-model")
        self.assertEqual(custom["hydra:mock-model"]["maxTokens"], 32768)
        self.assertEqual(custom["hydra:mock-small-ctx"]["maxOutputTokens"], 128)
        self.assertEqual(custom["hydra:mock-small-ctx"]["label"], "mock-small-ctx")

    def test_codex_catalog_uses_live_models_and_limits(self):
        gateway = {
            **self.provider,
            "protocol": "both",
            "_gateway_url": "http://127.0.0.1:8787",
            "_catalog": [
                {"id": "mock-model", "context": 32768, "max_output": 4096},
                {"id": "mock-small-ctx", "context": 1200, "max_output": 128},
            ],
        }
        bundled = {
            "models": [
                {
                    "slug": "template-official",
                    "display_name": "Template",
                    "description": "template",
                    "apply_patch_tool_type": "freeform",
                    "use_responses_lite": False,
                    "tool_mode": None,
                    "context_window": 999999,
                    "max_context_window": 999999,
                    "model_messages": {},
                    "base_instructions": "helper",
                }
            ]
        }
        completed = mock.Mock(returncode=0, stdout=json.dumps(bundled), stderr="")
        with mock.patch("hydra_cli.clients.shutil.which", return_value="/usr/bin/codex"), mock.patch(
            "hydra_cli.clients.subprocess.run", return_value=completed
        ) as run:
            plan = plan_codex(gateway, "mock", LaunchOptions(passthrough=["exec", "hi"]), "mock-model", "mock-small-ctx", write=True)
        run.assert_called_once()
        self.assertIn("--search", plan.cmd)
        self.assertTrue(any(str(arg).startswith("model_catalog_json=") for arg in plan.cmd))
        self.assertFalse(any(str(arg).startswith("model_context_window=") for arg in plan.cmd))
        catalog_arg = next(arg for arg in plan.cmd if str(arg).startswith("model_catalog_json="))
        catalog_path = Path(json.loads(catalog_arg.split("=", 1)[1]))
        self.assertTrue(catalog_path.exists())
        models = json.loads(catalog_path.read_text())["models"]
        by_slug = {m["slug"]: m for m in models}
        self.assertTrue({"mock-model", "mock-small-ctx"}.issubset(set(by_slug)))
        self.assertEqual(by_slug["mock-model"]["slug"], "mock-model")
        self.assertEqual(by_slug["mock-model"]["context_window"], 32768)
        self.assertEqual(by_slug["mock-small-ctx"]["max_context_window"], 1200)
        self.assertEqual(by_slug["mock-model"]["apply_patch_tool_type"], "freeform")
        self.assertFalse(by_slug["mock-model"]["use_responses_lite"])


if __name__ == "__main__":
    unittest.main()
