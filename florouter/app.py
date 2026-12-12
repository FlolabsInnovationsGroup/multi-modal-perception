"""Application factory and shared state for the FloRouter service."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Coroutine, Optional

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse

from . import __version__
from .alerts import Alerts
from .classifier import Classifier
from .config import ConfigStore
from .decision_log import DecisionLog
from .engine import RoutingEngine
from .pins import PinStore
from .score_table import ScoreTableStore
from .settings import Settings
from .shadow import ShadowSampler
from .signals import SignalRunner
from .upstream import Upstream

logger = logging.getLogger(__name__)

UI_PAGE = Path(__file__).parent / "ui" / "index.html"


class AppState:
    """Everything a request needs. Built once per process."""

    def __init__(self, settings: Settings, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.settings = settings
        timeout = httpx.Timeout(connect=5.0, read=settings.upstream_timeout_s, write=30.0, pool=5.0)
        self.client = httpx.AsyncClient(transport=transport, timeout=timeout)
        self.alerts = Alerts(self.client, settings.alert_webhook_url)
        self.config_store = ConfigStore(
            settings.config_dir,
            settings.config_check_seconds,
            on_error=lambda msg: self.alerts.fire("config_invalid", msg, repeat_after_seconds=300),
            classifier_overrides=settings.classifier_overrides,
        )
        self.scores = ScoreTableStore(
            self.score_source,
            settings.data_dir / "score_table.cache.json",
            self.client,
            on_error=lambda msg: self.alerts.fire("score_table_unreadable", msg, repeat_after_seconds=300),
        )
        self.decision_log = DecisionLog(settings.data_dir / "decision_log.jsonl", self.alerts)
        self.shadow = ShadowSampler(settings.data_dir / "shadow_samples.jsonl")
        self.pins = PinStore()
        self.engine = RoutingEngine(
            self.pins, Classifier(self.client, settings), SignalRunner(self.client, settings)
        )
        self.upstream = Upstream(self.client, settings)
        self.litellm_version: Optional[str] = None  # last version LiteLLM reported
        self._tasks: set[asyncio.Task] = set()
        self._maintenance: Optional[asyncio.Task] = None

    def score_source(self) -> str:
        """Where the score table lives: the env override, else the policy file."""
        if self.settings.score_table_source:
            return self.settings.score_table_source
        source = self.config_store.get().policy.score_table.source
        if source.startswith(("http://", "https://")) or Path(source).is_absolute():
            return source
        return str((self.settings.config_dir / source).resolve())

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> "asyncio.Task[Any]":
        """Run a coroutine in the background, keeping a reference until it ends."""
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def note_litellm_version(self, version: Optional[str]) -> None:
        """Record the version LiteLLM reports on its responses; alert on a banned one (NFR-6)."""
        if not version:
            return
        self.litellm_version = version
        if version in self.config_store.get().policy.litellm.banned_versions:
            self.alerts.fire(
                "litellm_banned_version",
                f"the LiteLLM proxy runs banned version {version}",
                repeat_after_seconds=300,
                version=version,
            )

    async def litellm_status(self) -> dict[str, Any]:
        reachable, version = await self.upstream.readiness()
        self.note_litellm_version(version)
        version = self.litellm_version
        banned = version in self.config_store.get().policy.litellm.banned_versions if version else False
        return {"reachable": reachable, "version": version, "banned": banned}

    async def _check_litellm(self) -> None:
        status = await self.litellm_status()
        if not status["reachable"]:
            logger.warning("LiteLLM proxy not reachable at %s", self.settings.litellm_base_url)

    async def _maintain(self) -> None:
        """Refresh the score table on its timer and purge old shadow samples daily."""
        last_purge = 0.0
        while True:
            try:
                policy = self.config_store.get().policy
                if time.time() - last_purge > 86_400:
                    last_purge = time.time()
                    removed = await asyncio.to_thread(self.shadow.purge, policy.shadow.retention_days)
                    if removed:
                        logger.info("purged %d expired shadow sample(s)", removed)
                await asyncio.sleep(policy.score_table.refresh_seconds)
                await self.scores.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must survive any one bad cycle
                logger.exception("maintenance cycle failed")
                await asyncio.sleep(5)

    async def start(self) -> None:
        if not self.settings.app_keys and not self.settings.auth_disabled:
            logger.warning("no app keys configured (FLOROUTER_APP_KEYS): every request will be refused")
        if self.settings.auth_disabled:
            logger.warning("FLOROUTER_AUTH_DISABLED is on: requests are accepted without a key")
        await self.scores.start()
        self.spawn(self._check_litellm())
        routellm = self.config_store.get().policy.signals.routellm
        if routellm.enabled:
            self.spawn(asyncio.to_thread(self.engine.signals.routellm.warm, routellm))
        self._maintenance = asyncio.get_running_loop().create_task(self._maintain())
        logger.info("FloRouter %s started, config %s", __version__, self.config_store.get().versions)

    async def stop(self) -> None:
        if self._maintenance:
            self._maintenance.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.client.aclose()


def create_app(
    settings: Optional[Settings] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> FastAPI:
    """Build the FloRouter app. `transport` lets tests stand in for LiteLLM."""
    from .api import chat, health  # imported here to avoid a cycle

    state = AppState(settings or Settings.from_env(), transport)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await state.start()
        try:
            yield
        finally:
            await state.stop()

    app = FastAPI(
        title="FloRouter",
        description="The FloLabs AI router: hard rules, task label, policy lookup, decision log.",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.florouter = state
    app.include_router(health.router, tags=["System"])
    app.include_router(chat.router, tags=["Routing"])

    @app.get("/ui", include_in_schema=False)
    async def ui() -> FileResponse:
        """A small page to try the router: Eco | Normal | Max, auto-pilot or pick from the top 5."""
        return FileResponse(UI_PAGE, media_type="text/html")

    return app
