"""Start the LiteLLM proxy for local development.

    .venv-litellm/Scripts/python deploy/florouter/run_litellm.py

LiteLLM does not read a .env file by itself, and it refuses to start without a
master key. This launcher loads .env from the current folder, checks the
installed LiteLLM version against the banned list (NFR-6), then starts the proxy
with deploy/florouter/litellm.config.yaml.

In production LiteLLM runs in its own container (see docker-compose.yml); this
script is only a convenience for a developer machine.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Mapping

HERE = Path(__file__).resolve().parent
BANNED_VERSIONS = {"1.82.7", "1.82.8"}
TESTED_VERSION = "1.108.8"


def missing_minicpm(config_text: str, env: Mapping[str, str]) -> list[str]:
    """The MiniCPM settings that are empty although its entry is switched on. LiteLLM would then
    send the user's text and image to api.openai.com instead."""
    active = [line for line in config_text.splitlines() if not line.lstrip().startswith("#")]
    return [name for name in ("MINICPM_BASE_URL", "MINICPM_API_KEY")
            if any(f"os.environ/{name}" in line for line in active) and not (env.get(name) or "").strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Start the LiteLLM proxy with .env loaded.")
    parser.add_argument("--port", default="4000")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--config", type=Path, default=HERE / "litellm.config.yaml")
    parser.add_argument("--env-file", type=Path, default=Path.cwd() / ".env")
    args = parser.parse_args()

    try:
        installed = version("litellm")
    except PackageNotFoundError:
        print(f'LiteLLM is not installed here. Run: pip install "litellm[proxy]=={TESTED_VERSION}"', file=sys.stderr)
        return 1
    if installed in BANNED_VERSIONS:
        print(f"LiteLLM {installed} is banned (NFR-6). Install a pinned, verified version.", file=sys.stderr)
        return 1
    if installed != TESTED_VERSION:
        print(f"note: LiteLLM {installed} is installed; FloRouter was tested against {TESTED_VERSION}.")

    if args.env_file.exists():
        from dotenv import load_dotenv  # ships with litellm[proxy]

        load_dotenv(args.env_file)
        print(f"loaded {args.env_file}")
    if not os.environ.get("LITELLM_MASTER_KEY"):
        print("LITELLM_MASTER_KEY is not set. Put it in .env; see deploy/florouter/.env.example.", file=sys.stderr)
        return 1
    missing = missing_minicpm(args.config.read_text(encoding="utf-8"), os.environ)
    if missing:
        print(f"MiniCPM is switched on in {args.config.name}, but not set: {', '.join(missing)}.", file=sys.stderr)
        return 1

    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")  # LiteLLM prints non-ASCII at startup
    exe = Path(sys.executable).parent / ("litellm.exe" if os.name == "nt" else "litellm")
    command = [str(exe), "--config", str(args.config), "--port", args.port, "--host", args.host]
    return subprocess.call(command, env=env)


if __name__ == "__main__":
    sys.exit(main())
