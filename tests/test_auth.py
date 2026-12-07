
import asyncio

import httpx
import pytest

from main import app


def make_request(method, path, headers=None):
    async def send():
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test"
        ) as client:
            return await client.request(
                method,
                path,
                headers=headers
            )

    return asyncio.run(send())


def test_health_is_public(monkeypatch):
    monkeypatch.delenv("MULTIMODAL_API_KEY", raising=False)

    response = make_request("GET", "/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}


@pytest.mark.parametrize("path", ["/process", "/openAI"])
def test_missing_api_key_is_rejected(monkeypatch, path):
    monkeypatch.setenv("MULTIMODAL_API_KEY", "test-secret-key")

    response = make_request("POST", path)

    assert response.status_code == 401


@pytest.mark.parametrize("path", ["/process", "/openAI"])
def test_incorrect_api_key_is_rejected(monkeypatch, path):
    monkeypatch.setenv("MULTIMODAL_API_KEY", "test-secret-key")

    response = make_request(
        "POST",
        path,
        headers={"X-API-Key": "wrong-key"}
    )

    assert response.status_code == 401


@pytest.mark.parametrize("path", ["/process", "/openAI"])
def test_correct_api_key_passes_authentication(monkeypatch, path):
    monkeypatch.setenv("MULTIMODAL_API_KEY", "test-secret-key")

    response = make_request(
        "POST",
        path,
        headers={"X-API-Key": "test-secret-key"}
    )

    # The endpoint rejects the empty form with 422,
    # proving authentication passed and route validation ran.
    assert response.status_code == 422

@pytest.mark.parametrize("path", ["/process", "/openAI"])
def test_missing_server_api_key_returns_503(monkeypatch, path):
    monkeypatch.delenv("MULTIMODAL_API_KEY", raising=False)

    response = make_request("POST", path)

    assert response.status_code == 503