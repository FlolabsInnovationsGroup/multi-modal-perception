from urllib.parse import urlparse

from fastapi import APIRouter, Request

from ..score_table import redact_urls

router = APIRouter()


def _classifier_status(state, policy) -> dict:
    """The effective classifier (policy file plus env overrides). Never a key or a full URL."""
    cfg = policy.classifier
    rejected = state.engine.classifier.extras_rejected(policy)
    return {
        "enabled": cfg.enabled,
        "model": cfg.model,
        "via": urlparse(cfg.base_url).hostname if cfg.base_url else "litellm",
        "local": cfg.local,
        "logprobs": cfg.use_logprobs,
        "logprobs_unsupported": cfg.use_logprobs and rejected,
        "extra_body_unsupported": bool(cfg.extra_body) and rejected,
        "timeout_ms": cfg.timeout_ms,
    }


@router.get("/health")
async def health():
    """Liveness check for load balancers and orchestrators."""
    return {"status": "healthy"}


@router.get("/ready")
async def ready(request: Request):
    """Readiness: config, score table and LiteLLM proxy state. Holds no secrets."""
    state = request.app.state.florouter
    config = state.config_store.get()
    litellm = await state.litellm_status()
    scores = state.scores.status()
    degraded = (
        litellm["banned"]
        or not litellm["reachable"]
        or scores["origin"] == "none"
        or state.config_store.last_error is not None
    )
    return {
        "status": "degraded" if degraded else "ready",
        "config_versions": config.versions,
        "config_error": redact_urls(state.config_store.last_error) if state.config_store.last_error else None,
        "bypass": config.policy.bypass,
        "default_model": config.policy.default_model,
        "modes": {
            "default": config.policy.mode,
            "available": {
                name: (mode.model_dump(exclude_none=True) if mode is not None else {})
                for name, mode in ((n, config.policy.modes.get(n)) for n in config.policy.mode_names)
            },
        },
        # Counts, flags and sanitised text only: never the source or a URL with credentials.
        "score_table": {**scores, "last_error": redact_urls(scores["last_error"]) if scores["last_error"] else None},
        "litellm": litellm,
        "classifier": _classifier_status(state, config.policy),
        "signals": {
            "routellm": {
                "enabled": config.policy.signals.routellm.enabled,
                "loaded": state.engine.signals.routellm.loaded,
            },
            "jev": {"enabled": config.policy.signals.jev.enabled},
        },
        "decision_log": {"written": state.decision_log.written, "failed": state.decision_log.failed},
        "alerts": dict(state.alerts.counts),
    }
