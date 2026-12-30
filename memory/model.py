"""The one way this package talks to an AI model. The real one is in ``openai_model.py``."""

from __future__ import annotations

from typing import Protocol


class ModelUnavailable(Exception):
    """The model could not be reached; trying again later can work. Messages never contain the prompt."""

    def __init__(self, *args: object, retry_after: float | None = None) -> None:
        super().__init__(*args)
        self.retry_after = retry_after  # seconds the provider asked us to wait


class ModelMisconfigured(Exception):
    """Wrong key, no permission or no such model. Trying again does not help until somebody fixes it."""


class ModelRefused(ValueError):
    """The model does not accept this request. The same request again gets the same answer."""


class JsonModel(Protocol):
    async def complete_json(self, *, system: str, user: str, schema: dict, timeout_s: float) -> dict:
        """The model's JSON answer.

        Raises ``ModelUnavailable`` when the model cannot be reached, ``ModelMisconfigured`` when it
        never will be, and ``ValueError`` when the answer is not JSON (``ModelRefused``: there is no answer).
        """
