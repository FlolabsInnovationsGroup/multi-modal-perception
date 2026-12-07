"""Settings: flobench/config.yaml, overridden by FLOBENCH_* environment variables.

The proxy key is never stored here: config names the environment variable that
holds it (`api_key_env`), and only `api_key()` reads the value.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Optional

import yaml

from flobench import PACKAGE_DIR

CONFIG_PATH = PACKAGE_DIR / "config.yaml"


@dataclass(frozen=True)
class Settings:
    litellm_base_url: str = "http://localhost:4000"
    api_key_env: str = "LITELLM_API_KEY"
    judge_model: str = ""
    temperature: float = 0.0
    default_max_tokens: int = 800
    request_timeout_s: float = 180.0
    retries: int = 2
    retry_backoff_s: float = 2.0
    code_timeout_s: float = 10.0
    code_memory_mb: int = 512
    # Reasoning models spend part of max_tokens on hidden thinking. Raise every
    # item's budget to at least this, so answers are not cut off by the budget.
    min_max_tokens: int = 0
    max_max_tokens: int = 0  # 0 = no ceiling; set to a model's output limit (FLOBENCH_MAX_MAX_TOKENS)
    # Sent as `reasoning_effort` when set (low, medium, high); LiteLLM drops it for
    # models that do not support it.
    reasoning_effort: str = ""
    # Sent as metadata.app when set, so runs can go through FloRouter (model "auto"),
    # which requires the calling app's name.
    request_app: str = ""

    def api_key(self) -> Optional[str]:
        value = os.environ.get(self.api_key_env, "").strip()
        return value or None

    def chat_url(self) -> str:
        base = self.litellm_base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        return f"{base}/v1/chat/completions"


_ENV = {
    "litellm_base_url": "FLOBENCH_LITELLM_BASE_URL",
    "api_key_env": "FLOBENCH_API_KEY_ENV",
    "judge_model": "FLOBENCH_JUDGE_MODEL",
    "temperature": "FLOBENCH_TEMPERATURE",
    "default_max_tokens": "FLOBENCH_DEFAULT_MAX_TOKENS",
    "request_timeout_s": "FLOBENCH_REQUEST_TIMEOUT_S",
    "retries": "FLOBENCH_RETRIES",
    "retry_backoff_s": "FLOBENCH_RETRY_BACKOFF_S",
    "code_timeout_s": "FLOBENCH_CODE_TIMEOUT_S",
    "code_memory_mb": "FLOBENCH_CODE_MEMORY_MB",
    "min_max_tokens": "FLOBENCH_MIN_MAX_TOKENS",
    "max_max_tokens": "FLOBENCH_MAX_MAX_TOKENS",
    "reasoning_effort": "FLOBENCH_REASONING_EFFORT",
    "request_app": "FLOBENCH_REQUEST_APP",
}


def _coerce(name: str, value: Any) -> Any:
    kind = {f.name: f.type for f in fields(Settings)}[name]
    if kind in ("float", float):
        return float(value)
    if kind in ("int", int):
        return int(value)
    return str(value)


def load_settings(path: Optional[Path] = None, **overrides: Any) -> Settings:
    path = Path(path) if path else CONFIG_PATH
    values: dict[str, Any] = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{path}: expected a mapping")
        known = {f.name for f in fields(Settings)}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"{path}: unknown setting(s): {', '.join(sorted(unknown))}")
        values.update({k: _coerce(k, v) for k, v in data.items() if v is not None})
    for name, env in _ENV.items():
        if os.environ.get(env, "").strip():
            values[name] = _coerce(name, os.environ[env].strip())
    settings = Settings(**values)
    clean = {k: v for k, v in overrides.items() if v is not None}
    return replace(settings, **clean) if clean else settings
