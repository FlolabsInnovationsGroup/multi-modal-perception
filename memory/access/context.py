"""The one object that says who is asking (memory pack 04-INTERFACES 3 and 8, guide of 21 December page 12).

Only the functions in ``resolve.py`` should build it, from the login or the call token. Nothing in
it may come from a request body.

Words: a *memory space* is an owner's container, personal or of a team (``space_id``). ``spaces``
are the areas of life inside it, such as academics or work.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

READ = "memory:read"
SEARCH = "memory:search"
PROPOSE = "memory:propose"
UPDATE = "memory:update"
DELETE = "memory:delete"
APPROVE = "memory:approve"
EXPORT = "memory:export"
ADMIN = "memory:admin"
ALL_SCOPES = frozenset({READ, SEARCH, PROPOSE, UPDATE, DELETE, APPROVE, EXPORT, ADMIN})
ROLE_SCOPES = {
    "lead": ALL_SCOPES,
    "member": frozenset({READ, SEARCH, PROPOSE, EXPORT}),
    "intern": frozenset({READ, SEARCH}),
}

PERSONAL, ORGANIZATION = "personal", "organization"
MAIN_CHAT, ROOM_BOT, WEBSITE, BUDDY = "main_chat", "room_bot", "website", "buddy"

# Data classes: D0 public, D1 internal, D2 personal (also for data without a label), D3 regulated.
PUBLIC, INTERNAL, PERSONAL_DATA, REGULATED = range(4)


class AuthzError(Exception):
    """``status`` and ``code`` are what the API answers. Messages never say what exists."""

    status, code = 403, "forbidden"


class NotAuthenticated(AuthzError):
    status, code = 401, "authentication_required"


class NotFound(AuthzError):
    """Missing, or not visible to the caller. The answer is the same for both, on purpose."""

    status, code = 404, "not_found"


class NotAMember(NotFound):
    """Not a current member of this team, or the team does not exist."""


class ScopeDenied(AuthzError):
    def __init__(self, scope: str) -> None:
        super().__init__(f"This needs {scope}.")
        self.scope = scope


class AccessDenied(AuthzError):
    """The buddy's manifest does not include this kind of memory."""

    code = "access_denied"


class ConsentRequired(AuthzError):
    """The user has not switched memory on for this buddy."""

    code = "consent_required"


@dataclass(frozen=True)
class AuthContext:
    """Refuses combinations that no reader may have, so a mistake fails before any search."""

    user_id: UUID | None  # None for the website chat, and for a room bot
    space_id: UUID | None  # None for the website chat
    space_kind: str | None
    org_id: int | None
    role: str | None  # in the team; None for personal memory
    scopes: frozenset[str]
    request_id: str = ""
    reader: str = MAIN_CHAT
    room_id: int | None = None
    buddy_id: str | None = None
    channel_id: str | None = None  # the website channel
    purpose: str = ""
    ceiling: int = PERSONAL_DATA
    memory_on: bool = True  # the user's own switch for this buddy
    spaces: tuple[str, ...] | None = None  # areas a buddy was granted; None: no limit, never for a buddy
    team_ids: frozenset[int] = frozenset()  # whose knowledge files may be read
    folders: tuple[str, ...] = ()  # knowledge folders of the website channel

    def __post_init__(self) -> None:
        if type(self.ceiling) is not int or not PUBLIC <= self.ceiling <= REGULATED:
            raise ValueError("ceiling must be 0 to 3")
        if type(self.memory_on) is not bool:
            raise ValueError("memory_on must be true or false")
        if not self.scopes <= ALL_SCOPES:
            raise ValueError("unknown scope")
        for name in ("spaces", "folders"):
            if isinstance(getattr(self, name), str):  # its letters would count as names
                raise ValueError(f"{name} must be a tuple of names")
        personal = self.space_kind == PERSONAL and self.space_id is not None and self.org_id is None and self.role is None
        team = self.space_kind == ORGANIZATION and self.space_id is not None and self.org_id is not None
        valid = {
            MAIN_CHAT: self.user_id is not None and (personal or (team and self.role is not None))
            and self.buddy_id is None and self.room_id is None,
            BUDDY: self.user_id is not None and (personal or (team and self.role is not None))
            and bool(self.buddy_id) and self.spaces is not None and self.scopes <= {READ, SEARCH, PROPOSE},
            ROOM_BOT: team and self.room_id is not None and self.scopes <= {READ, SEARCH},
            WEBSITE: self.user_id is None and self.space_id is None and self.ceiling == PUBLIC and self.scopes <= {SEARCH},
        }
        if not valid.get(self.reader, False):
            raise ValueError("this reader cannot have this combination of rights")


def require_scope(ctx: AuthContext, scope: str) -> None:
    """Raises ``ConsentRequired`` when the user has not switched this buddy on, else ``ScopeDenied``."""
    if not ctx.memory_on:
        raise ConsentRequired("Memory is off for this buddy.")
    if scope not in ctx.scopes:
        raise ScopeDenied(scope)
