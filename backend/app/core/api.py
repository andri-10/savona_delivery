"""Small helpers shared by every router: public marker, requirement tags, idempotency header."""

from typing import Annotated, Any

from fastapi import Depends, Header


class _PublicEndpoint:
    """Marks a route as intentionally reachable without a role (checked by a test)."""

    is_public = True

    async def __call__(self) -> None:
        return None


PUBLIC = [Depends(_PublicEndpoint())]


def reqs(*ids: str, added: str | None = None) -> dict[str, Any]:
    """`openapi_extra` linking a route to project-brief requirement IDs (EV/CO/CU/AD).

    `added` explains routes that are not in the outline §4 table.
    """
    extra: dict[str, Any] = {"x-requirements": list(ids)}
    if added:
        extra["x-added"] = added
    return extra


IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=128,
        description="Client-generated key (e.g. a UUID). Retrying with the same key returns "
        "the first response instead of repeating the action (kept 24 h).",
    ),
]
