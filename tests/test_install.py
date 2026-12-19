"""Focused tests for per-user CLI auto-install."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hydra_cli import install
from hydra_cli.cli import parse_launch
from hydra_cli.clients import LaunchOptions, launch_client
from hydra_cli.config import HydraError


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "PATH": "",
                "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            },
            clear=False,
        )
        self.env.start()
        os.environ.pop("HYDRA_DATA_DIR", None)
        os.environ.pop("HYDRA_INSTALL_TIMEOUT", None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_find_binary_finds_managed_local_bin(self):
        binary = self.home / ".local" / "bin" / "claude"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        self.assertEqual(install.find_binary("claude"), binary)

    def test_install_runs_official_script_and_resolves_binary(self):
        binary = self.home / ".local" / "bin" / "claude"

        def fake_run(args, **kwargs):
            self.assertEqual(args[0], "/bin/bash")
            self.assertIn("https://claude.ai/install.sh", args[2])
            self.assertNotIn("sudo", args[2])
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
            return SimpleNamespace(returncode=0, stdout="")

        real_which = shutil.which

        def fake_which(name, *args, **kwargs):
            if name == "bash":
                return "/bin/bash"
            if name == "curl":
                return "/usr/bin/curl"
            return real_which(name, *args, **kwargs)

        with mock.patch.object(install.subprocess, "run", side_effect=fake_run), mock.patch.object(
            install.shutil, "which", side_effect=fake_which
        ):
            found = install.install_cli("claude", "claude")
        self.assertEqual(found, binary)

    def test_install_falls_back_to_user_npm_prefix(self):
        binary = self.home / ".local" / "share" / "hydra" / "npm" / "bin" / "claude"
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args[2])
            if len(calls) == 1:
                return SimpleNamespace(returncode=1, stdout="network failed")
            self.assertIn("--prefix", args[2])
            self.assertIn("@anthropic-ai/claude-code", args[2])
            self.assertNotIn("sudo", args[2])
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
            return SimpleNamespace(returncode=0, stdout="")

        real_which = shutil.which

        def fake_which(name, *args, **kwargs):
            if name == "bash":
                return "/bin/bash"
            if name == "npm":
                return "/usr/bin/npm"
            if name == "curl":
                return "/usr/bin/curl"
            return real_which(name, *args, **kwargs)

        with mock.patch.object(install.subprocess, "run", side_effect=fake_run), mock.patch.object(
            install.shutil, "which", side_effect=fake_which
        ):
            found = install.install_cli("claude", "claude")
        self.assertEqual(found, binary)
        self.assertEqual(len(calls), 2)

    def test_install_failure_reports_manual_command(self):
        with mock.patch.object(
            install.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stdout="curl: (6) could not resolve host"),
        ), mock.patch.object(
            install.shutil,
            "which",
            side_effect=lambda name: "/bin/bash" if name == "bash" else ("/usr/bin/curl" if name == "curl" else None),
        ):
            with self.assertRaises(HydraError) as ctx:
                install.install_cli("claude", "claude")
        message = str(ctx.exception)
        self.assertIn("Could not install Claude Code automatically", message)
        self.assertIn("curl -fsSL https://claude.ai/install.sh | bash", message)

    def test_launch_install_flag_parses(self):
        opts = parse_launch(["--no-install", "--model", "x"])
        self.assertTrue(opts.no_install)
        self.assertEqual(opts.model, "x")

    def test_launch_unreachable_provider_without_model_errors(self):
        cfg = {
            "active": "dead",
            "providers": {
                "dead": {
                    "label": "Dead",
                    "url": "http://127.0.0.1:9",
                    "protocol": "openai",
                    "auth": "none",
                }
            },
        }
        with mock.patch("hydra_cli.clients.get_catalog", return_value=[]):
            with self.assertRaises(HydraError) as ctx:
                launch_client("claude", cfg, LaunchOptions(no_install=True))
        message = str(ctx.exception)
        self.assertIn("unreachable", message)
        self.assertIn("hydra use dead", message)


if __name__ == "__main__":
    unittest.main()
