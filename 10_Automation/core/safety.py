"""Runtime safety switches for DouyinAIStudio automation (DY-DEV-001-02-R1 V1.0).

P0-01 guarantees:
- All four runtime switches strictly default to False when omitted.
- Strictly accepts ONLY native Python/JSON booleans (type(value) is bool).
- Rejects strings (e.g., "false", "true", "0"), integers (0, 1), floats, None/null,
  containers, and any unknown switch keys.
- Publishing transitions remain hard-locked in Stage 2 regardless of local config flags.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

STAGE_PUBLISHING_HARD_LOCK: bool = True

ALLOWED_SAFETY_SWITCHES: frozenset[str] = frozenset(
    {
        "production_enabled",
        "review_enabled",
        "publishing_enabled",
        "analytics_enabled",
    }
)


class SafetyConfigError(ValueError):
    """Raised when a safety switch has an invalid type or unknown key."""


class SafetyViolationError(PermissionError):
    """Raised when an operation violates a default-deny safety gate."""


class PublishingDisabledError(SafetyViolationError):
    """Raised whenever a publishing transition is attempted while disabled."""


def _require_strict_bool(name: str, value: Any) -> bool:
    """Accept ONLY native JSON/Python bool; reject strings, ints, floats, None, etc."""
    if type(value) is not bool:
        raise SafetyConfigError(
            f"Safety switch '{name}' must be a strict JSON boolean (true/false), "
            f"got {type(value).__name__}: {value!r}."
        )
    return value


@dataclass(frozen=True)
class RuntimeSafetyConfig:
    """Immutable safety switch container. All switches strictly default to False."""

    production_enabled: bool = False
    review_enabled: bool = False
    publishing_enabled: bool = False
    analytics_enabled: bool = False

    def __post_init__(self) -> None:
        _require_strict_bool("production_enabled", self.production_enabled)
        _require_strict_bool("review_enabled", self.review_enabled)
        _require_strict_bool("publishing_enabled", self.publishing_enabled)
        _require_strict_bool("analytics_enabled", self.analytics_enabled)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "RuntimeSafetyConfig":
        if data is None:
            return cls()
        if not isinstance(data, Mapping):
            raise SafetyConfigError(
                f"Safety configuration must be a mapping, got {type(data).__name__}."
            )
        if "safety_switches" in data:
            switches = data["safety_switches"]
            if not isinstance(switches, Mapping):
                raise SafetyConfigError(
                    "safety_switches must be a JSON object/mapping."
                )
        else:
            switches = data

        unknown_keys = sorted(set(switches.keys()) - ALLOWED_SAFETY_SWITCHES)
        if unknown_keys:
            raise SafetyConfigError(
                f"Unknown safety switch key(s) rejected: {', '.join(unknown_keys)}."
            )

        resolved: dict[str, bool] = {}
        for key in ALLOWED_SAFETY_SWITCHES:
            if key in switches:
                resolved[key] = _require_strict_bool(key, switches[key])
            else:
                resolved[key] = False

        return cls(**resolved)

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
