"""The one way this package talks to an AI model. The real one is in ``openai_model.py``."""

from __future__ import annotations

from typing import Protocol


class ModelUnavailable(Exception):
    """The model could not be reached. Messages never contain the prompt."""


class JsonModel(Protocol):
    async def complete_json(self, *, system: str, user: str, schema: dict, timeout_s: float) -> dict:
        """The model's JSON answer.

        Raises ``ModelUnavailable`` when the model cannot be reached and ``ValueError`` when
        the answer is not JSON.
        """
