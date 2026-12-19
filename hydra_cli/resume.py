"""Resume hints printed when an interactive agent session ends."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

UUID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")


def _home(env: Dict[str, str]) -> Path:
    return Path(env.get("HOME") or str(Path.home()))


def _latest_session_file(root: Path, started_at: float) -> Optional[Path]:
    if not root.is_dir():
        return None
    cutoff = started_at - 2.0
    newest: Optional[Path] = None
    newest_mtime = -1.0
    for base, dirs, files in os.walk(root, followlinks=False):
        for filename in files:
            if not filename.endswith(".jsonl"):
                continue
            path = Path(base) / filename
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                continue
            if mtime > newest_mtime:
                newest = path
                newest_mtime = mtime
    return newest


def _session_id_from_file(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    match = UUID_RE.search(path.name)
    if match:
        return match.group(1)
    return None


def _claude_session_id(env: Dict[str, str], started_at: float) -> Optional[str]:
    root = Path(env.get("CLAUDE_CONFIG_DIR") or (_home(env) / ".claude"))
    return _session_id_from_file(_latest_session_file(root / "projects", started_at))


def _codex_session_id(env: Dict[str, str], started_at: float) -> Optional[str]:
    root = Path(env.get("CODEX_HOME") or (_home(env) / ".codex"))
    return _session_id_from_file(_latest_session_file(root / "sessions", started_at))


def _qwen_session_id(env: Dict[str, str], started_at: float) -> Optional[str]:
    return _session_id_from_file(_latest_session_file(_home(env) / ".qwen" / "projects", started_at))


def _agy_session_id(env: Dict[str, str], cwd: str) -> Optional[str]:
    path = _home(env) / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception:
        return None
    if not isinstance(data, dict) or not data:
        return None
    candidates: List[str] = []
    if cwd in data and isinstance(data[cwd], str):
        candidates.append(data[cwd])
    for value in data.values():
        if isinstance(value, str):
            candidates.append(value)
    for value in candidates:
        match = UUID_RE.search(value)
        if match:
            return match.group(1)
    return None


def _command_prefix(
    client: str,
    opts: Any,
    provider_id: str,
    active_provider: Optional[str],
) -> List[str]:
    parts = ["hydra", client]
    if provider_id and provider_id != active_provider:
        parts.extend(["--provider", provider_id])
    if opts.model:
        parts.extend(["--model", str(opts.model)])
    if opts.bypass:
        parts.append("--bypass")
    if client == "opencode" and opts.project:
        parts.extend(["--project", str(opts.project)])
    return parts


def build_resume_hint(
    client: str,
    env: Dict[str, str],
    cwd: str,
    opts: Any,
    provider_id: str,
    active_provider: Optional[str],
    started_at: float,
) -> Optional[str]:
    """Return a runnable `hydra <agent> ...` resume command, or None."""
    if client not in (
        "claude",
        "codex",
        "agy",
        "pi",
        "omp",
        "opencode",
        "aider",
        "goose",
        "qwen",
    ):
        return None
    # Non-interactive runs (for example `-p`, `exec`, `run`) do not need a hint.
    if opts.passthrough:
        return None
    parts = _command_prefix(client, opts, provider_id, active_provider)
    if client == "claude":
        session_id = _claude_session_id(env, started_at)
        parts.extend(["--resume", session_id] if session_id else ["--continue"])
    elif client == "codex":
        session_id = _codex_session_id(env, started_at)
        parts.extend(["resume", session_id] if session_id else ["resume", "--last"])
    elif client == "agy":
        session_id = _agy_session_id(env, cwd)
        parts.extend(["--conversation", session_id] if session_id else ["--continue"])
    elif client in ("pi", "omp", "opencode"):
        parts.append("--continue")
    elif client == "aider":
        parts.append("--restore-chat-history")
    elif client == "goose":
        parts.extend(["session", "--resume"])
    elif client == "qwen":
        session_id = _qwen_session_id(env, started_at)
        parts.extend(["--resume", session_id] if session_id else ["--continue"])
    return " ".join(parts) if parts else None
