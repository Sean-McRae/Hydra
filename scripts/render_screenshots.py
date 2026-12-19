#!/usr/bin/env python3
"""Render Hydra's documentation screenshots and social preview.

Uses the real CLI with a throwaway HYDRA_HOME. Captures live output from a
Crucible endpoint on http://127.0.0.1:8731 when it is reachable; otherwise it
falls back to the bundled mock OpenAI server so the images can always be
rebuilt offline.

Needs headless Chromium or Google Chrome on PATH. Writes PNGs into:

    docs/assets/screenshots/terminal-quickstart.png
    docs/assets/screenshots/terminal-doctor.png
    docs/assets/screenshots/site-home.png
    docs/assets/social-preview.png
    assets/brand/hydra-social.png

Run from anywhere:

    python3 scripts/render_screenshots.py
"""
from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCREENSHOT_DIR = ROOT / "docs" / "assets" / "screenshots"
LIVE_URL = "http://127.0.0.1:8731"


def find_chrome() -> str:
    candidates = [
        os.environ.get("CHROME_BIN", ""),
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/google-chrome",
    ]
    for candidate in candidates:
        if candidate:
            found = shutil.which(candidate) or (candidate if Path(candidate).is_file() else None)
            if found:
                return found
    raise SystemExit("error: Chromium or Google Chrome was not found; set CHROME_BIN")


