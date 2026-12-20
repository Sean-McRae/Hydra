"""Remote terminal sessions and local-network discovery for Hydra Android.

Interactive Hydra launches run their agent inside a local PTY hosted by this
module.  The host keeps a small scrollback buffer, a Unix control socket, and
(once enabled with ``hydra remote``) a local HTTP/WebSocket server.  Hydra
Android discovers the server over UDP and attaches to the same terminal stream
as the local user, so every key, slash command, and full-screen UI works.
"""
from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import re
import pty
import queue
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import tempfile
import threading
import time
import tty
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .config import HydraError, config_dir
from .transcript import TranscriptRecorder

DISCOVERY_MAGIC = b"HYDRA_DISCOVER_V1"
DEFAULT_PORT = 8765
DEFAULT_DISCOVERY_PORT = 8766
PROTOCOL_VERSION = 1
MAX_BUFFER_BYTES = 8_000_000
MAX_PAIR_FAILURES = 8
PAIR_WINDOW_S = 60.0
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def sessions_dir() -> Path:
    path = config_dir() / "sessions"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def run_dir() -> Path:
    path = config_dir() / "run"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _socket_path(session_id: str) -> Path:
    path = run_dir() / f"{session_id}.sock"
    if len(str(path).encode("utf-8")) > 100:
        path = Path(tempfile.gettempdir()) / f"hydra-{os.getuid()}-{session_id}.sock"
    return path


