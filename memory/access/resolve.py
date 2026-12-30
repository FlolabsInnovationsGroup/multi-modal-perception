"""Builds the ``AuthContext`` from what the database says now. Nothing here is cached.

``Directory`` is what the backend implements over its users, teams, rooms and buddy registry.
The ids given to these functions must come from the login or a checked call token.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Protocol
from uuid import UUID

from memory.access.context import (
    ALL_SCOPES,
    BUDDY,
    MAIN_CHAT,
    ORGANIZATION,
    PERSONAL,
    PERSONAL_DATA,
    PROPOSE,
    PUBLIC,
    READ,
    ROLE_SCOPES,
    ROOM_BOT,
    SEARCH,
    WEBSITE,
    AccessDenied,
    AuthContext,
    NotAMember,
    NotAuthenticated,
    NotFound,
)


@dataclass(frozen=True)
class OrgSpace:
    space_id: UUID
    access_policy: Mapping[str, Any] = field(default_factory=dict)  # MemorySpace.access_policy


@dataclass(frozen=True)
class BuddyGrant:
    """What the buddy registry and the user's own switch say. Never what the buddy says."""

    memory_on: bool
    ceiling: int
    spaces: tuple[str, ...]  # exactly the areas the user allowed; a space made later is not in it
    reads_personal: bool = False
    reads_org: bool = False
    proposes: bool = False


class Directory(Protocol):
    def personal_space(self, user_id: UUID) -> UUID | None:
        """The user's personal memory space, made on first use. None when the account is gone or blocked."""

    def org_space(self, org_id: int) -> OrgSpace | None:
        """The team's memory space, made on first use. None when the team does not exist."""

    def role(self, user_id: UUID, org_id: int) -> str | None:
        """The user's role in the team now. None when not a member, or when the account is gone or blocked."""

    def team_ids(self, user_id: UUID) -> Iterable[int]:
        """The teams the user is in now."""

    def buddy_grant(self, user_id: UUID, buddy_id: str) -> BuddyGrant | None: ...

    def room_org(self, room_id: int) -> int | None:
        """The team a room belongs to."""

    def channel_folders(self, channel_id: str) -> Iterable[str] | None:
        """The knowledge folders of a website channel. None when the channel does not exist or is off."""


def role_scopes(role: str, access_policy: Mapping[str, Any]) -> frozenset[str]:
    """The rights of a role. A team's policy, ``{"member": ["memory:read"]}``, can only take rights away.

    How a policy could add rights is not decided yet (S7.5), and a wrong guess would open a door.
    An unknown role has no rights, and neither has a role whose entry is not a list.
    """
    scopes = ROLE_SCOPES.get(role, frozenset())
    if role not in access_policy:
        return scopes
    allowed = access_policy[role]
    return scopes & frozenset(item for item in allowed if isinstance(item, str)) if isinstance(allowed, list) else frozenset()


def _personal(user_id: UUID, directory: Directory) -> UUID:
    space_id = directory.personal_space(user_id)
    if space_id is None:
        raise NotAuthenticated("This account cannot be used.")
    return space_id


def _team(user_id: UUID, org_id: int, directory: Directory) -> tuple[UUID, str, frozenset[str]]:
    role = directory.role(user_id, org_id)
    space = directory.org_space(org_id) if role is not None else None  # no space is made for strangers
    if role is None or space is None:
        raise NotAMember("Not found.")
    return space.space_id, role, role_scopes(role, space.access_policy)


def resolve_personal_space(user_id: UUID, directory: Directory, *, purpose: str = "", request_id: str = "") -> AuthContext:
    """The signed-in user and their own memories."""
    return AuthContext(
        user_id, _personal(user_id, directory), PERSONAL, None, None, ALL_SCOPES, request_id,
        purpose=purpose, team_ids=frozenset(directory.team_ids(user_id)),
    )


def resolve_org_space(
    user_id: UUID, org_id: int, directory: Directory, *, purpose: str = "", request_id: str = ""
) -> AuthContext:
    """The signed-in user and a team's memories. Raises ``NotAMember`` for strangers and unknown teams alike."""
    space_id, role, scopes = _team(user_id, org_id, directory)
    return AuthContext(
        user_id, space_id, ORGANIZATION, org_id, role, scopes, request_id,
        purpose=purpose, team_ids=frozenset(directory.team_ids(user_id)),
    )