def live_available() -> bool:
    try:
        with urllib.request.urlopen(LIVE_URL.rstrip("/") + "/v1/models", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def cargo(args, env):
    result = subprocess.run(
        [sys.executable, str(ROOT / "hydra"), *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=180,
    )
    output = (result.stdout or "").rstrip()
    if result.stderr and result.stderr.strip():
        output = (output + "\n" + result.stderr.rstrip()).strip()
    return output


def colorize(line: str) -> str:
    """Turn one plain CLI output line into terminal-styled HTML."""
    raw = html.escape(line)
    if raw.startswith("$ "):
        body = raw[2:]
        return '<span class="ps">$</span> <span class="cmd">' + body + "</span>"
    raw = re.sub(r"(&#x2713;|✓)", '<span class="ok">✓</span>', raw)
    raw = re.sub(r"(&#x2717;|✗)", '<span class="err">✗</span>', raw)
    raw = raw.replace("·", '<span class="mag">·</span>')
    raw = raw.replace("→", '<span class="inf">→</span>')
    raw = raw.replace("! ", '<span class="warn">! </span>')
    return raw


def terminal_html(title: str, lines: list[str]) -> str:
    rendered = "\n".join(colorize(line) for line in lines)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; background: #070b14; }}
  body {{
    padding: 28px;
    background:
      radial-gradient(700px 380px at 12% 0%, rgba(53,231,255,.16), transparent 62%),
      radial-gradient(620px 380px at 92% 100%, rgba(124,92,255,.22), transparent 64%),
      #070b14;
    font-family: "DejaVu Sans Mono", "Fira Code", "Liberation Mono", monospace;
  }}
  .win {{
    border-radius: 18px;
    border: 1px solid #22325c;
    background: linear-gradient(180deg, #0c1428, #080e1d);
    overflow: hidden;
    box-shadow: 0 24px 70px -30px rgba(53,231,255,.35);
  }}
  .bar {{
    height: 46px;
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 0 18px;
    background: rgba(9,15,29,.9);
    border-bottom: 1px solid rgba(122,162,255,.14);
  }}
  .bar i {{ width: 11px; height: 11px; border-radius: 50%; display: block; }}
  .bar i:nth-child(1) {{ background: #ff5f57; }}
  .bar i:nth-child(2) {{ background: #febc2e; }}
  .bar i:nth-child(3) {{ background: #28c840; }}
  .bar span {{ color: #7f96b8; font-size: 12.5px; margin-left: 8px; }}
  .screen {{
    padding: 22px 26px 24px;
    color: #c8d9f0;
    font-size: 13.5px;
    line-height: 22px;
    white-space: pre-wrap;
    word-break: break-word;
    overflow-wrap: anywhere;
  }}
  .ps {{ color: #b69cff; }}
  .cmd {{ color: #e6f1ff; font-weight: 700; }}
  .ok {{ color: #34d399; }}
  .err {{ color: #fb7185; }}
  .warn {{ color: #fde68a; }}
  .inf {{ color: #35e7ff; }}
  .mag {{ color: #b69cff; }}
</style>
</head>
<body>
  <div class="win">
    <div class="bar"><i></i><i></i><i></i><span>{html.escape(title)}</span></div>
    <div class="screen">{rendered}</div>
  </div>
</body>
</html>
"""


def capture(chrome: str, url: str, out: Path, width: int, height: int, work: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    profile = work / ("chrome-" + out.stem)
    cmd = [
        chrome,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--force-device-scale-factor=1",
        f"--user-data-dir={profile}",
        f"--window-size={width},{height}",
        "--virtual-time-budget=1500",
        f"--screenshot={out}",
        url,
    ]
    result = subprocess.run(cmd, text=True, capture_output=True, timeout=120)
    if result.returncode != 0 or not out.is_file():
        sys.stderr.write(result.stderr[-2000:] + "\n")
        raise SystemExit(f"error: screenshot failed for {out}")


def main() -> int:
    chrome = find_chrome()
    live = live_available()
    provider = "crucible" if live else "demo"
    endpoint = LIVE_URL if live else ""

    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hydra-shots-") as tmp:
        work = Path(tmp)
        home = work / "hydra-home"
        home.mkdir()
        env = os.environ.copy()
        env["HYDRA_HOME"] = str(home)
        env["NO_COLOR"] = "1"
        env.setdefault("PATH", os.environ.get("PATH", ""))

        mock = None
        try:
            if not live:
                sys.path.insert(0, str(ROOT / "tests"))
                from mock_openai import MockOpenAIServer  # noqa: E402

                mock = MockOpenAIServer()
                mock.__enter__()
                endpoint = mock.v1_url
                print(f"Live Crucible not reachable; using mock server at {endpoint}")

            discover_args = ["discover"] if live else ["discover", "--url", endpoint]
            quick_steps = [
                discover_args,
                ["add", provider, "--url", endpoint],
                ["test", provider, "--tools"],
                ["claude", "--dry-run"],
            ]

            quick_lines: list[str] = []
            for index, args in enumerate(quick_steps):
                quick_lines.append("$ hydra " + " ".join(args))
                output = cargo(args, env)
                if output:
                    quick_lines.extend(output.splitlines())
                if index < len(quick_steps) - 1:
                    quick_lines.append("")

            doctor_lines = ["$ hydra doctor"]
            doctor_output = cargo(["doctor"], env)
            doctor_lines.extend(doctor_output.splitlines())

            quick_html = work / "quickstart.html"
            quick_html.write_text(terminal_html("hydra — discover, test, dry-run", quick_lines), encoding="utf-8")
            quick_height = 56 + 46 + 46 + max(1, len(quick_lines)) * 22 + 16
            capture(chrome, quick_html.as_uri(), SCREENSHOT_DIR / "terminal-quickstart.png", 1280, quick_height, work)

            doctor_html = work / "doctor.html"
            doctor_html.write_text(terminal_html("hydra — doctor", doctor_lines), encoding="utf-8")
            doctor_height = 56 + 46 + 46 + max(1, len(doctor_lines)) * 22 + 16
            capture(chrome, doctor_html.as_uri(), SCREENSHOT_DIR / "terminal-doctor.png", 1280, doctor_height, work)

            site = ROOT / "docs" / "index.html"
            capture(chrome, site.as_uri(), SCREENSHOT_DIR / "site-home.png", 1440, 1080, work)

            social_svg = ROOT / "assets" / "brand" / "hydra-social.svg"
            capture(chrome, social_svg.as_uri(), ROOT / "docs" / "assets" / "social-preview.png", 1280, 640, work)
            capture(chrome, social_svg.as_uri(), ROOT / "assets" / "brand" / "hydra-social.png", 1280, 640, work)
        finally:
            if mock is not None:
                mock.__exit__(None, None, None)

    outputs = [
        SCREENSHOT_DIR / "terminal-quickstart.png",
        SCREENSHOT_DIR / "terminal-doctor.png",
        SCREENSHOT_DIR / "site-home.png",
        ROOT / "docs" / "assets" / "social-preview.png",
        ROOT / "assets" / "brand" / "hydra-social.png",
    ]
    for path in outputs:
        print(f"wrote {path.relative_to(ROOT)} ({path.stat().st_size // 1024} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
