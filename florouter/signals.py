"""Optional signals: RouteLLM's difficulty score and JEV's tier (FR-29, FR-30).

Both are off by default and switched on one by one in the policy file. A signal
is a hint handed to the classifier and written to the decision log; it never
picks a model. A signal that fails or is slow is simply left out.

JEV is a hosted third-party API, so it never receives a request marked private.
RouteLLM's BERT router runs as a local library call, so it may.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable, Optional

import httpx

from .config import Config, JEVCfg, RouteLLMCfg
from .features import RequestFeatures
from .settings import Settings

logger = logging.getLogger(__name__)


def _load_bert_router(checkpoint: str) -> Callable[[str], float]:
    """Load RouteLLM's BERT router and return its scoring function.

    Uses the `routellm` package when it is installed. Otherwise it loads the same
    published checkpoint with transformers and applies the formula of RouteLLM's
    BERTRouter.calculate_strong_win_rate: one minus the probability of the two
    labels where the weak model ties or wins. Needs torch and transformers.
    """
    try:
        from routellm.routers.routers import BERTRouter  # heavy optional dependency

        return BERTRouter(checkpoint_path=checkpoint).calculate_strong_win_rate
    except ImportError:
        pass

    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(checkpoint)
    model = AutoModelForSequenceClassification.from_pretrained(checkpoint, num_labels=3)
    model.eval()

    def strong_win_rate(prompt: str) -> float:
        inputs = tokenizer(prompt, return_tensors="pt", padding=True, truncation=True)
        with torch.no_grad():
            probabilities = torch.softmax(model(**inputs).logits[0], dim=-1)
        return float(1 - probabilities[-2:].sum())

    return strong_win_rate


class RouteLLMScorer:
    """RouteLLM's BERT router as a local library call: the chance a prompt needs the strong model.

    The model loads on first use, in the calling worker thread. While it loads,
    other calls fail at once instead of queueing, so a slow load never ties up
    the worker pool; those requests simply go without the signal.
    """

    def __init__(self) -> None:
        self._score: Optional[Callable[[str], float]] = None
        self._checkpoint: Optional[str] = None
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._score is not None

    def score(self, text: str, cfg: RouteLLMCfg) -> float:
        if self._score is None or self._checkpoint != cfg.checkpoint:
            if not self._lock.acquire(blocking=False):
                raise RuntimeError("the RouteLLM model is still loading")
            try:
                if self._score is None or self._checkpoint != cfg.checkpoint:
                    self._score = _load_bert_router(cfg.checkpoint)
                    self._checkpoint = cfg.checkpoint
            finally:
                self._lock.release()
        return float(self._score(text))

    def warm(self, cfg: RouteLLMCfg) -> None:
        """Load the model ahead of the first request. Never raises."""
        try:
            self.score("warm up", cfg)
            logger.info("RouteLLM BERT router loaded (%s)", cfg.checkpoint)
        except Exception as exc:  # noqa: BLE001 - the signal is optional
            logger.warning("RouteLLM BERT router could not be loaded: %s: %s", type(exc).__name__, exc)


class SignalRunner:
    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings
        self.routellm = RouteLLMScorer()

    async def _routellm(self, text: str, cfg: RouteLLMCfg) -> float:
        score = await asyncio.to_thread(self.routellm.score, text, cfg)
        return round(min(1.0, max(0.0, score)), 4)

    async def _jev(self, text: str, cfg: JEVCfg, caller_key: Optional[str]) -> dict[str, Any]:
        headers = {"content-type": "application/json"}
        key = self._settings.upstream_key(caller_key)
        if key:
            headers["authorization"] = f"Bearer {key}"
        response = await self._client.post(
            self._settings.litellm_base_url + cfg.path,
            json={cfg.text_field: text},
            headers=headers,
            timeout=cfg.timeout_ms / 1000,
        )
        response.raise_for_status()
        data = response.json()
        return {"tier": data[cfg.tier_field], "confidence": data.get(cfg.confidence_field)}

    async def collect(
        self,
        text: str,
        feats: RequestFeatures,
        config: Config,
        caller_key: Optional[str],
    ) -> dict[str, Any]:
        """Run the signals that are switched on. Returns only the ones that answered."""
        cfg = config.policy.signals
        jobs: dict[str, Any] = {}
        if cfg.routellm.enabled:
            jobs["routellm_score"] = (self._routellm(text, cfg.routellm), cfg.routellm.timeout_ms)
        if cfg.jev.enabled and not feats.private:  # FR-30: JEV never sees a private request
            jobs["jev"] = (self._jev(text, cfg.jev, caller_key), cfg.jev.timeout_ms)
        if not jobs:
            return {}

        async def run(name: str, coro: Any, timeout_ms: int) -> tuple[str, Any]:
            try:
                return name, await asyncio.wait_for(coro, timeout_ms / 1000)
            except Exception as exc:  # noqa: BLE001 - a signal is optional
                logger.warning("signal %s unavailable: %s", name, type(exc).__name__)
                return name, None

        results = await asyncio.gather(*(run(name, coro, ms) for name, (coro, ms) in jobs.items()))
        return {name: value for name, value in results if value is not None}
