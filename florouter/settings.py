"""Deployment settings read from the environment.

Only deployment facts and secrets live here (where LiteLLM is, which app keys are
valid). Routing behaviour lives in the versioned config files (see config.py);
the one exception is the FLOROUTER_CLASSIFIER_* overrides, which pick the
classifier endpoint per deployment and are applied on top of `policy.classifier`.
Provider keys never appear here: they exist only in LiteLLM (FR-3, NFR-7).
"""
from __future__ import annotations

import hmac
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlparse

PACKAGE_DIR = Path(__file__).resolve().parent
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _as_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _strict_bool(name: str, value: str) -> bool:
    text = value.strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _parse_classifier_env(env: Mapping[str, str]) -> dict[str, Any]:
    """Classifier overrides from the environment, keyed by `policy.classifier` field.

    An unset or empty variable leaves the policy value alone, except
    FLOROUTER_CLASSIFIER_BASE_URL: set but empty means "call through the LiteLLM proxy".
    Error messages never repeat a value, in case a secret was put in the wrong variable.
    """
    out: dict[str, Any] = {}
    model = (env.get("FLOROUTER_CLASSIFIER_MODEL") or "").strip()
    if model:
        out["model"] = model
    base_url = env.get("FLOROUTER_CLASSIFIER_BASE_URL")
    if base_url is not None:
        base_url = base_url.strip()
        if base_url:
            parsed = urlparse(base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("FLOROUTER_CLASSIFIER_BASE_URL must be an http(s) URL, or empty for the LiteLLM proxy")
            if parsed.username or parsed.password:
                raise ValueError("FLOROUTER_CLASSIFIER_BASE_URL must not hold credentials; use FLOROUTER_CLASSIFIER_API_KEY_ENV")
        out["base_url"] = base_url or None
    key_env = (env.get("FLOROUTER_CLASSIFIER_API_KEY_ENV") or "").strip()
    if key_env:
        if not _ENV_NAME.fullmatch(key_env):
            raise ValueError(
                "FLOROUTER_CLASSIFIER_API_KEY_ENV must be the NAME of the variable holding the key "
                "(letters, digits, underscores), not the key itself"
            )
        out["api_key_env"] = key_env
    for name, key in (("FLOROUTER_CLASSIFIER_LOCAL", "local"), ("FLOROUTER_CLASSIFIER_LOGPROBS", "use_logprobs")):
        raw = (env.get(name) or "").strip()
        if raw:
            out[key] = _strict_bool(name, raw)
    timeout = (env.get("FLOROUTER_CLASSIFIER_TIMEOUT_MS") or "").strip()
    if timeout:
        try:
            out["timeout_ms"] = int(timeout)
        except ValueError:
            raise ValueError("FLOROUTER_CLASSIFIER_TIMEOUT_MS must be a whole number of milliseconds") from None
        if out["timeout_ms"] <= 0:
            raise ValueError("FLOROUTER_CLASSIFIER_TIMEOUT_MS must be greater than 0")
    return out


def _parse_app_keys(raw: Optional[str]) -> dict[str, str]:
    """Turn '{"flobrain": "key", "n8n": ["k1", "k2"]}' into {key: app}."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("FLOROUTER_APP_KEYS must be a JSON object of app -> key") from exc
    if not isinstance(data, dict):
        raise ValueError("FLOROUTER_APP_KEYS must be a JSON object of app -> key")
    keys: dict[str, str] = {}
    for app, value in data.items():
        for key in value if isinstance(value, list) else [value]:
            if not isinstance(key, str) or not key:
                raise ValueError(f"FLOROUTER_APP_KEYS: app {app!r} has an empty or non-string key")
            if key in keys and keys[key] != app:
                raise ValueError("FLOROUTER_APP_KEYS: one key is assigned to two apps")
            keys[key] = str(app)
    return keys


@dataclass(frozen=True)
class Settings:
    config_dir: Path = PACKAGE_DIR / "config"
    data_dir: Path = Path("florouter_data")
    litellm_base_url: str = "http://localhost:4000"
    # Key FloRouter presents to LiteLLM when upstream_key_mode is "service".
    litellm_api_key: Optional[str] = None
    # "caller": forward the app's own key, so LiteLLM tracks spend and budget per
    #           app (FR-6). The app key must then be a LiteLLM virtual key.
    # "service": use litellm_api_key for every call.
    upstream_key_mode: str = "caller"
    # {key: app}. Requests must present one of these keys (NFR-7).
    app_keys: Mapping[str, str] = field(default_factory=dict)
    auth_disabled: bool = False
    # Overrides policy.score_table.source when set.
    score_table_source: Optional[str] = None
    upstream_timeout_s: float = 600.0
    config_check_seconds: float = 2.0
    alert_webhook_url: Optional[str] = None
    # Applied on top of `policy.classifier` on every config load, so a hot reload keeps them.
    classifier_overrides: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Settings":
        env = os.environ if env is None else env
        litellm_key = env.get("LITELLM_API_KEY") or None
        mode = (env.get("FLOROUTER_UPSTREAM_KEY_MODE") or ("service" if litellm_key else "caller")).lower()
        if mode not in {"caller", "service"}:
            raise ValueError("FLOROUTER_UPSTREAM_KEY_MODE must be 'caller' or 'service'")
        return cls(
            config_dir=Path(env.get("FLOROUTER_CONFIG_DIR") or PACKAGE_DIR / "config"),
            data_dir=Path(env.get("FLOROUTER_DATA_DIR") or "florouter_data"),
            litellm_base_url=(env.get("LITELLM_BASE_URL") or "http://localhost:4000").rstrip("/"),
            litellm_api_key=litellm_key,
            upstream_key_mode=mode,
            app_keys=_parse_app_keys(env.get("FLOROUTER_APP_KEYS")),
            auth_disabled=_as_bool(env.get("FLOROUTER_AUTH_DISABLED")),
            score_table_source=env.get("FLOROUTER_SCORE_TABLE") or None,
            upstream_timeout_s=float(env.get("FLOROUTER_UPSTREAM_TIMEOUT_S") or 600),
            config_check_seconds=float(env.get("FLOROUTER_CONFIG_CHECK_SECONDS") or 2),
            alert_webhook_url=env.get("FLOROUTER_ALERT_WEBHOOK") or None,
            classifier_overrides=_parse_classifier_env(env),
        )

    def app_for_key(self, token: str) -> Optional[str]:
        """Return the app that owns this key. Compares every key in constant time."""
        found: Optional[str] = None
        token_bytes = token.encode("utf-8")
        for key, app in self.app_keys.items():
            if hmac.compare_digest(key.encode("utf-8"), token_bytes):
                found = app
        return found

    def upstream_key(self, caller_key: Optional[str]) -> Optional[str]:
        """The key to present to LiteLLM for a call made on behalf of this caller."""
        if self.upstream_key_mode == "service":
            return self.litellm_api_key
        return caller_key or self.litellm_api_key
