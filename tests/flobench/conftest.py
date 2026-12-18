"""FloBench tests. No test calls a real provider: model calls go to an httpx mock
transport or to a small fake OpenAI-style server in this folder, started in a thread."""
from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FIXTURE_ITEMS = FIXTURES / "items"


@pytest.fixture
def fixture_items():
    from flobench.items import load_items

    res = load_items(items_dir=FIXTURE_ITEMS)
    assert not res.problems, [str(p) for p in res.problems]
    return [li.item for li in res.items]


@pytest.fixture
def settings():
    from flobench.config import Settings

    return Settings(
        litellm_base_url="http://proxy.test",
        api_key_env="FLOBENCH_TEST_KEY_UNSET",
        judge_model="judge/model-j",
        retries=2,
        retry_backoff_s=0.0,
        request_timeout_s=10,
    )


@pytest.fixture(scope="session")
def fake_llm_server():
    """A self-contained fake OpenAI-style server (tests/flobench/fake_llm_server.py) on a free
    127.0.0.1 port, running in a thread; yields the server (its URL is `.base_url`)."""
    from .fake_llm_server import FakeLLMServer

    server = FakeLLMServer().start()
    try:
        if httpx.get(server.base_url + "/health", timeout=5).status_code != 200:
            raise RuntimeError("fake LLM server did not start")
        yield server
    finally:
        server.stop()
