"""Pictures on /process (2026-12-31): `image_files` reach the chat model with the question.

The OpenAI client is replaced by a recorder; keys and pictures are synthetic and nothing
leaves the machine.

Run from the repository root:
    python -m unittest discover -s tests -p "test_process_images.py"
"""

import base64
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx

import main
from api import process as process_route
from services import openai_service

KEY = "test-service-key-redacted-0123456789abcdef"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-png"
PICTURES = {
    "image/png": PNG,
    "image/jpeg": b"\xff\xd8\xff\xe0" + b"synthetic-jpeg",
    "image/gif": b"GIF89a" + b"synthetic-gif",
    "image/webp": b"RIFF\x10\x00\x00\x00WEBP" + b"synthetic-webp",
}


class ImageRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.create = mock.AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="A synthetic cat"))],
            usage=SimpleNamespace(total_tokens=1300, prompt_tokens=1290, completion_tokens=10)))
        self.transcribe = mock.AsyncMock(return_value=SimpleNamespace(text="what is on the left"))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "test-provider-key-redacted"}):
            service = openai_service.UltraFastOpenAIService()
        service._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)),
            audio=SimpleNamespace(transcriptions=SimpleNamespace(create=self.transcribe)))
        self.service = service
        for patcher in (mock.patch.dict(os.environ, {"MULTIMODAL_API_KEY": KEY}),
                        mock.patch.object(process_route, "get_ultra_fast_service", return_value=service)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def post(self, text=None, *pictures, audio=None, key=KEY):
        files = [("image_files", ("picture", picture, "application/octet-stream")) for picture in pictures]
        if audio is not None:
            files.append(("audio_file", ("a.wav", audio, "audio/wav")))
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://service.test") as client:
            return await client.post("/process", headers={"Authorization": f"Bearer {key}"},
                                     data={"text_input": text} if text else {}, files=files or None)

    def sent_content(self):
        return self.create.await_args.kwargs["messages"][-1]["content"]

    async def test_every_supported_type_reaches_the_model_unchanged(self):
        for media_type, picture in PICTURES.items():
            with self.subTest(media_type=media_type):
                response = await self.post("What is this?", picture)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {
                    "result": "A synthetic cat", "model": openai_service.DEFAULT_MODEL, "file_type": "image",
                    "total_tokens": 1300, "prompt_tokens": 1290, "completion_tokens": 10})
                url = f"data:{media_type};base64,{base64.b64encode(picture).decode()}"
                self.assertEqual(self.sent_content(), [
                    {"type": "text", "text": "What is this?"},
                    {"type": "image_url", "image_url": {"url": url, "detail": "high"}}])

    async def test_a_picture_without_a_question_is_described(self):
        self.assertEqual((await self.post(None, PNG)).status_code, 200)
        self.assertEqual(self.sent_content()[0], {"type": "text", "text": "Describe this picture."})
        self.assertEqual((await self.post(None, PNG, PNG)).status_code, 200)
        self.assertEqual(self.sent_content()[0], {"type": "text", "text": "Describe these pictures."})

    async def test_several_pictures_arrive_in_order_and_labelled(self):
        pictures = list(PICTURES.values())
        response = await self.post("Compare them", *pictures)
        self.assertEqual((response.status_code, response.json()["file_type"]), (200, "image"), response.text)
        text, *rest = self.sent_content()
        self.assertEqual(text, {"type": "text", "text": "Compare them"})
        self.assertEqual([part["text"] for part in rest[::2]], [f"Picture {n}:" for n in range(1, 5)])
        sent = [base64.b64decode(part["image_url"]["url"].split(",")[1]) for part in rest[1::2]]
        self.assertEqual(sent, pictures)

    async def test_at_most_20_pictures(self):
        self.assertEqual((await self.post("Hi", *[PNG] * 20)).status_code, 200)
        self.assertEqual(sum(part["type"] == "image_url" for part in self.sent_content()), 20)
        self.create.reset_mock()
        response = await self.post("Hi", *[PNG] * 21)
        self.assertEqual((response.status_code, response.json()["detail"]), (413, "Send at most 20 pictures."))
        self.create.assert_not_awaited()

    async def test_total_size_limit(self):
        self.assertEqual(process_route.MAX_IMAGES_TOTAL_BYTES, 20_000_000)
        with mock.patch.object(process_route, "MAX_IMAGES_TOTAL_BYTES", 2 * len(PNG)):
            self.assertEqual((await self.post("Hi", PNG, PNG)).status_code, 200)
            self.create.reset_mock()
            response = await self.post("Hi", PNG, PNG + b"x")
        self.assertEqual((response.status_code, response.json()["detail"]),
                         (413, "The pictures must be 20 MB or smaller in total."))
        self.create.assert_not_awaited()

    async def test_one_bad_picture_refuses_the_whole_request(self):
        self.assertEqual((await self.post("Hi", PNG, b"%PDF-1.7", PNG)).status_code, 415)
        self.create.assert_not_awaited()

    async def test_a_picture_with_a_spoken_question(self):
        response = await self.post(None, PNG, audio=b"RIFF-synthetic-audio")
        self.assertEqual((response.status_code, response.json()["file_type"]), (200, "image"), response.text)
        text, picture = self.sent_content()
        self.assertIn("what is on the left", text["text"])
        self.assertEqual(picture["type"], "image_url")

    async def test_picture_answers_never_use_or_fill_the_cache(self):
        """The cache knows only the text, so two pictures with one question would share an answer."""
        await self.post("What is this?", PNG)
        await self.post("What is this?", PICTURES["image/jpeg"])
        self.assertEqual(self.create.await_count, 2)
        self.assertEqual(self.service._cache, {})
        await self.post("What is this?")          # text only: a new call, now cached
        self.assertEqual(self.sent_content(), "What is this?")
        await self.post("What is this?", PNG)     # must not get the text-only answer
        self.assertEqual(self.create.await_count, 4)

    async def test_other_files_are_refused_before_any_call(self):
        for name, data in (("empty", b""), ("text", b"hello"), ("svg", b"<svg xmlns='x'/>"), ("pdf", b"%PDF-1.7"),
                           ("wav", b"RIFF\x10\x00\x00\x00WAVEfmt "), ("bmp", b"BM synthetic")):
            with self.subTest(name=name):
                response = await self.post("What is this?", data)
                self.assertEqual(response.status_code, 415, response.text)
                self.assertEqual(response.json()["detail"], "Each picture must be a PNG, JPEG, WEBP or GIF file.")
        self.create.assert_not_awaited()
        self.transcribe.assert_not_awaited()

    async def test_size_limit(self):
        self.assertEqual(process_route.MAX_IMAGE_BYTES, 10_000_000)
        with mock.patch.object(process_route, "MAX_IMAGE_BYTES", len(PNG)):
            self.assertEqual((await self.post("Hi", PNG)).status_code, 200)
            self.create.reset_mock()
            response = await self.post("Hi", PNG + b"x")
        self.assertEqual((response.status_code, response.json()["detail"]), (413, "Each picture must be 10 MB or smaller."))
        self.create.assert_not_awaited()

    async def test_a_failed_picture_call_leaks_nothing_and_keeps_the_known_error_text(self):
        self.create.side_effect = RuntimeError("synthetic-provider-detail")
        with self.assertLogs(level="WARNING") as captured:
            response = await self.post("What is this?", PNG)
        self.assertTrue(response.json()["result"].startswith("Perception system temporarily unavailable."))
        encoded = base64.b64encode(PNG).decode()
        for text in (response.text, "\n".join(captured.output)):
            self.assertNotIn(encoded, text)
            self.assertNotIn("synthetic-provider-detail", text)

    async def test_the_service_key_is_still_required(self):
        self.assertEqual((await self.post("Hi", PNG, key="wrong")).status_code, 401)
        self.create.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
