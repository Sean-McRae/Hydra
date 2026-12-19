"""Focused tests for hydra update."""
import io
import os
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hydra_cli.config import HydraError
from hydra_cli.update import update_hydra


def make_archive(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"Hydra-main/{name}")
            info.size = len(data)
            info.mode = 0o644 if not name == "hydra" else 0o755
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def make_install(root: Path, cli_text="OLD = True\n"):
    (root / "hydra_cli").mkdir(parents=True)
    (root / "hydra_cli" / "cli.py").write_text(cli_text)
    hydra = root / "hydra"
    hydra.write_text("#!/usr/bin/env python3\n")
    hydra.chmod(0o755)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "hydra"
        make_install(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def run_update(self, archive, check_only=False):
        out = io.StringIO()
        with redirect_stdout(out):
            update_hydra(
                check_only=check_only,
                fetch=lambda url, timeout: archive,
                root=self.root,
            )
        return out.getvalue()

    def test_update_replaces_installed_files(self):
        archive = make_archive(
            {
                "hydra_cli/cli.py": "NEW = True\n",
                "hydra": "#!/usr/bin/env python3\n# new\n",
                "README.md": "new readme\n",
            }
        )
        output = self.run_update(archive)
        self.assertIn("Updated Hydra", output)
        self.assertEqual((self.root / "hydra_cli" / "cli.py").read_text(), "NEW = True\n")
        self.assertIn("# new", (self.root / "hydra").read_text())
        self.assertTrue(os.access(self.root / "hydra", os.X_OK))
        self.assertFalse(any(p.name.startswith(".hydra-update-") for p in self.root.parent.iterdir()))
        self.assertFalse((self.root.parent / "hydra.previous").exists())

    def test_check_only_reports_update_without_writing(self):
        archive = make_archive({"hydra_cli/cli.py": "NEW = True\n", "hydra": "#!/usr/bin/env python3\n"})
        output = self.run_update(archive, check_only=True)
        self.assertIn("Update available", output)
        self.assertEqual((self.root / "hydra_cli" / "cli.py").read_text(), "OLD = True\n")

    def test_up_to_date_message(self):
        archive = make_archive({"hydra_cli/cli.py": "OLD = True\n", "hydra": "#!/usr/bin/env python3\n"})
        output = self.run_update(archive)
        self.assertIn("already up to date", output)
        self.assertEqual((self.root / "hydra_cli" / "cli.py").read_text(), "OLD = True\n")

    def test_invalid_archive_errors(self):
        with self.assertRaises(HydraError):
            self.run_update(b"not a tar archive")

    def test_help_and_command_are_registered(self):
        from hydra_cli.cli import cmd_update

        out = io.StringIO()
        with redirect_stdout(out):
            code = cmd_update(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("Usage: hydra update [--check]", out.getvalue())


if __name__ == "__main__":
    unittest.main()
