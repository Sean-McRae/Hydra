"""Update Hydra in place from the main branch on GitHub."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from .config import HydraError

DEFAULT_URL = "https://github.com/Sean-McRae/Hydra/archive/refs/heads/main.tar.gz"
INSTALL_ITEMS = ("hydra", "hydra_cli", "README.md", "CHANGELOG.md", "LICENSE")


def install_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _http_get(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "hydra-updater"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except Exception as exc:
        raise HydraError(f"Could not download Hydra from {url}: {exc}") from exc


def _extract_archive(data: bytes, dest: Path) -> Path:
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except Exception as exc:
        raise HydraError(f"Downloaded Hydra archive is not valid: {exc}") from exc
    with archive:
        for member in archive.getmembers():
            parts = [p for p in Path(member.name).parts if p not in ("", ".")]
            if not parts:
                continue
            if any(part == ".." for part in parts) or member.name.startswith("/"):
                raise HydraError("Downloaded Hydra archive contains an unsafe path.")
            if member.issym() or member.islnk():
                continue
            target = dest.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                continue
            with source, target.open("wb") as handle:
                shutil.copyfileobj(source, handle)
            try:
                mode = member.mode & 0o777
                if mode:
                    os.chmod(target, mode)
            except OSError:
                pass
    candidates = [dest] + sorted(p for p in dest.iterdir() if p.is_dir())
    for candidate in candidates:
        if (candidate / "hydra_cli" / "cli.py").is_file() and (candidate / "hydra").is_file():
            return candidate
    raise HydraError("Downloaded Hydra archive did not contain Hydra files.")


def _fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for item in INSTALL_ITEMS:
        path = root / item
        if not path.exists():
            continue
        files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
        for file_path in files:
            if "__pycache__" in file_path.parts or file_path.suffix == ".pyc":
                continue
            relative = file_path.relative_to(root).as_posix().encode("utf-8")
            digest.update(relative + b"\0")
            try:
                digest.update(file_path.read_bytes())
            except OSError:
                continue
            digest.update(b"\0")
    return digest.hexdigest()


def _copy_items(source: Path, destination: Path) -> None:
    for item in INSTALL_ITEMS:
        src = source / item
        if not src.exists():
            continue
        dst = destination / item
        if dst.exists():
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            shutil.copy2(src, dst)
    hydra_script = destination / "hydra"
    if hydra_script.exists():
        try:
            os.chmod(hydra_script, 0o755)
        except OSError:
            pass


def _swap_in(target: Path, source: Path) -> None:
    parent = target.parent
    try:
        stage = Path(tempfile.mkdtemp(prefix=".hydra-update-", dir=str(parent)))
    except OSError as exc:
        raise HydraError(f"Cannot write next to {target}: {exc}") from exc
    old = parent / (target.name + ".previous")
    try:
        _copy_items(source, stage)
        if old.exists():
            shutil.rmtree(old)
        os.replace(target, old)
        try:
            os.replace(stage, target)
        except Exception:
            if not target.exists() and old.exists():
                os.replace(old, target)
            raise
        shutil.rmtree(old, ignore_errors=True)
    except HydraError:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    except OSError as exc:
        shutil.rmtree(stage, ignore_errors=True)
        raise HydraError(f"Could not replace {target}: {exc}") from exc


def _git_update(target: Path, check_only: bool) -> None:
    git = shutil.which("git")
    if not git:
        raise HydraError("This is a git checkout, but git is not installed. Use the install script to update instead.")
    if check_only:
        fetch = subprocess.run([git, "-C", str(target), "fetch", "--quiet"], text=True, capture_output=True)
        if fetch.returncode != 0:
            raise HydraError(f"git fetch failed: {(fetch.stderr or fetch.stdout).strip()}")
        count = subprocess.run(
            [git, "-C", str(target), "rev-list", "--count", "HEAD..@{u}"],
            text=True,
            capture_output=True,
        )
        behind = count.stdout.strip() if count.returncode == 0 else ""
        if behind and behind != "0":
            print(f"Update available: this checkout is {behind} commit(s) behind.")
        else:
            print("Hydra is already up to date.")
        return
    result = subprocess.run([git, "-C", str(target), "pull", "--ff-only"], text=True, capture_output=True)
    output = (result.stdout or result.stderr or "").strip()
    if result.returncode != 0:
        detail = output or "git pull failed"
        raise HydraError(f"Could not update the git checkout: {detail}")
    if "Already up to date" in output or "Already up-to-date" in output:
        print("Hydra is already up to date.")
    else:
        print("Updated Hydra from the git remote.")


def update_hydra(
    check_only: bool = False,
    archive_url: str = DEFAULT_URL,
    timeout: float = 60.0,
    fetch: Optional[Callable[[str, float], bytes]] = None,
    root: Optional[Path] = None,
) -> None:
    """Check for or install the latest Hydra files."""
    target = Path(root) if root is not None else install_root()
    target = target.resolve()
    if (target / ".git").exists():
        _git_update(target, check_only)
        return
    if not (target / "hydra").is_file() or not (target / "hydra_cli").is_dir():
        raise HydraError(
            "This copy of Hydra was not installed with install.sh. "
            "Update it with your package manager, or reinstall with the Hydra install script."
        )
    getter = fetch or _http_get
    data = getter(archive_url, timeout)
    with tempfile.TemporaryDirectory(prefix="hydra-update-") as temp:
        source = _extract_archive(data, Path(temp))
        same = _fingerprint(target) == _fingerprint(source)
        if check_only:
            if same:
                print("Hydra is already up to date.")
            else:
                print("Update available: a newer Hydra is available on GitHub.")
            return
        if same:
            print("Hydra is already up to date.")
            return
        _swap_in(target, source)
    print("Updated Hydra to the latest version. New launches will use it.")
