"""The MiniCPM route exists only when MINICPM_ENABLED is "true".

A push to main is deployed at once, so the route must stay closed until somebody opens it on
purpose. Each case starts the real app in a fresh process. Offline, no key.

Run from the repository root:
    python -m unittest discover -s tests -p "test_minicpm_switch.py"
"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import asyncio, json, httpx, main
KEY = "test-service-key-redacted-0123456789abcdef"
async def ask(headers):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://service.test") as client:
        r = await client.post("/minicpm/invoke", json={"text": "Hi"}, headers=headers)
        return [r.status_code, r.json()]
print(json.dumps([asyncio.run(ask({})), asyncio.run(ask({"authorization": f"Bearer {KEY}"}))]))
"""


def probe(value):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MINICPM_", "FLOROUTER_"))}
    # Set, not removed: main.py loads a local .env, which never replaces a value that is there.
    env |= {"MULTIMODAL_API_KEY": "test-service-key-redacted-0123456789abcdef", "MINICPM_ENABLED": value,
            "FLOROUTER_BASE_URL": "", "FLOROUTER_APP_KEY": "", "PYTHONPATH": str(ROOT)}
    done = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.splitlines()[-1])


class SwitchTests(unittest.TestCase):
    def test_off_unless_it_says_true(self):
        for value in ("", "false", "1"):
            with self.subTest(value=value):
                without_key, with_key = probe(value)
                self.assertEqual(without_key[0], 401)
                self.assertEqual(with_key[0], 404)

    def test_on_it_is_behind_the_service_key_and_needs_its_settings(self):
        without_key, with_key = probe("true")
        self.assertEqual(without_key[0], 401)
        self.assertEqual(with_key, [503, {"error_code": "minicpm_not_configured"}])


if __name__ == "__main__":
    unittest.main()
