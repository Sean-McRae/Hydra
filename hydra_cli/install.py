"""Per-user installation of coding-agent CLIs.

Hydra installs missing CLIs into the user's home directory. It never uses sudo
and never asks for a global npm prefix.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import HydraError

DEFAULT_TIMEOUT_S = 300
CURL_FLAGS = "--connect-timeout 15 --max-time 120"


def data_dir() -> Path:
    override = os.environ.get("HYDRA_DATA_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "hydra"


def npm_prefix() -> Path:
    return data_dir() / "npm"


def managed_bin_dirs() -> List[Path]:
    home = Path.home()
    dirs = [
        home / ".local" / "bin",
        data_dir() / "bin",
        npm_prefix() / "bin",
        home / ".opencode" / "bin",
        home / ".codex" / "packages" / "standalone" / "current" / "bin",
        home / "bin",
    ]
    try:
        dirs.extend(sorted((home / ".local" / "share" / "pi-node").glob("*/bin")))
    except OSError:
        pass
    return dirs


def find_binary(name: str) -> Optional[Path]:
    """Find a binary on PATH or in Hydra's known user-local install folders."""
    if not name:
        return None
    if os.sep in name:
        path = Path(name).expanduser()
        return path if path.is_file() and os.access(path, os.X_OK) else None
    parts = [str(d) for d in managed_bin_dirs() if d.is_dir()]
    current = os.environ.get("PATH", "")
    if current:
        parts.append(current)
    search_path = os.pathsep.join(parts)
    found = shutil.which(name, path=search_path)
    return Path(found) if found else None


def augment_path(env: Dict[str, str], extra: Optional[str] = None) -> Dict[str, str]:
    """Put user-local install folders first on a child process's PATH."""
    current = env.get("PATH", os.environ.get("PATH", ""))
    existing = [p for p in current.split(os.pathsep) if p] if current else []
    prefix: List[str] = []
    if extra:
        prefix.append(extra)
    for directory in managed_bin_dirs():
        if directory.is_dir():
            prefix.append(str(directory))
    ordered: List[str] = []
    seen = set()
    for entry in prefix + existing:
        if entry and entry not in seen:
            seen.add(entry)
            ordered.append(entry)
    env["PATH"] = os.pathsep.join(ordered)
    return env


# Official per-user install commands. Each command installs without sudo.
INSTALLERS: Dict[str, Dict[str, Any]] = {
    "claude": {
        "label": "Claude Code",
        "command": f"curl -fsSL {CURL_FLAGS} https://claude.ai/install.sh | bash",
        "npm_package": "@anthropic-ai/claude-code",
        "manual": "curl -fsSL https://claude.ai/install.sh | bash",
    },
    "codex": {
        "label": "Codex CLI",
        "command": f"curl -fsSL {CURL_FLAGS} https://chatgpt.com/codex/install.sh | sh",
        "env": {"CODEX_NON_INTERACTIVE": "1"},
        "npm_package": "@openai/codex",
        "manual": "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
    },
    "agy": {
        "label": "Agy CLI",
        "command": f"curl -fsSL {CURL_FLAGS} https://antigravity.google/cli/install.sh | bash",
        "manual": "curl -fsSL https://antigravity.google/cli/install.sh | bash",
    },
    "pi": {
        "label": "Pi",
        "command": f"curl -fsSL {CURL_FLAGS} https://pi.dev/install.sh | sh",
        "manual": "curl -fsSL https://pi.dev/install.sh | sh",
    },
    "omp": {
        "label": "Oh My Pi",
        "command": f"curl -fsSL {CURL_FLAGS} https://omp.sh/install | sh",
        "manual": "curl -fsSL https://omp.sh/install | sh",
    },
    "opencode": {
        "label": "OpenCode",
        "command": f"curl -fsSL {CURL_FLAGS} https://opencode.ai/install | bash",
        "npm_package": "opencode-ai",
        "manual": "curl -fsSL https://opencode.ai/install | bash",
    },
    "aider": {
        "label": "Aider",
        "command": f"curl -LsSf {CURL_FLAGS} https://aider.chat/install.sh | sh",
        "manual": "curl -LsSf https://aider.chat/install.sh | sh",
    },
    "goose": {
        "label": "Goose",
        "command": f"curl -fsSL {CURL_FLAGS} https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | bash",
        "env": {"CONFIGURE": "false"},
        "manual": "curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | bash",
    },
    "qwen": {
        "label": "Qwen Code",
        "command": f"curl -fsSL {CURL_FLAGS} https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/installation/install-qwen-standalone.sh | bash",
        "npm_package": "@qwen-code/qwen-code",
        "manual": "curl -fsSL https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/installation/install-qwen-standalone.sh | bash",
    },
}


