"""T8.3 (2026-12-18): model replacements for the existing routes (/process, /openAI, /transcribe).

OpenAI shuts down gpt-4o-mini on 2027-01-14 and gpt-4o-mini-transcribe on 2027-02-26
(deprecations page, checked 2026-12-18). The defaults move to gpt-6-luna and gpt-transcribe.
gpt-6-luna reasons by default, which does not go with `temperature`, so reasoning is
switched off, and the deprecated `max_tokens` becomes `max_completion_tokens`.

The OpenAI client is replaced by a recorder; keys are synthetic and nothing leaves the machine.

Run from the repository root:
    python -m unittest discover -s tests -p "test_openai_models.py"
"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from services import openai_service

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_KEY = "test-provider-key-redacted"


class RecordingClient:
    """Stands in for AsyncOpenAI: records each call and returns a fixed answer."""

    def __init__(self):
        self.chat_calls = []
        self.transcription_calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self._transcribe))

    async def _chat(self, **kwargs):
        self.chat_calls.append(kwargs)
        message = SimpleNamespace(content="Synthetic answer")
        return SimpleNamespace(choices=[SimpleNamespace(message=message)],
                               usage=SimpleNamespace(total_tokens=7, prompt_tokens=5, completion_tokens=2))

    async def _transcribe(self, **kwargs):
        self.transcription_calls.append(kwargs)
        return SimpleNamespace(text="synthetic transcript")


def make_service():
    with mock.patch.dict(os.environ, {"OPENAI_API_KEY": SYNTHETIC_KEY}):
        service = openai_service.UltraFastOpenAIService()
    client = RecordingClient()
    service._client = client
    return service, client


class DefaultModelTests(unittest.TestCase):
    def test_defaults_without_any_setting(self):
        """Import the module in a clean process, so settings in this shell cannot hide a wrong default."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("OPENAI_")}
        code = (
            "import json, services.openai_service as s; "
            "print(json.dumps([s.DEFAULT_MODEL, s.DEFAULT_TRANSCRIBE_MODEL, s.MAX_TOKENS, s.TEMPERATURE, s.REASONING_EFFORT]))"
        )
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["gpt-6-luna", "gpt-transcribe", 256, 0.4, "none"])

    def test_retired_models_are_not_defaults(self):
        source = (ROOT / "services" / "openai_service.py").read_text(encoding="utf-8")
        for retired in ('"gpt-4o-mini"', '"gpt-4o-mini-transcribe"'):
            self.assertNotIn(retired, source)


class ChatRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_request_settings(self):
        service, client = make_service()
        answer, tokens = await service.generate_response("Hello there")
        self.assertEqual((answer, tokens), ("Synthetic answer", openai_service.TokenUsage(7, 5, 2)))
        self.assertEqual(len(client.chat_calls), 1)
        call = client.chat_calls[0]
        self.assertEqual(call["model"], openai_service.DEFAULT_MODEL)
        self.assertEqual(call["max_completion_tokens"], openai_service.MAX_TOKENS)
        self.assertEqual(call["temperature"], openai_service.TEMPERATURE)
        self.assertEqual(call["reasoning_effort"], "none")
        self.assertNotIn("max_tokens", call)

    async def test_empty_reasoning_setting_is_left_out(self):
        service, client = make_service()
        with mock.patch.object(openai_service, "REASONING_EFFORT", ""):
            await service.generate_response("Another question")
        self.assertNotIn("reasoning_effort", client.chat_calls[0])
        self.assertIn("max_completion_tokens", client.chat_calls[0])

    def test_chat_limits(self):
        self.assertEqual(openai_service.chat_limits(256, 0.4, "none"),
                         {"max_completion_tokens": 256, "temperature": 0.4, "reasoning_effort": "none"})
        self.assertEqual(openai_service.chat_limits(8, 0, ""), {"max_completion_tokens": 8, "temperature": 0})


class TranscriptionRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_transcription_model(self):
        service, client = make_service()
        env = {k: v for k, v in os.environ.items() if k != "OPENAI_TRANSCRIBE_MODEL"}
        with mock.patch.dict(os.environ, env, clear=True):
            text = await service.transcribe_audio(b"RIFF-synthetic-audio")
        self.assertEqual(text, "synthetic transcript")
        self.assertEqual(client.transcription_calls[0]["model"], "gpt-transcribe")

    async def test_transcription_model_setting_still_wins(self):
        service, client = make_service()
        with mock.patch.dict(os.environ, {"OPENAI_TRANSCRIBE_MODEL": "synthetic-transcribe-model"}):
            await service.transcribe_audio(b"RIFF-synthetic-audio")
        self.assertEqual(client.transcription_calls[0]["model"], "synthetic-transcribe-model")


if __name__ == "__main__":
    unittest.main()