def _write_json(path: Path, data: Dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _pid_alive(pid: Any) -> bool:
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return False
    if number <= 0:
        return False
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def control_request(socket_path: str, payload: Dict[str, Any], timeout: float = 3.0) -> Dict[str, Any]:
    """Send one JSON-line request to a session control socket."""
    if not socket_path:
        raise HydraError("Session has no control socket.")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(socket_path)
            conn.sendall(json.dumps(payload).encode("utf-8") + b"\n")
            chunks: List[bytes] = []
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
    except OSError as exc:
        raise HydraError(f"Session control socket is not reachable: {exc}") from exc
    raw = b"".join(chunks).split(b"\n", 1)[0].strip()
    if not raw:
        raise HydraError("Session control socket returned no response.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise HydraError("Session control socket returned invalid JSON.") from exc
    if not isinstance(data, dict):
        raise HydraError("Session control socket returned an invalid response.")
    return data


def list_live_sessions() -> List[Dict[str, Any]]:
    """Return live Hydra-launched sessions with their current status."""
    live: List[Dict[str, Any]] = []
    directory = sessions_dir()
    for path in sorted(directory.glob("*.json")):
        record = _read_json(path)
        if not record:
            try:
                path.unlink()
            except OSError:
                pass
            continue
        sock = str(record.get("socket") or "")
        try:
            response = control_request(sock, {"action": "status"}, timeout=0.8)
        except HydraError:
            if not _pid_alive(record.get("pid")):
                try:
                    path.unlink()
                except OSError:
                    pass
                if sock:
                    try:
                        os.unlink(sock)
                    except OSError:
                        pass
            continue
        if not response.get("ok"):
            continue
        record["status"] = response
        live.append(record)
    live.sort(key=lambda item: float(item.get("started_at") or 0), reverse=True)
    return live


def enable_session_remote(record: Dict[str, Any], **options: Any) -> Dict[str, Any]:
    response = control_request(
        str(record.get("socket") or ""),
        {"action": "enable_remote", **options},
        timeout=15.0,
    )
    if not response.get("ok"):
        raise HydraError(str(response.get("error") or "Could not enable remote access."))
    return response


def disable_session_remote(record: Dict[str, Any]) -> Dict[str, Any]:
    response = control_request(str(record.get("socket") or ""), {"action": "disable_remote"}, timeout=6.0)
    if not response.get("ok"):
        raise HydraError(str(response.get("error") or "Could not disable remote access."))
    return response


def format_pairing_code(code: Optional[str]) -> str:
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(digits) == 6:
        return f"{digits[:3]} {digits[3:]}"
    return digits


def get_local_ip_for(peer: str = "8.8.8.8", bind: str = "0.0.0.0") -> str:
    """Return the local IP that reaches ``peer``."""
    if bind and bind not in ("0.0.0.0", "::"):
        if bind not in ("127.0.0.1", "localhost"):
            return bind
        return "127.0.0.1"
    candidates = [peer] if peer else []
    candidates.append("8.8.8.8")
    for target in candidates:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with probe:
                probe.settimeout(0.2)
                probe.connect((target, 9))
                address = probe.getsockname()[0]
                if address and not address.startswith("127."):
                    return address
        except OSError:
            continue
    try:
        address = socket.gethostbyname(socket.gethostname())
        if address:
            return address
    except OSError:
        pass
    return "127.0.0.1"


def all_local_ips() -> List[str]:
    addresses: List[str] = []
    try:
        primary = get_local_ip_for()
        if primary:
            addresses.append(primary)
    except Exception:
        pass
    try:
        host = socket.gethostname()
        for family, _, _, _, sockaddr in socket.getaddrinfo(host, None, socket.AF_INET):
            address = sockaddr[0]
            if address and address not in addresses:
                addresses.append(address)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = info[4][0]
            if address and address not in addresses:
                addresses.append(address)
    except OSError:
        pass
    return addresses or ["127.0.0.1"]


# ---------------------------------------------------------------------------
# WSL networking helpers
#
# WSL2 uses a private NAT network by default.  Its Linux IP (usually
# 172.x.x.x) is not on the Wi-Fi/Ethernet network, so a phone cannot reach it
# and UDP discovery never leaves the Windows host.  Mirrored networking makes
# WSL share the Windows LAN interfaces; until it is enabled, Hydra can only
# explain the forwarding workaround.
# ---------------------------------------------------------------------------


def _windows_interop_commands() -> List[str]:
    commands: List[str] = []
    for name in ("powershell.exe", "cmd.exe"):
        found = shutil.which(name)
        if found and found not in commands:
            commands.append(found)
    for path in (
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        "/mnt/c/Windows/System32/cmd.exe",
    ):
        if os.path.exists(path) and path not in commands:
            commands.append(path)
    return commands


def _run_windows_powershell(script: str, timeout: float = 12.0) -> str:
    if not is_wsl():
        return ""
    for exe in _windows_interop_commands():
        if not exe.lower().endswith("powershell.exe"):
            continue
        try:
            result = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive", "-NoLogo", "-WindowStyle", "Hidden", "-Command", script],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, UnicodeError):
            continue
        if result.returncode == 0 and (result.stdout or "").strip():
            return result.stdout
    return ""


def is_wsl() -> bool:
    """Return True inside WSL1 or WSL2."""
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        release = Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        release = ""
    return "microsoft" in release or "wsl" in release


def windows_host_lan_ips(timeout: float = 12.0) -> List[str]:
    """Return the Windows host's LAN IPv4 addresses when running in WSL."""
    if not is_wsl():
        return []
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "$ips = @(); "
        "$ips += Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway } "
        "| ForEach-Object { $_.IPv4Address } | ForEach-Object { $_.IPAddress }; "
        "if (-not $ips) { $ips += Get-NetIPAddress -AddressFamily IPv4 "
        "| Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' "
        "-and $_.InterfaceAlias -notmatch 'vEthernet|WSL|Docker|Hyper-V|Loopback' } "
        "| ForEach-Object { $_.IPAddress } }; "
        "if (-not $ips) { $ips += Get-WmiObject Win32_NetworkAdapterConfiguration "
        "-Filter 'IPEnabled=True' | Where-Object { $_.DefaultIPGateway } "
        "| ForEach-Object { $_.IPAddress } }; "
        "$ips | Where-Object { $_ } | Select-Object -Unique"
    )
    output = _run_windows_powershell(script, timeout=timeout)
    addresses: List[str] = []
    for line in output.splitlines():
        try:
            address = ipaddress.IPv4Address(line.strip())
        except ipaddress.AddressValueError:
            continue
        if address.is_loopback or address.is_link_local or address.is_multicast:
            continue
        text = str(address)
        if text not in addresses:
            addresses.append(text)
    return addresses


WSL_NAT_NETWORK = ipaddress.IPv4Network("172.16.0.0/12")
WSL_VMCREATOR_ID = "{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}"


def wsl_networking_mode() -> str:
    """Return the WSL networking mode when wslinfo can report it."""
    if not is_wsl():
        return ""
    exe = shutil.which("wslinfo")
    if not exe:
        return ""
    try:
        result = subprocess.run(
            [exe, "--networking-mode"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    mode = (result.stdout or "").strip().lower().splitlines()[0] if (result.stdout or "").strip() else ""
    return mode if mode in ("nat", "mirrored", "bridged", "virtioproxy", "consomme") else ""


def _looks_like_wsl_nat_ip(address: str) -> bool:
    try:
        return ipaddress.IPv4Address(address) in WSL_NAT_NETWORK
    except ipaddress.AddressValueError:
        return False


def wsl_network_status() -> Dict[str, Any]:
    """Describe whether this WSL instance has LAN-visible addresses."""
    if not is_wsl():
        return {
            "is_wsl": False,
            "is_nat": False,
            "mode": "",
            "local_ips": [],
            "windows_lan_ips": [],
            "shared_ips": [],
        }
    local_ips = [ip for ip in all_local_ips() if not ip.startswith("127.")]
    host_ips = windows_host_lan_ips()
    shared = [ip for ip in local_ips if ip in set(host_ips)]
    mode = wsl_networking_mode()
    if mode in ("mirrored", "bridged", "virtioproxy", "consomme") or shared:
        is_nat = False
    elif mode == "nat" or host_ips:
        is_nat = bool(local_ips)
    else:
        # The Windows query failed. Do not mislabel a LAN-style address as NAT:
        # WSL2 NAT normally uses a private 172.16.0.0/12 address.
        is_nat = bool(local_ips) and all(_looks_like_wsl_nat_ip(ip) for ip in local_ips)
    return {
        "is_wsl": True,
        "is_nat": is_nat,
        "mode": mode,
        "local_ips": local_ips,
        "windows_lan_ips": host_ips,
        "shared_ips": shared,
    }


def _firewall_rule_names(port: int, discovery_port: int) -> Dict[str, str]:
    return {
        "tcp": f"Hydra Remote TCP {port}",
        "udp": f"Hydra Remote UDP {discovery_port}",
        "hyperv_tcp": f"Hydra Remote WSL TCP {port}",
        "hyperv_udp": f"Hydra Remote WSL UDP {discovery_port}",
    }


def _wsl_firewall_marker_path() -> Path:
    return config_dir() / "wsl-firewall.json"


def _wsl_firewall_marked(port: int, discovery_port: int) -> bool:
    data = _read_json(_wsl_firewall_marker_path()) or {}
    try:
        return int(data.get("port")) == int(port) and int(data.get("discovery_port")) == int(discovery_port)
    except (TypeError, ValueError):
        return False


def _mark_wsl_firewall(port: int, discovery_port: int) -> None:
    try:
        _write_json(
            _wsl_firewall_marker_path(),
            {"port": int(port), "discovery_port": int(discovery_port), "updated_at": time.time()},
        )
    except OSError:
        pass


def wsl_firewall_ready(port: int = DEFAULT_PORT, discovery_port: int = DEFAULT_DISCOVERY_PORT, timeout: float = 12.0) -> bool:
    """Return True when Windows and Hyper-V firewall rules allow Hydra Remote."""
    if not is_wsl():
        return True
    if _wsl_firewall_marked(port, discovery_port):
        return True
    names = _firewall_rule_names(port, discovery_port)
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "$ready = $true; "
        f"if (-not (Get-NetFirewallRule -Name '{names['tcp']}')) {{ $ready = $false }}; "
        f"if (-not (Get-NetFirewallRule -Name '{names['udp']}')) {{ $ready = $false }}; "
        "if (Get-Command Get-NetFirewallHyperVRule -ErrorAction SilentlyContinue) { "
        f"  if (-not (Get-NetFirewallHyperVRule -Name '{names['hyperv_tcp']}')) {{ $ready = $false }}; "
        f"  if (-not (Get-NetFirewallHyperVRule -Name '{names['hyperv_udp']}')) {{ $ready = $false }}; "
        "}; "
        "if ($ready) { 'ready' } else { 'missing' }"
    )
    output = _run_windows_powershell(script, timeout=timeout)
    if "ready" in output.split():
        _mark_wsl_firewall(port, discovery_port)
        return True
    return False


def _wsl_firewall_setup_script(port: int, discovery_port: int) -> str:
    names = _firewall_rule_names(port, discovery_port)
    return (
        "$ErrorActionPreference='Stop'; "
        "try { "
        f"  Remove-NetFirewallRule -Name '{names['tcp']}' -ErrorAction SilentlyContinue; "
        f"  Remove-NetFirewallRule -Name '{names['udp']}' -ErrorAction SilentlyContinue; "
        f"  New-NetFirewallRule -Name '{names['tcp']}' -DisplayName 'Hydra Remote' -Direction Inbound "
        "-Action Allow -Protocol TCP -LocalPort " + str(int(port)) + " -Profile Any | Out-Null; "
        f"  New-NetFirewallRule -Name '{names['udp']}' -DisplayName 'Hydra Remote Discovery' -Direction Inbound "
        "-Action Allow -Protocol UDP -LocalPort " + str(int(discovery_port)) + " -Profile Any | Out-Null; "
        "  if (Get-Command New-NetFirewallHyperVRule -ErrorAction SilentlyContinue) { "
        "    try { "
        f"      Remove-NetFirewallHyperVRule -Name '{names['hyperv_tcp']}' -ErrorAction SilentlyContinue; "
        f"      Remove-NetFirewallHyperVRule -Name '{names['hyperv_udp']}' -ErrorAction SilentlyContinue; "
        f"      New-NetFirewallHyperVRule -Name '{names['hyperv_tcp']}' -DisplayName 'Hydra Remote' "
        "-Direction Inbound -Action Allow -VMCreatorId '" + WSL_VMCREATOR_ID + "' -Protocol TCP -LocalPorts " + str(int(port)) + " | Out-Null; "
        f"      New-NetFirewallHyperVRule -Name '{names['hyperv_udp']}' -DisplayName 'Hydra Remote Discovery' "
        "-Direction Inbound -Action Allow -VMCreatorId '" + WSL_VMCREATOR_ID + "' -Protocol UDP -LocalPorts " + str(int(discovery_port)) + " | Out-Null; "
        "    } catch {}; "
        "  }; "
        "  exit 0; "
        "} catch { exit 1 }"
    )


def _run_windows_powershell_elevated(script: str, timeout: float = 120.0) -> Dict[str, Any]:
    """Run a PowerShell script on Windows with one UAC prompt."""
    if not is_wsl():
        return {"ok": False, "error": "Not running in WSL."}
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    launcher = (
        "$ErrorActionPreference='Stop'; "
        "$p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -PassThru "
        "-WindowStyle Hidden -ArgumentList '-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-EncodedCommand','"
        + encoded
        + "'; exit $p.ExitCode"
    )
    for exe in _windows_interop_commands():
        if not exe.lower().endswith("powershell.exe"):
            continue
        try:
            result = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive", "-NoLogo", "-Command", launcher],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, UnicodeError):
            continue
        return {"ok": result.returncode == 0, "error": (result.stderr or "").strip()}
    return {"ok": False, "error": "PowerShell is not available from WSL."}


def ensure_wsl_firewall(port: int = DEFAULT_PORT, discovery_port: int = DEFAULT_DISCOVERY_PORT, announce=None) -> Dict[str, Any]:
    """Make sure Windows and Hyper-V firewall allow Hydra Remote from WSL."""
    if not is_wsl():
        return {"ok": True, "changed": False}
    if wsl_firewall_ready(port, discovery_port):
        return {"ok": True, "changed": False}
    if callable(announce):
        announce()
    result = _run_windows_powershell_elevated(_wsl_firewall_setup_script(port, discovery_port))
    if result.get("ok"):
        _mark_wsl_firewall(port, discovery_port)
        return {"ok": True, "changed": True}
    return {"ok": False, "changed": False, "error": str(result.get("error") or "")}


def wsl_remote_guidance(
    port: int = DEFAULT_PORT,
    discovery_port: int = DEFAULT_DISCOVERY_PORT,
    wsl_host: Optional[str] = None,
    windows_lan_ips: Optional[List[str]] = None,
) -> List[str]:
    """Return plain-text instructions for a WSL2 NAT remote session."""
    wsl_host = wsl_host or get_local_ip_for()
    host_ips = windows_lan_ips if windows_lan_ips is not None else windows_host_lan_ips()
    lan_host = host_ips[0] if host_ips else "<windows-lan-ip>"
    lines = [
        "WSL NAT network detected — your phone cannot reach this WSL-only address.",
        f"  WSL address:        {wsl_host}:{port}",
        f"  Windows LAN address: {lan_host}" if host_ips else "  Windows LAN address: not detected (run ipconfig in Windows)",
        "",
        "Recommended: switch WSL to mirrored networking so it uses the Windows LAN interface:",
        "  1. Run: hydra remote --wsl-mirrored   (or add [wsl2] networkingMode=mirrored to C:\\Users\\<you>\\.wslconfig)",
        "  2. In Windows PowerShell run: wsl --shutdown",
        "  3. Reopen WSL, start your Hydra session, and run: hydra remote",
        "  Hydra opens the Windows firewall for you with one permission prompt (TCP + UDP, host + Hyper-V):",
        f'    New-NetFirewallRule -DisplayName "Hydra Remote" -Direction Inbound -Action Allow -Protocol TCP -LocalPort {port} -Profile Private',
        f'    New-NetFirewallRule -DisplayName "Hydra Remote Discovery" -Direction Inbound -Action Allow -Protocol UDP -LocalPort {discovery_port} -Profile Private',
        f"    New-NetFirewallHyperVRule -Name 'Hydra Remote WSL TCP' -DisplayName 'Hydra Remote' -Direction Inbound -Action Allow -VMCreatorId '{WSL_VMCREATOR_ID}' -Protocol TCP -LocalPorts {port}",
        f"    New-NetFirewallHyperVRule -Name 'Hydra Remote WSL UDP' -DisplayName 'Hydra Remote Discovery' -Direction Inbound -Action Allow -VMCreatorId '{WSL_VMCREATOR_ID}' -Protocol UDP -LocalPorts {discovery_port}",
        "",
        "Without mirrored networking (manual address only; Local Network scan still needs mirrored networking):",
        "  In Admin PowerShell on Windows:",
        f"    netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport={port} connectaddress={wsl_host} connectport={port}",
        f'    New-NetFirewallRule -DisplayName "Hydra Remote" -Direction Inbound -Action Allow -Protocol TCP -LocalPort {port} -Profile Private',
        f"  In Hydra Android tap Connect by address and enter {lan_host}:{port}",
    ]
    return lines


def _windows_path_to_wsl(path: str) -> Optional[Path]:
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", path.strip())
    if not match:
        return None
    drive = match.group(1).lower()
    rest = match.group(2).replace("\\", "/")
    return Path(f"/mnt/{drive}/{rest}")


def find_wslconfig_path() -> Optional[Path]:
    """Find the Windows user's .wslconfig from inside WSL."""
    if not is_wsl():
        return None
    profile = os.environ.get("USERPROFILE") or _run_windows_powershell(
        "[Environment]::GetFolderPath('UserProfile')"
    ).strip()
    if not profile:
        return None
    converted = _windows_path_to_wsl(profile.splitlines()[0])
    if converted is None:
        return None
    return converted / ".wslconfig"


def _set_wslconfig_mirrored(text: str) -> Tuple[str, bool]:
    """Return .wslconfig content with [wsl2] networkingMode=mirrored."""
    lines = text.splitlines()
    out: List[str] = []
    in_wsl2 = False
    found_section = False
    inserted = False
    changed = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_wsl2 and not inserted:
                trailing: List[str] = []
                while out and not out[-1].strip():
                    trailing.insert(0, out.pop())
                out.append("networkingMode=mirrored")
                out.extend(trailing)
                inserted = True
                changed = True
            in_wsl2 = stripped[1:-1].strip().lower() == "wsl2"
            if in_wsl2:
                found_section = True
            out.append(line)
            continue
        if in_wsl2 and re.match(r"^\s*networkingMode\s*=", line, re.IGNORECASE):
            if re.match(r"^\s*networkingMode\s*=\s*mirrored\s*$", line, re.IGNORECASE):
                out.append(line)
                inserted = True
            else:
                out.append("networkingMode=mirrored")
                inserted = True
                changed = True
            continue
        out.append(line)
    if in_wsl2 and not inserted:
        while out and not out[-1].strip():
            out.pop()
        out.append("networkingMode=mirrored")
        inserted = True
        changed = True
    if not found_section:
        if out and out[-1].strip():
            out.append("")
        out.extend(["[wsl2]", "networkingMode=mirrored"])
        changed = True
    rendered = "\n".join(out).rstrip() + "\n"
    return rendered, changed


def configure_wsl_mirrored() -> Dict[str, Any]:
    """Enable WSL mirrored networking in the Windows user's .wslconfig."""
    if not is_wsl():
        raise HydraError("--wsl-mirrored is only available inside WSL.")
    path = find_wslconfig_path()
    if path is None:
        raise HydraError(
            "Could not locate the Windows user profile. Add networkingMode=mirrored "
            "under [wsl2] in C:\\Users\\<you>\\.wslconfig manually."
        )
    existed = path.exists()
    old_text = path.read_text(encoding="utf-8", errors="replace") if existed else ""
    new_text, changed = _set_wslconfig_mirrored(old_text)
    backup: Optional[Path] = None
    if changed:
        if existed:
            backup = path.with_name(path.name + ".hydra-backup")
            if not backup.exists():
                shutil.copy2(path, backup)
        path.write_text(new_text, encoding="utf-8")
    return {"path": str(path), "changed": changed, "backup": str(backup) if backup else None}


class PairingError(HydraError):
    def __init__(self, message: str, status: int = 403):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Persistent paired-device tokens
#
# A device pairs once with a 6-digit code.  The issued token is remembered as a
# SHA-256 hash on this computer, so the same phone can reconnect to later
# sessions without another code.  New devices still need the current code.

MAX_PAIRED_DEVICES = 64
_device_store_lock = threading.RLock()


def _device_store_path() -> Path:
    return config_dir() / "remote-devices.json"


def _hash_device_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _load_paired_devices() -> List[Dict[str, Any]]:
    data = _read_json(_device_store_path())
    if not data:
        return []
    devices = data.get("devices")
    if not isinstance(devices, list):
        return []
    cleaned: List[Dict[str, Any]] = []
    for item in devices:
        if not isinstance(item, dict):
            continue
        digest = str(item.get("token_sha256") or "").strip()
        if len(digest) != 64:
            continue
        try:
            paired_at = float(item.get("paired_at") or 0.0)
        except (TypeError, ValueError):
            paired_at = 0.0
        cleaned.append(
            {
                "token_sha256": digest,
                "device": str(item.get("device") or "Android")[:80],
                "paired_at": paired_at,
            }
        )
    return cleaned


def device_token_valid(token: Any) -> bool:
    if not isinstance(token, str) or not token:
        return False
    digest = _hash_device_token(token)
    with _device_store_lock:
        return any(hmac.compare_digest(digest, str(item.get("token_sha256") or "")) for item in _load_paired_devices())


def remember_device_token(token: str, device: str = "Android") -> None:
    digest = _hash_device_token(token)
    with _device_store_lock:
        devices = [item for item in _load_paired_devices() if not hmac.compare_digest(digest, str(item.get("token_sha256") or ""))]
        devices.append(
            {
                "token_sha256": digest,
                "device": str(device or "Android").strip()[:80] or "Android",
                "paired_at": time.time(),
            }
        )
        devices = devices[-MAX_PAIRED_DEVICES:]
        _write_json(_device_store_path(), {"version": 1, "devices": devices}, mode=0o600)


# ---------------------------------------------------------------------------
# WebSocket helpers (RFC 6455, server side, no external dependencies)


def ws_encode_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


class WebSocketReader:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buffer = bytearray()

    def _read_exact(self, count: int) -> bytes:
        while len(self.buffer) < count:
            chunk = self.sock.recv(max(4096, count - len(self.buffer)))
            if not chunk:
                raise EOFError("websocket closed")
            self.buffer.extend(chunk)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def _read_frame(self) -> Tuple[bool, int, bytes]:
        first, second = self._read_exact(2)
        final = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        if length > 2_000_000:
            raise ValueError("websocket frame too large")
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return final, opcode, payload

    def recv_message(self) -> Tuple[int, bytes]:
        fragments: List[bytes] = []
        message_opcode: Optional[int] = None
        while True:
            final, opcode, payload = self._read_frame()
            if opcode in (0x8, 0x9, 0xA):
                return opcode, payload
            if opcode == 0x0:
                if message_opcode is None:
                    raise ValueError("unexpected continuation frame")
                fragments.append(payload)
            elif opcode in (0x1, 0x2):
                if message_opcode is not None:
                    raise ValueError("unexpected new data frame")
                message_opcode = opcode
                fragments = [payload]
            else:
                raise ValueError("unsupported websocket opcode")
            if final:
                return int(message_opcode), b"".join(fragments)


def ws_send(sock: socket.socket, lock: threading.Lock, opcode: int, payload: bytes) -> None:
    with lock:
        sock.sendall(ws_encode_frame(opcode, payload))


TERMINAL_SNAPSHOT_CHUNK = 262_144


class _WebSocketClient:
    def __init__(self, server: "RemoteServer", sock: socket.socket, terminal: bool = True):
        self.server = server
        self.sock = sock
        self.session = server.session
        self.terminal = bool(terminal)
        self.send_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.closed = False
        if self.terminal:
            self.queue, snapshot = self.session.subscribe(on_overflow=self._terminal_overflow)
            self.snapshot = snapshot
        else:
            self.queue = None
            self.snapshot = b""
        self.transcript_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=128)
        self._transcript_listener = self._enqueue_transcript
        self.session.transcript.add_listener(self._transcript_listener)
        # Register first, then snapshot, so no transcript update is missed.
        self._transcript_snapshot = self.session.transcript.snapshot()
        self.sender: Optional[threading.Thread] = None
        self.transcript_sender: Optional[threading.Thread] = None

    def _terminal_overflow(self) -> None:
        self.close()

    def _enqueue_transcript(self, message: Dict[str, Any]) -> None:
        if self.stop_event.is_set() or self.closed:
            return
        try:
            self.transcript_queue.put_nowait(message)
        except queue.Full:
            # A client that cannot keep up is better reconnected than silently
            # left with stale transcript state.
            self.close()

    def send_json(self, data: Dict[str, Any]) -> None:
        ws_send(self.sock, self.send_lock, 0x1, json.dumps(data).encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        if data:
            ws_send(self.sock, self.send_lock, 0x2, data)

    def send_binary_chunks(self, data: bytes) -> None:
        for offset in range(0, len(data), TERMINAL_SNAPSHOT_CHUNK):
            self.send_binary(data[offset : offset + TERMINAL_SNAPSHOT_CHUNK])

    def _sender_loop(self) -> None:
        try:
            while not self.stop_event.is_set():
                if self.queue is None:
                    return
                try:
                    chunk = self.queue.get(timeout=0.25)
                except queue.Empty:
                    continue
                if not chunk:
                    continue
                chunks = [chunk]
                total = len(chunk)
                while total < 65536:
                    try:
                        more = self.queue.get_nowait()
                    except queue.Empty:
                        break
                    chunks.append(more)
                    total += len(more)
                self.send_binary(b"".join(chunks))
        except OSError:
            pass
        finally:
            self.close()

    def _transcript_sender_loop(self) -> None:
        try:
            while not self.stop_event.is_set():
                try:
                    message = self.transcript_queue.get(timeout=0.25)
                except queue.Empty:
                    continue
                self.send_json(message)
        except OSError:
            pass
        finally:
            self.close()

    def run(self) -> None:
        reader = WebSocketReader(self.sock)
        try:
            self.send_json(
                {
                    "type": "hello",
                    "protocol": PROTOCOL_VERSION,
                    "session": self.session.public_info(),
                    "cols": self.session.cols,
                    "rows": self.session.rows,
                    "capabilities": ["terminal", "transcript"],
                    "transcript_version": 1,
                    "terminal": self.terminal,
                }
            )
            self.send_json({"type": "transcript", **self._transcript_snapshot})
            if self.terminal:
                self.send_binary_chunks(self.snapshot)
                self.sender = threading.Thread(target=self._sender_loop, name="hydra-remote-sender", daemon=True)
                self.sender.start()
            self.transcript_sender = threading.Thread(
                target=self._transcript_sender_loop,
                name="hydra-remote-transcript-sender",
                daemon=True,
            )
            self.transcript_sender.start()
            while not self.stop_event.is_set():
                opcode, payload = reader.recv_message()
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    ws_send(self.sock, self.send_lock, 0xA, payload)
                    continue
                if opcode == 0xA:
                    continue
                if opcode == 0x2:
                    self.session.write_input(payload)
                    continue
                if opcode == 0x1:
                    try:
                        message = json.loads(payload.decode("utf-8"))
                    except Exception:
                        continue
                    if not isinstance(message, dict):
                        continue
                    kind = message.get("type")
                    if kind == "input":
                        try:
                            raw = base64.b64decode(str(message.get("data") or ""), validate=False)
                        except Exception:
                            continue
                        self.session.write_input(raw)
                    elif kind == "resize":
                        try:
                            cols = max(20, min(400, int(message.get("cols"))))
                            rows = max(5, min(200, int(message.get("rows"))))
                        except (TypeError, ValueError):
                            continue
                        self.session.resize(cols, rows)
                    elif kind == "ping":
                        self.send_json({"type": "pong"})
        except (EOFError, OSError, ValueError):
            pass
        finally:
            self.close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.stop_event.set()
        try:
            self.session.transcript.remove_listener(self._transcript_listener)
        except Exception:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        self.server.unregister_client(self)
        if self.queue is not None:
            self.session.unsubscribe(self.queue)


class _HydraHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, remote_server: "RemoteServer"):
        self.remote_server = remote_server
        super().__init__(address, handler)


class _RemoteHandler(BaseHTTPRequestHandler):
    server_version = "HydraRemote/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    @property
    def remote(self) -> "RemoteServer":
        return self.server.remote_server  # type: ignore[attr-defined]

    def _send_json(self, status: int, data: Dict[str, Any]) -> None:
        body = json.dumps(data).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        remote = self.remote
        if path == "/api/ping":
            self._send_json(200, {"service": "hydra-remote", "version": PROTOCOL_VERSION, "session_id": remote.session.id})
            return
        if path == "/api/info":
            self._send_json(
                200,
                {
                    "service": "hydra-remote",
                    "version": PROTOCOL_VERSION,
                    "session": remote.session.public_info(),
                    "pairing": remote.pairing,
                    "transport": "websocket-terminal-v1",
                    "capabilities": ["terminal", "transcript"],
                    "transcript_version": 1,
                },
            )
            return
        if path == "/api/auth":
            token = urllib.parse.parse_qs(parsed.query).get("token", [""])[0]
            if remote.token_valid(token):
                self._send_json(200, {"ok": True})
            else:
                self._send_json(401, {"ok": False, "error": "Invalid or expired token."})
            return
        if path == "/api/transcript":
            query = urllib.parse.parse_qs(parsed.query)
            token = query.get("token", [""])[0]
            if not token:
                auth = self.headers.get("Authorization") or ""
                if auth.lower().startswith("bearer "):
                    token = auth[7:].strip()
            if not remote.token_valid(token):
                self._send_json(401, {"error": "Invalid or expired token."})
                return
            self._send_json(200, remote.session.transcript.snapshot())
            return
        if path == "/ws":
            self._websocket(remote, parsed)
            return
        self._send_json(404, {"error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/pair":
            self._send_json(404, {"error": "Not found."})
            return
        remote = self.remote
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > 8192:
            self._send_json(400, {"error": "Invalid request body."})
            return
        body = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except Exception:
            self._send_json(400, {"error": "Invalid JSON."})
            return
        if not isinstance(data, dict):
            self._send_json(400, {"error": "Invalid JSON."})
            return
        try:
            token = remote.pair(data.get("code"), str(data.get("device") or "Android"))
        except PairingError as exc:
            self._send_json(exc.status, {"error": str(exc)})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "token": token,
                "session": remote.session.public_info(),
                "pairing": remote.pairing,
            },
        )

    def _websocket(self, remote: "RemoteServer", parsed: urllib.parse.ParseResult) -> None:
        token = urllib.parse.parse_qs(parsed.query).get("token", [""])[0]
        if not remote.token_valid(token):
            self._send_json(401, {"error": "Invalid or expired token."})
            return
        key = self.headers.get("Sec-WebSocket-Key")
        upgrade = (self.headers.get("Upgrade") or "").lower()
        if not key or upgrade != "websocket":
            self._send_json(400, {"error": "WebSocket upgrade required."})
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            "\r\n"
        )
        try:
            self.connection.sendall(response.encode("ascii"))
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            return
        query = urllib.parse.parse_qs(parsed.query)
        terminal_param = (query.get("terminal") or ["1"])[0].strip().lower()
        terminal = terminal_param not in ("0", "false", "off", "no")
        self.close_connection = True
        client = _WebSocketClient(remote, self.connection, terminal=terminal)
        remote.register_client(client)
        client.run()