def resolve_buddy(
    user_id: UUID, buddy_id: str, directory: Directory, *, org_id: int | None = None, purpose: str = "", request_id: str = ""
) -> AuthContext:
    """A buddy acting for a user. It never has more rights than the user has.

    Without the user's yes the context is still returned, with ``memory_on`` false: every filter then
    matches nothing and ``require_scope`` raises ``ConsentRequired``, so the refusal can be logged.
    """
    grant = directory.buddy_grant(user_id, buddy_id) or BuddyGrant(False, PUBLIC, (), True, True)
    if not (grant.reads_personal if org_id is None else grant.reads_org):
        raise AccessDenied("This buddy may not read this kind of memory.")
    if org_id is None:
        space_id, role, scopes = _personal(user_id, directory), None, ALL_SCOPES
    else:
        space_id, role, scopes = _team(user_id, org_id, directory)
    return AuthContext(
        user_id, space_id, PERSONAL if org_id is None else ORGANIZATION, org_id, role,
        scopes & ({READ, SEARCH, PROPOSE} if grant.proposes else {READ, SEARCH}), request_id,
        reader=BUDDY, buddy_id=buddy_id, purpose=purpose, ceiling=grant.ceiling, memory_on=grant.memory_on,
        spaces=tuple(grant.spaces), team_ids=frozenset(directory.team_ids(user_id)),
    )


def resolve_room_bot(room_id: int, directory: Directory, *, purpose: str = "", request_id: str = "") -> AuthContext:
    """The bot of a chat room. Everybody in the room sees its answer, so it never reads personal memories."""
    org_id = directory.room_org(room_id)
    space = directory.org_space(org_id) if org_id is not None else None
    if org_id is None or space is None:
        raise NotFound("Not found.")
    return AuthContext(
        None, space.space_id, ORGANIZATION, org_id, None, frozenset({READ, SEARCH}), request_id,
        reader=ROOM_BOT, room_id=room_id, purpose=purpose, ceiling=PERSONAL_DATA, team_ids=frozenset({org_id}),
    )


def resolve_website(channel_id: str, directory: Directory, *, purpose: str = "", request_id: str = "") -> AuthContext:
    """An anonymous visitor of a website chat: public knowledge in the channel's folders, nothing else."""
    folders = directory.channel_folders(channel_id)
    if folders is None:
        raise NotFound("Not found.")
    return AuthContext(
        None, None, None, None, None, frozenset({SEARCH}), request_id,
        reader=WEBSITE, channel_id=channel_id, purpose=purpose, ceiling=PUBLIC, folders=tuple(folders),
    )


_JOB_FIELDS = ("reader", "org_id", "room_id", "buddy_id", "channel_id", "purpose", "request_id")


def job_payload(ctx: AuthContext) -> dict[str, Any]:
    """What a background job may carry: ids only, never rights."""
    ids = {name: str(value) if (value := getattr(ctx, name)) else None for name in ("user_id", "space_id")}
    return ids | {name: getattr(ctx, name) for name in _JOB_FIELDS}


def from_job(payload: Mapping[str, Any], directory: Directory) -> AuthContext:
    """The rights as they are when the job runs.

    Raises ``NotAMember`` or another ``AuthzError`` when they are gone, and ``NotFound`` when the ids
    now lead to another memory space than the one the job was made for.
    """
    reader, org_id = payload["reader"], payload["org_id"]
    user_id = UUID(payload["user_id"]) if payload["user_id"] else None
    options = {"purpose": payload["purpose"], "request_id": payload["request_id"]}
    if reader == ROOM_BOT:
        ctx = resolve_room_bot(payload["room_id"], directory, **options)
    elif reader == WEBSITE:
        ctx = resolve_website(payload["channel_id"], directory, **options)
    elif user_id is None:
        raise NotAuthenticated("This job names no user.")
    elif reader == BUDDY:
        ctx = resolve_buddy(user_id, payload["buddy_id"], directory, org_id=org_id, **options)
    elif reader != MAIN_CHAT:
        raise ValueError("unknown reader")
    elif org_id is None:
        ctx = resolve_personal_space(user_id, directory, **options)
    else:
        ctx = resolve_org_space(user_id, org_id, directory, **options)
    if (str(ctx.space_id) if ctx.space_id else None) != payload["space_id"]:
        raise NotFound("Not found.")
    return ctx


def recheck(ctx: AuthContext, directory: Directory) -> AuthContext:
    """The same caller with today's rights, but never more than ``ctx`` had. Call it before a sensitive step."""
    now = from_job(job_payload(ctx), directory)
    return replace(
        now,
        scopes=now.scopes & ctx.scopes,
        ceiling=min(now.ceiling, ctx.ceiling),
        memory_on=now.memory_on and ctx.memory_on,
        spaces=now.spaces if ctx.spaces is None else tuple(name for name in now.spaces or () if name in ctx.spaces),
        team_ids=now.team_ids & ctx.team_ids,
        folders=tuple(folder for folder in now.folders if folder in ctx.folders),
    )
