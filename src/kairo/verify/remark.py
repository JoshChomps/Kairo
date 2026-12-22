"""What the review says about one thing it found."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class Remark:
    """One thing the review has to say.

    Attributes:
        kind: ``fault`` or ``suggestion``.
        code: A stable code such as ``R_INPUT_FLOATING``.
        where: The part, pin or net.
        message: What was found, and for a suggestion what Kairo would do.
        source: What the rule rests on.
    """

    kind: Literal["fault", "suggestion"]
    code: str
    where: str
    message: str
    source: str

    def as_dict(self) -> dict[str, Any]:
        """The remark as plain data."""
        return {
            "code": self.code,
            "where": self.where,
            "message": self.message,
            "source": self.source,
        }