def manual_install_command(client: str) -> str:
    spec = INSTALLERS.get(client)
    if not spec:
        return ""
    return str(spec.get("manual") or spec.get("command") or "")


def _shell_command(command: str) -> List[str]:
    bash = shutil.which("bash")
    if bash:
        return [bash, "-c", "set -o pipefail; " + command]
    sh = shutil.which("sh")
    if sh:
        return [sh, "-c", command]
    raise HydraError("No shell found to run the installer.")


def _tail(output: str, limit: int = 3) -> str:
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return " | ".join(line[:240] for line in lines[-limit:])


def _run_command(command: str, env_extra: Optional[Dict[str, str]], timeout: float, label: str) -> None:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.run(
            _shell_command(command),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise HydraError(f"{label} installer timed out after {int(timeout)}s") from exc
    except OSError as exc:
        raise HydraError(f"could not start the {label} installer: {exc}") from exc
    if proc.returncode != 0:
        detail = _tail(proc.stdout or "")
        message = f"{label} installer failed (exit {proc.returncode})"
        if detail:
            message += f": {detail}"
        raise HydraError(message)


def install_cli(client: str, binary: Optional[str] = None, timeout: Optional[float] = None) -> Path:
    """Install a missing agent CLI per-user. Returns the resolved binary path."""
    spec = INSTALLERS.get(client)
    if not spec:
        raise HydraError(f"Automatic install is not supported for '{client}'. Install it manually and try again.")
    label = str(spec.get("label") or client)
    name = binary or client
    try:
        timeout_s = float(os.environ.get("HYDRA_INSTALL_TIMEOUT") or timeout or DEFAULT_TIMEOUT_S)
    except ValueError:
        timeout_s = float(DEFAULT_TIMEOUT_S)

    errors: List[str] = []
    command = str(spec.get("command") or "")
    if command:
        if "curl " in command and not shutil.which("curl"):
            errors.append("curl is not available")
        else:
            try:
                _run_command(command, spec.get("env"), timeout_s, label)
                found = find_binary(name)
                if found:
                    return found
                errors.append(f"installer finished but `{name}` was not found in PATH or ~/.local/bin")
            except HydraError as exc:
                errors.append(str(exc))

    package = spec.get("npm_package")
    npm = shutil.which("npm")
    if package and npm:
        prefix = npm_prefix()
        try:
            prefix.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            errors.append(f"could not create {prefix}: {exc}")
        else:
            fallback = f"npm install -g --prefix {shlex.quote(str(prefix))} {shlex.quote(str(package))}"
            try:
                _run_command(fallback, {"npm_config_fund": "false", "npm_config_audit": "false"}, timeout_s, label)
                found = find_binary(name)
                if found:
                    return found
                errors.append(f"npm fallback finished but `{name}` was not found in {prefix / 'bin'}")
            except HydraError as exc:
                errors.append(str(exc))
    elif package:
        errors.append("npm is not available for the fallback install")

    manual = manual_install_command(client)
    detail = "; ".join(errors[-2:]) if errors else "no installer succeeded"
    message = f"Could not install {label} automatically: {detail}"
    if manual:
        message += f"\nInstall it manually with: {manual}"
    raise HydraError(message)
