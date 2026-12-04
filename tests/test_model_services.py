import io
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from starlette.datastructures import Headers, UploadFile
from fastapi.testclient import TestClient

from api.process import process_data
from api.speech import transcribe_audio
from main import app
from services.minicpm_service import MiniCPMService
from services.whisper_service import WhisperService


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class FakeAsyncClient:
    def __init__(self, response_data):
        self.response_data = response_data
        self.request = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def post(self, url, *, files=None, json=None):
        self.request = {"url": url, "files": files, "json": json}
        return FakeResponse(self.response_data)


class ModelServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_whisper_client_posts_uploaded_audio(self):
        client = FakeAsyncClient({"transcript": "  hello  ", "model": "small"})
        service = WhisperService()
        service._base_url = "http://gpu.test"

        with patch("services.whisper_service.httpx.AsyncClient", return_value=client):
            transcript, model = await service.transcribe_audio(b"wav-data", "speech.wav")

        self.assertEqual((transcript, model), ("hello", "small"))
        self.assertEqual(client.request["url"], "http://gpu.test/v1/transcribe")
        self.assertEqual(
            client.request["files"]["audio_file"],
            ("speech.wav", b"wav-data", "application/octet-stream"),
        )

    async def test_minicpm_client_posts_prompt_and_image(self):
        client = FakeAsyncClient(
            {
                "output": "  A red car.  ",
                "model": "openbmb/MiniCPM-V-4.6",
                "usage": {"total_tokens": 23},
            }
        )
        service = MiniCPMService()
        service._base_url = "http://gpu.test"

        with patch("services.minicpm_service.httpx.AsyncClient", return_value=client):
            result = await service.generate_response(
                "Describe it",
                image_bytes=b"image-data",
                image_content_type="image/jpeg",
            )

        self.assertEqual(result, ("A red car.", "openbmb/MiniCPM-V-4.6", 23))
        self.assertEqual(client.request["url"], "http://gpu.test/v1/generate")
        self.assertEqual(client.request["json"]["prompt"], "Describe it")
        self.assertTrue(client.request["json"]["image"].startswith("data:image/jpeg;base64,"))

    async def test_process_transcribes_audio_and_routes_image_to_minicpm(self):
        whisper = AsyncMock()
        whisper.transcribe_audio.return_value = ("turn left", "small")
        minicpm = AsyncMock()
        minicpm.generate_response.return_value = ("The image shows a road.", "MiniCPM-V-4.6", 19)
        audio_file = UploadFile(
            file=io.BytesIO(b"audio-data"),
            filename="speech.wav",
            headers=Headers({"content-type": "audio/wav"}),
        )
        image_file = UploadFile(
            file=io.BytesIO(b"image-data"),
            filename="road.jpg",
            headers=Headers({"content-type": "image/jpeg"}),
        )

        with (
            patch("api.process.get_whisper_service", return_value=whisper),
            patch("api.process.get_minicpm_service", return_value=minicpm),
        ):
            result = await process_data("What is here?", audio_file, image_file)

        self.assertEqual(result.result, "The image shows a road.")
        self.assertEqual(result.model, "MiniCPM-V-4.6")
        self.assertEqual(result.file_type, "image")
        self.assertEqual(
            minicpm.generate_response.call_args.kwargs["prompt"],
            "What is here?\n\nAudio transcript:\nturn left",
        )
        self.assertEqual(
            minicpm.generate_response.call_args.kwargs["image_bytes"],
            b"image-data",
        )

    async def test_process_rejects_empty_request(self):
        with self.assertRaises(HTTPException) as error:
            await process_data(None, None, None)

        self.assertEqual(error.exception.status_code, 422)

    async def test_transcribe_endpoint_returns_model_and_transcript(self):
        whisper = AsyncMock()
        whisper.transcribe_audio.return_value = ("hello", "small")
        audio_file = UploadFile(file=io.BytesIO(b"audio-data"), filename="speech.wav")

        with patch("api.speech.get_whisper_service", return_value=whisper):
            result = await transcribe_audio(audio_file)

        self.assertEqual(result.transcript, "hello")
        self.assertEqual(result.model, "small")

    def test_process_http_request_flows_through_both_model_services(self):
        requests = []

        def gpu_handler(request):
            requests.append(request)
            if request.url.path == "/v1/transcribe":
                self.assertIn(b"audio-bytes", request.content)
                return httpx.Response(
                    200,
                    json={"transcript": "turn left", "model": "small"},
                )
            if request.url.path == "/v1/generate":
                payload = json.loads(request.content)
                self.assertEqual(
                    payload["prompt"],
                    "What is in this image?\n\nAudio transcript:\nturn left",
                )
                self.assertTrue(payload["image"].startswith("data:image/jpeg;base64,"))
                return httpx.Response(
                    200,
                    json={
                        "output": "A road is visible.",
                        "model": "openbmb/MiniCPM-V-4.6",
                    },
                )
            return httpx.Response(404)

        real_async_client = httpx.AsyncClient

        def model_api_client(*args, **kwargs):
            return real_async_client(
                transport=httpx.MockTransport(gpu_handler),
                timeout=kwargs.get("timeout"),
            )

        whisper_service = WhisperService()
        whisper_service._base_url = "http://gpu.test"
        minicpm_service = MiniCPMService()
        minicpm_service._base_url = "http://gpu.test"

        with (
            patch("api.process.get_whisper_service", return_value=whisper_service),
            patch("api.process.get_minicpm_service", return_value=minicpm_service),
            patch("httpx.AsyncClient", side_effect=model_api_client),
            TestClient(app) as client,
        ):
            response = client.post(
                "/process",
                data={"text_input": "What is in this image?"},
                files={
                    "audio_file": ("question.wav", b"audio-bytes", "audio/wav"),
                    "image_file": ("scene.jpg", b"image-bytes", "image/jpeg"),
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "result": "A road is visible.",
                "model": "openbmb/MiniCPM-V-4.6",
                "file_type": "image",
            },
        )
        self.assertEqual(
            [request.url.path for request in requests],
            ["/v1/transcribe", "/v1/generate"],
        )


if __name__ == "__main__":
    unittest.main()
