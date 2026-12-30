"""The one way seat M2's code reaches the database. The backend implements it over its own connection.

SQL uses named parameters, ``%(name)s``, as Django and psycopg do. Values never go into the SQL text.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any, Protocol


class Database(Protocol):
    def query(self, sql: str, params: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
        """The rows, each by column name."""

    def execute(self, sql: str, params: Mapping[str, Any]) -> int:
        """The number of rows changed."""

    def atomic(self) -> AbstractContextManager:
        """One transaction: all of it, or nothing when an exception leaves the block. May be nested."""
