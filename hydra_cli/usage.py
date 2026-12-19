"""Persistent utilization counters shared by gateways and CLI commands."""
from __future__ import annotations

import datetime as _dt
import json
import os
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .config import config_dir

try:  # POSIX advisory locking; gracefully ignored elsewhere.
    import fcntl  # type: ignore
except Exception:  # pragma: no cover
    fcntl = None  # type: ignore


def usage_path() -> Path:
    return config_dir() / "usage.json"


def _empty() -> Dict[str, Any]:
    today = _dt.date.today().isoformat()
    return {
        "version": 1,
        "requests": 0,
        "errors": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "compactions": 0,
        "models": {},
        "providers": {},
        "daily": {today: {"requests": 0, "input_tokens": 0, "output_tokens": 0, "compactions": 0}},
        "last": {},
        "updated_at": None,
    }


def _merge_defaults(data: Any) -> Dict[str, Any]:
    base = _empty()
    if not isinstance(data, dict):
        return base
    for key in ("version", "requests", "errors", "input_tokens", "output_tokens", "cached_tokens", "compactions"):
        if key in data:
            base[key] = data[key]
    for key in ("models", "providers", "daily"):
        if isinstance(data.get(key), dict):
            base[key] = data[key]
    if isinstance(data.get("last"), dict):
        base["last"] = data["last"]
    if data.get("updated_at"):
        base["updated_at"] = data["updated_at"]
    return base


def _read_unlocked() -> Dict[str, Any]:
    try:
        return _merge_defaults(json.loads(usage_path().read_text(encoding="utf-8")))
    except Exception:
        return _empty()


def _write_unlocked(data: Dict[str, Any]) -> None:
    path = usage_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix="usage-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        try:
            os.chmod(tmp_name, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


class _FileLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self) -> "_FileLock":
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.handle = open(str(self.path) + ".lock", "a+")
            if fcntl is not None:
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        except Exception:
            self.handle = None
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.handle is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self.handle.close()
            except Exception:
                pass


def update_usage(mutator) -> Dict[str, Any]:
    """Apply mutator(data) under a cross-process file lock."""
    path = usage_path()
    with _FileLock(path.with_suffix(".json")):
        data = _read_unlocked()
        mutator(data)
        data["updated_at"] = time.time()
        try:
            _write_unlocked(data)
        except Exception:
            pass
        return data


def read_usage() -> Dict[str, Any]:
    path = usage_path()
    with _FileLock(path.with_suffix(".json")):
        return _read_unlocked()


def reset_usage() -> None:
    path = usage_path()
    with _FileLock(path.with_suffix(".json")):
        _write_unlocked(_empty())


def _bump(bucket: Dict[str, Any], *, request: int = 0, error: int = 0, input_tokens: int = 0, output_tokens: int = 0, cached_tokens: int = 0, compactions: int = 0) -> None:
    bucket["requests"] = int(bucket.get("requests") or 0) + request
    if error:
        bucket["errors"] = int(bucket.get("errors") or 0) + error
    bucket["input_tokens"] = int(bucket.get("input_tokens") or 0) + input_tokens
    bucket["output_tokens"] = int(bucket.get("output_tokens") or 0) + output_tokens
    if cached_tokens:
        bucket["cached_tokens"] = int(bucket.get("cached_tokens") or 0) + cached_tokens
    if compactions:
        bucket["compactions"] = int(bucket.get("compactions") or 0) + compactions


class UsageTracker:
    """Thread-safe per-gateway counters with persistent cross-process totals."""

    def __init__(self, provider_id: str, provider: Optional[Dict[str, Any]] = None) -> None:
        self.provider_id = provider_id or "provider"
        self.provider = provider or {}
        self._lock = threading.Lock()
        base = _empty()
        self._session = {
            "started_at": time.time(),
            "requests": 0,
            "errors": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "compactions": 0,
            "models": {},
            "last": {},
        }
        self._base = base

    def record(
        self,
        model: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        compactions: int = 0,
        compaction: bool = False,
        error: bool = False,
        context_tokens: Optional[int] = None,
        context_limit: Optional[int] = None,
        max_output: Optional[int] = None,
        requested_model: str = "",
    ) -> None:
        input_tokens = max(0, int(input_tokens or 0))
        output_tokens = max(0, int(output_tokens or 0))
        cached_tokens = max(0, int(cached_tokens or 0))
        if compaction:
            compactions = max(1, int(compactions or 1))
        model_key = str(model or "unknown")
        now = time.time()
        utilization = None
        if context_tokens and context_limit:
            utilization = round(min(999.0, (context_tokens / float(context_limit)) * 100.0), 2)
        last = {
            "provider": self.provider_id,
            "model": model_key,
            "requested_model": requested_model or model_key,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
            "context_tokens": int(context_tokens or 0),
            "context_limit": int(context_limit or 0),
            "context_utilization_pct": utilization,
            "max_output": int(max_output or 0),
            "compacted": bool(compaction),
            "error": bool(error),
            "at": now,
        }

        with self._lock:
            _bump(self._session, request=0 if error else 1, error=1 if error else 0, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens, compactions=compactions)
            mb = self._session["models"].setdefault(model_key, {"requests": 0, "input_tokens": 0, "output_tokens": 0, "compactions": 0})
            _bump(mb, request=0 if error else 1, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens, compactions=compactions)
            self._session["last"] = last

        def mutate(data: Dict[str, Any]) -> None:
            _bump(data, request=0 if error else 1, error=1 if error else 0, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens, compactions=compactions)
            today = _dt.date.today().isoformat()
            db = data["daily"].setdefault(today, {"requests": 0, "input_tokens": 0, "output_tokens": 0, "compactions": 0})
            _bump(db, request=0 if error else 1, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens, compactions=compactions)
            pb = data["providers"].setdefault(self.provider_id, {"requests": 0, "input_tokens": 0, "output_tokens": 0, "compactions": 0})
            _bump(pb, request=0 if error else 1, error=1 if error else 0, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens, compactions=compactions)
            mdata = data["models"].setdefault(model_key, {"requests": 0, "errors": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "compactions": 0})
            _bump(mdata, request=0 if error else 1, error=1 if error else 0, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens, compactions=compactions)
            mdata["provider"] = self.provider_id
            mdata["last_seen"] = now
            if context_limit:
                mdata["context_limit"] = int(context_limit)
            if max_output:
                mdata["max_output"] = int(max_output)
            data["last"] = last

        try:
            update_usage(mutate)
        except Exception:
            pass

    def record_error(self, model: str, *, requested_model: str = "", details: str = "") -> None:
        self.record(model, error=True, requested_model=requested_model)

    def session_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._session))

    def snapshot(self) -> Dict[str, Any]:
        totals = read_usage()
        return {
            "provider": self.provider_id,
            "session": self.session_snapshot(),
            "totals": totals,
            "last": totals.get("last") or self._session.get("last") or {},
        }
