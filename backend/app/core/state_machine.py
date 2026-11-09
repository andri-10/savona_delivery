from collections.abc import Mapping
from enum import StrEnum

from app.core.errors import AppError


class StateMachine[S: StrEnum]:
    """Allowed transitions of one entity. Services change state only through `check`."""

    def __init__(self, name: str, transitions: Mapping[S, frozenset[S]]) -> None:
        self.name = name
        self.transitions = transitions

    def can(self, current: S, target: S) -> bool:
        return target in self.transitions.get(current, frozenset())

    def check(self, current: S, target: S) -> None:
        if not self.can(current, target):
            raise AppError(
                "invalid_transition",
                f"A {self.name} cannot go from {current.value} to {target.value}",
                409,
                {"from": current.value, "to": target.value},
            )
