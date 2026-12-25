"""Runtime safety switches for DouyinAIStudio automation (DY-DEV-001-02 V1.0).

All four runtime switches default to False. Publishing transitions are hard-locked
in Stage 2 regardless of local config flags.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

STAGE_PUBLISHING_HARD_LOCK: bool = True


class SafetyViolationError(PermissionError):
    """Raised when an operation violates a default-deny safety gate."""


class PublishingDisabledError(SafetyViolationError):
    """Raised whenever a publishing transition is attempted while disabled."""


@dataclass(frozen=True)
class RuntimeSafetyConfig:
    """Immutable safety switch container. All switches strictly default to False."""

    production_enabled: bool = False
    review_enabled: bool = False
    publishing_enabled: bool = False
    analytics_enabled: bool = False

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "RuntimeSafetyConfig":
        if not data:
            return cls()
        switches = data.get("safety_switches", data)
        if not isinstance(switches, Mapping):
            raise ValueError("safety_switches must be a mapping")
        return cls(
            production_enabled=bool(switches.get("production_enabled", False)),
            review_enabled=bool(switches.get("review_enabled", False)),
            publishing_enabled=bool(switches.get("publishing_enabled", False)),
            analytics_enabled=bool(switches.get("analytics_enabled", False)),
        )

    def assert_publishing_allowed(self) -> None:
        """Default-deny publishing check. Always blocked in Stage 2."""
        if STAGE_PUBLISHING_HARD_LOCK:
            raise PublishingDisabledError(
                "Publishing transitions are hard-disabled in DY-DEV-001-02."
            )
        if not self.publishing_enabled:
            raise PublishingDisabledError(
                "Publishing is disabled by default (publishing_enabled=False)."
            )
