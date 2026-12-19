#!/usr/bin/env python3
"""Self-contained Hydra demo.

Starts a local OpenAI-compatible mock model server, creates a throwaway Hydra
config, and runs the real CLI through discovery, testing, dry-run, the protocol
bridge, and doctor. No model weights, GPU, or network access are needed.

    python3 demo/demo.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from mock_openai import MockOpenAIServer  # noqa: E402

CYAN = "\033[38;5;51m"
VIOLET = "\033[38;5;141m"
DIM = "\033[2m"
RESET = "\033[0m"


def color(text: str, code: str) -> str:
    if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
        return text
    return code + text + RESET


def run(env, args, title=None):
    printable = "hydra " + " ".join(args)
    print()
    print(color("$ ", VIOLET) + color(printable, CYAN) + (color(f"   # {title}", DIM) if title else ""))
    result = subprocess.run([sys.executable, str(ROOT / "hydra"), *args], env=env, text=True, capture_output=True)
    if result.stdout:
        print(result.stdout.rstrip())
    if result.stderr:
        print(result.stderr.rstrip())
    if result.returncode != 0:
        print(f"[exit {result.returncode}]")
    return result


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hydra-demo-") as tmp:
        with MockOpenAIServer() as mock:
            env = os.environ.copy()
            env["HYDRA_HOME"] = tmp
            env["NO_COLOR"] = "1"
            print(color("Hydra demo — mock OpenAI server on " + mock.v1_url, VIOLET))
            print(color("Everything below is the real CLI with a throwaway config.", DIM))

            run(env, ["add", "demo", "--url", mock.v1_url], "detect the model and save the provider")
            run(env, ["models"], "auto-detected context window")
            run(env, ["test", "demo", "--tools"], "chat + tool-call probe")
            run(env, ["claude", "--dry-run"], "OpenAI-only provider: Claude Code gets a bridge")
            run(env, ["pi", "--dry-run"], "Pi connects natively with OpenAI Completions")

            script = (
                "import json,os,urllib.request\n"
                "url=os.environ['ANTHROPIC_BASE_URL']+'/v1/messages'\n"
                "body=json.dumps({'model':os.environ['HYDRA_MODEL'],'max_tokens':32,'messages':[{'role':'user','content':'hi'}]}).encode()\n"
                "req=urllib.request.Request(url,data=body,headers={'Content-Type':'application/json'},method='POST')\n"
                "print(json.loads(urllib.request.urlopen(req,timeout=10).read())['content'][0]['text'])\n"
            )
            run(env, ["run", "--", sys.executable, "-c", script], "any command gets both API env vars")
            run(env, ["providers"], "one config, any endpoint")
            run(env, ["doctor"], "one command to check the whole setup")
            print()
            print(color("Demo complete. Install Hydra and run `hydra init` to use your real models.", VIOLET))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