class RemoteServer:
    """Local HTTP + WebSocket + UDP discovery server for one PTY session."""

    def __init__(
        self,
        session: "PtySession",
        port: int = DEFAULT_PORT,
        discovery_port: int = DEFAULT_DISCOVERY_PORT,
        bind: str = "0.0.0.0",
        pairing: bool = True,
    ):
        self.session = session
        self.requested_port = int(port)
        self.discovery_port = int(discovery_port)
        self.bind = bind or "0.0.0.0"
        self.pairing = bool(pairing)
        self.pairing_code = f"{secrets.randbelow(1_000_000):06d}"
        self.port = 0
        self._tokens: Set[str] = set()
        self._failures: List[float] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._httpd: Optional[_HydraHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None
        self._udp: Optional[socket.socket] = None
        self._udp_thread: Optional[threading.Thread] = None
        self._clients: Set[_WebSocketClient] = set()
        self._started = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._started:
            return
        last_error: Optional[Exception] = None
        httpd: Optional[_HydraHTTPServer] = None
        candidates = [0] if self.requested_port == 0 else list(range(self.requested_port, self.requested_port + 10))
        for candidate in candidates:
            try:
                httpd = _HydraHTTPServer((self.bind, candidate), _RemoteHandler, self)
                break
            except OSError as exc:
                last_error = exc
        if httpd is None:
            raise HydraError(f"Could not open a local remote port near {self.requested_port}: {last_error}")
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        self._http_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, name="hydra-remote-http", daemon=True)
        self._http_thread.start()
        try:
            self._start_discovery()
        except Exception:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
            raise
        self._started = True

    def _start_discovery(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self.bind, self.discovery_port))
        except OSError as exc:
            sock.close()
            raise HydraError(
                f"UDP discovery port {self.discovery_port} is not available: {exc}. "
                "Pass --discovery-port with a free port."
            ) from exc
        sock.settimeout(0.4)
        self._udp = sock
        self._udp_thread = threading.Thread(target=self._discovery_loop, name="hydra-remote-discovery", daemon=True)
        self._udp_thread.start()

    def _discovery_loop(self) -> None:
        while not self._stop.is_set():
            assert self._udp is not None
            try:
                data, address = self._udp.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data.strip().startswith(DISCOVERY_MAGIC):
                continue
            payload = self.discovery_payload(address[0])
            try:
                self._udp.sendto(json.dumps(payload).encode("utf-8"), address)
            except OSError:
                pass

    def discovery_payload(self, peer_ip: str) -> Dict[str, Any]:
        host = get_local_ip_for(peer_ip, self.bind)
        url = f"http://{host}:{self.port}"
        return {
            "service": "hydra-remote",
            "version": PROTOCOL_VERSION,
            "name": socket.gethostname(),
            "session": self.session.public_info(),
            "url": url,
            "urls": [url],
            "port": self.port,
            "discovery_port": self.discovery_port,
            "pairing": self.pairing,
            "capabilities": ["terminal", "transcript"],
            "transcript_version": 1,
        }

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            clients = list(self._clients)
            had_clients = bool(self._clients)
        for client in clients:
            client.close()
        if self._udp is not None:
            try:
                self._udp.close()
            except OSError:
                pass
            self._udp = None
        if self._udp_thread is not None:
            self._udp_thread.join(timeout=1.5)
            self._udp_thread = None
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            try:
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._http_thread is not None:
            self._http_thread.join(timeout=1.5)
            self._http_thread = None
        if had_clients:
            self.session.restore_local_size()
        self._started = False

    # -- pairing and auth --------------------------------------------------

    def token_valid(self, token: Any) -> bool:
        if not isinstance(token, str) or not token:
            return False
        with self._lock:
            if any(hmac.compare_digest(token, known) for known in self._tokens):
                return True
        return device_token_valid(token)

    def pair(self, code: Any, device: str = "Android") -> str:
        now = time.time()
        with self._lock:
            self._failures = [stamp for stamp in self._failures if now - stamp < PAIR_WINDOW_S]
            if len(self._failures) >= MAX_PAIR_FAILURES:
                raise PairingError("Too many incorrect pairing attempts. Wait a minute and try again.", 429)
            if self.pairing:
                cleaned = "".join(ch for ch in str(code or "") if ch.isdigit())
                if len(cleaned) != 6 or not hmac.compare_digest(cleaned, self.pairing_code):
                    self._failures.append(now)
                    raise PairingError("Invalid pairing code. Check the code shown in Hydra.", 403)
            token = secrets.token_urlsafe(24)
            self._tokens.add(token)
        if self.pairing:
            try:
                remember_device_token(token, device)
            except OSError:
                pass
        return token

    # -- info and clients --------------------------------------------------

    def local_urls(self) -> List[str]:
        hosts = all_local_ips()
        if self.bind not in ("0.0.0.0", "::", ""):
            hosts = [self.bind]
        return [f"http://{host}:{self.port}" for host in hosts]

    def info(self, include_code: bool = True) -> Dict[str, Any]:
        urls = self.local_urls()
        data: Dict[str, Any] = {
            "enabled": True,
            "port": self.port,
            "discovery_port": self.discovery_port,
            "urls": urls,
            "url": urls[0] if urls else f"http://127.0.0.1:{self.port}",
            "pairing": self.pairing,
            "protocol": PROTOCOL_VERSION,
            "session": self.session.public_info(),
        }
        if include_code and self.pairing:
            data["pairing_code"] = self.pairing_code
        return data

    def register_client(self, client: _WebSocketClient) -> None:
        with self._lock:
            self._clients.add(client)

    def unregister_client(self, client: _WebSocketClient) -> None:
        with self._lock:
            self._clients.discard(client)
            remaining = len(self._clients)
        if remaining == 0 and not self._stop.is_set():
            self.session.restore_local_size()


# ---------------------------------------------------------------------------
# PTY session host


class _ControlServer(threading.Thread):
    def __init__(self, path: str, handler):
        super().__init__(name="hydra-session-control", daemon=True)
        self.path = path
        self.handler = handler
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None

    def start(self) -> None:  # type: ignore[override]
        try:
            os.unlink(self.path)
        except OSError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        sock.listen(8)
        sock.settimeout(0.4)
        self._sock = sock
        super().start()

    def run(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(5.0)
                    chunks: List[bytes] = []
                    while True:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        if b"\n" in chunk:
                            break
                    raw = b"".join(chunks).split(b"\n", 1)[0].strip()
                    if not raw:
                        continue
                    request = json.loads(raw.decode("utf-8"))
                    response = self.handler(request if isinstance(request, dict) else {})
                except Exception as exc:
                    response = {"ok": False, "error": f"Invalid request: {exc}"}
                try:
                    conn.sendall(json.dumps(response).encode("utf-8") + b"\n")
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        try:
            os.unlink(self.path)
        except OSError:
            pass
        self.join(timeout=1.0)


class PtySession:
    """Run one interactive agent under a PTY and expose it to remote clients."""

    def __init__(
        self,
        cmd: List[str],
        env: Dict[str, str],
        cwd: Optional[str],
        agent: str,
        agent_label: str,
        session_id: Optional[str] = None,
        transcript: Optional[TranscriptRecorder] = None,
    ):
        self.cmd = list(cmd)
        self.env = dict(env)
        self.cwd = str(Path(cwd).expanduser().resolve()) if cwd else os.getcwd()
        self.agent = agent
        self.agent_label = agent_label
        self.transcript = transcript if transcript is not None else TranscriptRecorder()
        self.id = session_id or secrets.token_hex(4)
        self.socket_path = str(_socket_path(self.id))
        self.started_at = time.time()
        self.pid: Optional[int] = None
        self.master_fd: Optional[int] = None
        self.cols = 80
        self.rows = 24
        self._local_size = (80, 24)
        self._local_tty = False
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._buffer = bytearray()
        self._subscribers: Set[queue.Queue] = set()
        self._subscriber_closers: Dict[queue.Queue, Any] = {}
        self._control: Optional[_ControlServer] = None
        self.remote: Optional[RemoteServer] = None
        self._closed = False
        self._winch_pending = False

    # -- metadata ----------------------------------------------------------

    def public_info(self) -> Dict[str, Any]:
        project_name = Path(self.cwd).name or self.cwd
        return {
            "id": self.id,
            "agent": self.agent,
            "agent_label": self.agent_label,
            "project": self.cwd,
            "project_name": project_name,
            "started_at": self.started_at,
        }

    def _record(self) -> Dict[str, Any]:
        remote_info = None
        if self.remote is not None:
            info = self.remote.info(include_code=False)
            remote_info = {
                "enabled": True,
                "port": info["port"],
                "discovery_port": info["discovery_port"],
                "urls": info["urls"],
                "pairing": info["pairing"],
            }
        return {
            **self.public_info(),
            "pid": os.getpid(),
            "socket": self.socket_path,
            "remote": remote_info,
        }

    def _save_record(self) -> None:
        try:
            _write_json(sessions_dir() / f"{self.id}.json", self._record(), mode=0o600)
        except OSError:
            pass

    def _remove_record(self) -> None:
        try:
            (sessions_dir() / f"{self.id}.json").unlink()
        except OSError:
            pass

    # -- output/input ------------------------------------------------------

    def publish(self, data: bytes) -> None:
        if not data:
            return
        overflow: List[queue.Queue] = []
        with self._lock:
            self._buffer.extend(data)
            if len(self._buffer) > MAX_BUFFER_BYTES:
                del self._buffer[: len(self._buffer) - MAX_BUFFER_BYTES]
            for subscriber in list(self._subscribers):
                try:
                    subscriber.put_nowait(data)
                except queue.Full:
                    overflow.append(subscriber)
            closers = []
            for subscriber in overflow:
                self._subscribers.discard(subscriber)
                closer = self._subscriber_closers.pop(subscriber, None)
                if closer is not None:
                    closers.append(closer)
        for closer in closers:
            try:
                closer()
            except Exception:
                pass

    def subscribe(self, on_overflow: Optional[Any] = None) -> Tuple["queue.Queue[bytes]", bytes]:
        subscriber: "queue.Queue[bytes]" = queue.Queue(maxsize=2048)
        with self._lock:
            snapshot = bytes(self._buffer)
            self._subscribers.add(subscriber)
            if on_overflow is not None:
                self._subscriber_closers[subscriber] = on_overflow
        return subscriber, snapshot

    def unsubscribe(self, subscriber: "queue.Queue[bytes]") -> None:
        with self._lock:
            self._subscribers.discard(subscriber)
            self._subscriber_closers.pop(subscriber, None)

    def write_input(self, data: bytes) -> None:
        if not data or self.master_fd is None:
            return
        with self._io_lock:
            try:
                view = memoryview(data)
                while view:
                    written = os.write(self.master_fd, view)
                    if written <= 0:
                        break
                    view = view[written:]
            except OSError:
                pass

    def resize(self, cols: int, rows: int) -> None:
        cols = max(20, min(400, int(cols)))
        rows = max(5, min(200, int(rows)))
        if self.master_fd is None:
            self.cols, self.rows = cols, rows
            return
        with self._io_lock:
            try:
                fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                self.cols, self.rows = cols, rows
            except OSError:
                pass

    def restore_local_size(self) -> None:
        if self._local_tty:
            cols, rows = self._local_size
            self.resize(cols, rows)

    # -- control socket ----------------------------------------------------

    def _handle_control(self, request: Dict[str, Any]) -> Dict[str, Any]:
        action = request.get("action")
        try:
            if action == "status":
                return {
                    "ok": True,
                    "session": self.public_info(),
                    "remote": self.remote.info(include_code=True) if self.remote is not None else None,
                }
            if action == "enable_remote":
                port = request.get("port", DEFAULT_PORT)
                discovery_port = request.get("discovery_port", DEFAULT_DISCOVERY_PORT)
                bind = str(request.get("bind") or "0.0.0.0")
                pairing = bool(request.get("pairing", True))
                with self._lock:
                    if self.remote is not None:
                        return {"ok": True, "remote": self.remote.info(include_code=True)}
                    server = RemoteServer(
                        self,
                        port=int(port),
                        discovery_port=int(discovery_port),
                        bind=bind,
                        pairing=pairing,
                    )
                    server.start()
                    self.remote = server
                    self._save_record()
                    return {"ok": True, "remote": server.info(include_code=True)}
            if action == "disable_remote":
                self.stop_remote()
                return {"ok": True, "remote": None}
            raise HydraError(f"Unknown control action: {action}")
        except HydraError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": f"Remote error: {exc}"}

    def stop_remote(self) -> None:
        with self._lock:
            server = self.remote
            self.remote = None
        if server is not None:
            server.stop()
        self._save_record()

    # -- process lifecycle -------------------------------------------------

    @staticmethod
    def _exit_code(status: int) -> int:
        if os.WIFEXITED(status):
            return os.WEXITSTATUS(status)
        if os.WIFSIGNALED(status):
            return 128 + os.WTERMSIG(status)
        return 0

    def _poll_child(self) -> Optional[int]:
        if self.pid is None:
            return None
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            return 0
        if pid == 0:
            return None
        return self._exit_code(status)

    def _wait_child(self) -> int:
        if self.pid is None:
            return 0
        try:
            _, status = os.waitpid(self.pid, 0)
            return self._exit_code(status)
        except ChildProcessError:
            return 0

    def _apply_local_size(self) -> None:
        try:
            size = os.get_terminal_size(sys.stdout.fileno())
            cols, rows = size.columns, size.lines
        except OSError:
            cols, rows = 80, 24
        cols = max(20, cols)
        rows = max(5, rows)
        self._local_size = (cols, rows)
        self.resize(cols, rows)

    def _write_local(self, data: bytes) -> None:
        if not self._local_tty:
            return
        try:
            view = memoryview(data)
            fd = sys.stdout.fileno()
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    break
                view = view[written:]
        except OSError:
            return

    def run_local(self) -> int:
        """Fork the agent under a PTY, bridge the local terminal, and wait."""
        try:
            pid, master_fd = pty.fork()
        except OSError as exc:
            raise HydraError(f"Could not create a PTY session: {exc}") from exc
        if pid == 0:
            try:
                if self.cwd:
                    os.chdir(self.cwd)
                os.environ.clear()
                os.environ.update(self.env)
                os.execvpe(self.cmd[0], self.cmd, self.env)
            except BaseException as exc:
                try:
                    os.write(2, f"\r\nhydra: cannot launch {self.cmd[0]}: {exc}\r\n".encode("utf-8", "replace"))
                except Exception:
                    pass
                os._exit(127)
        self.pid = pid
        self.master_fd = master_fd
        self._local_tty = sys.stdin.isatty() and sys.stdout.isatty()
        old_termios = None
        old_winch = None
        stdin_fd: Optional[int] = None
        stdout_fd: Optional[int] = None
        if self._local_tty:
            stdin_fd = sys.stdin.fileno()
            stdout_fd = sys.stdout.fileno()
            try:
                old_termios = termios.tcgetattr(stdin_fd)
                tty.setraw(stdin_fd)
            except termios.error:
                old_termios = None
            self._apply_local_size()
            old_winch = signal.getsignal(signal.SIGWINCH)

            def on_winch(_signum, _frame):
                # Signal handlers run on the main thread between bytecodes; only
                # set a flag so the resize ioctl never runs inside the I/O lock.
                self._winch_pending = True

            signal.signal(signal.SIGWINCH, on_winch)
        self._control = _ControlServer(self.socket_path, self._handle_control)
        try:
            self._control.start()
        except OSError:
            self._control = None
        self._save_record()
        exit_code: Optional[int] = None
        stdin_open = self._local_tty
        try:
            while True:
                if self._winch_pending:
                    self._winch_pending = False
                    self._apply_local_size()
                watch = [self.master_fd]
                if stdin_open and stdin_fd is not None:
                    watch.append(stdin_fd)
                try:
                    ready, _, _ = select.select(watch, [], [], 0.12)
                except InterruptedError:
                    ready = []
                except KeyboardInterrupt:
                    self.write_input(b"\x03")
                    continue
                if stdin_fd is not None and stdin_fd in ready:
                    try:
                        data = os.read(stdin_fd, 65536)
                    except OSError:
                        data = b""
                    if data:
                        self.write_input(data)
                    else:
                        stdin_open = False
                if self.master_fd in ready:
                    try:
                        data = os.read(self.master_fd, 65536)
                    except OSError as exc:
                        if exc.errno == errno.EINTR:
                            continue
                        data = b""
                    if data:
                        self.publish(data)
                        self._write_local(data)
                    else:
                        if exit_code is None:
                            exit_code = self._wait_child()
                        break
                if exit_code is None:
                    polled = self._poll_child()
                    if polled is not None:
                        exit_code = polled
                elif not ready:
                    # The child is gone and the master has no more output.
                    break
        finally:
            self._closed = True
            self.stop_remote()
            if self._control is not None:
                self._control.stop()
                self._control = None
            self._remove_record()
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
            if old_winch is not None:
                try:
                    signal.signal(signal.SIGWINCH, old_winch)
                except Exception:
                    pass
            if old_termios is not None and stdin_fd is not None:
                try:
                    termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_termios)
                except termios.error:
                    pass
            if self.master_fd is not None:
                try:
                    os.close(self.master_fd)
                except OSError:
                    pass
                self.master_fd = None
        if exit_code is None:
            exit_code = self._wait_child()
        return exit_code

