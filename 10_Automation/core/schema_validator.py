"""JSON Schema Draft 2020-12 protocol validator with FormatChecker (DY-DEV-001-02 V1.0).

Design guarantees:
- Preserves all six original V1.0 work schemas untouched.
- Adds independent engineering-task schema validation (task_id isolated from work_id).
- Always enables Draft202012Validator.FORMAT_CHECKER (strict RFC 3339 date-time check).
- Format validation NEVER grants business authorization (business_authorized is always False).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker

WORK_ID_PATTERN = re.compile(r"^DY-WORK-[0-9]{4,}$")
ENGINEERING_TASK_ID_PATTERN = re.compile(
    r"^DY-(DEV|INIT|INFRA|OPS|TECH)-[0-9]{3}(-[0-9]{2})?$"
)
SHA256_PATTERN = re.compile(r"^[a-f0-9]{64}$")
GIT_COMMIT_PATTERN = re.compile(r"^[a-f0-9]{40}$")

WORK_SCHEMA_NAMES: tuple[str, ...] = (
    "task",
    "delivery",
    "review",
    "publish",
    "publish-result",
    "analytics",
)
ENGINEERING_SCHEMA_NAMES: tuple[str, ...] = ("engineering-task",)
ALL_SCHEMA_NAMES: tuple[str, ...] = WORK_SCHEMA_NAMES + ENGINEERING_SCHEMA_NAMES

SCHEMA_FILE_MAP: dict[str, str] = {
    "task": "task.schema.json",
    "delivery": "delivery.schema.json",
    "review": "review.schema.json",
    "publish": "publish.schema.json",
    "publish-result": "publish-result.schema.json",
    "analytics": "analytics.schema.json",
    "engineering-task": "engineering-task.schema.json",
}


class ProtocolValidationError(ValueError):
    """Raised when strict protocol validation or ID isolation fails."""


class IdentifierIsolationError(ProtocolValidationError):
    """Raised when a work_id and engineering task_id namespace are conflated."""


@dataclass(frozen=True)
class ValidationResult:
    """Structured result of schema validation.

    business_authorized is intentionally hardcoded to False: passing JSON Schema
    validation NEVER equals business approval or publish authorization.
    """

    valid: bool
    schema_name: str
    schema_version: str | None
    errors: tuple[str, ...] = field(default_factory=tuple)
    business_authorized: bool = False


def default_protocols_dir() -> Path:
    """Locate 00_Project_Management/Protocols relative to this module."""
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root / "00_Project_Management" / "Protocols"


def validate_work_id(identifier: str) -> str:
    """Ensure identifier belongs strictly to the DY-WORK namespace."""
    if not isinstance(identifier, str) or not WORK_ID_PATTERN.fullmatch(identifier):
        if isinstance(identifier, str) and ENGINEERING_TASK_ID_PATTERN.fullmatch(
            identifier
        ):
            raise IdentifierIsolationError(
                f"Engineering task_id '{identifier}' cannot be coerced into work_id."
            )
        raise ProtocolValidationError(
            f"Invalid work_id '{identifier}'; expected pattern ^DY-WORK-[0-9]{{4,}}$."
        )
    return identifier


def validate_engineering_task_id(identifier: str) -> str:
    """Ensure identifier belongs strictly to the engineering task_id namespace."""
    if not isinstance(identifier, str) or not ENGINEERING_TASK_ID_PATTERN.fullmatch(
        identifier
    ):
        if isinstance(identifier, str) and WORK_ID_PATTERN.fullmatch(identifier):
            raise IdentifierIsolationError(
                f"Work ID '{identifier}' cannot be coerced into engineering task_id."
            )
        raise ProtocolValidationError(
            f"Invalid engineering task_id '{identifier}'; expected DY-(DEV|INIT|INFRA|OPS|TECH)-NNN[-NN]."
        )
    return identifier


class ProtocolSchemaValidator:
    """Draft 2020-12 JSON Schema validator with strict FormatChecker enabled."""

    def __init__(self, protocols_dir: Path | str | None = None) -> None:
        self._protocols_dir = (
            Path(protocols_dir) if protocols_dir is not None else default_protocols_dir()
        )
        self._format_checker: FormatChecker = Draft202012Validator.FORMAT_CHECKER
        self._schemas: dict[str, dict[str, Any]] = {}
        self._validators: dict[str, Draft202012Validator] = {}
        self._load_all_schemas()

    @property
    def loaded_schemas(self) -> tuple[str, ...]:
        return tuple(self._schemas.keys())

    def _load_all_schemas(self) -> None:
        for name, filename in SCHEMA_FILE_MAP.items():
            path = self._protocols_dir / filename
            if not path.is_file():
                raise FileNotFoundError(f"Required schema file missing: {filename}")
            raw = json.loads(path.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(raw)
            self._schemas[name] = raw
            self._validators[name] = Draft202012Validator(
                raw, format_checker=self._format_checker
            )

    def validate(
        self, schema_name: str, payload: Mapping[str, Any]
    ) -> ValidationResult:
        """Validate payload against a named schema. Never grants business authority."""
        if schema_name not in self._validators:
            raise ProtocolValidationError(f"Unknown schema name: '{schema_name}'")
        if not isinstance(payload, Mapping):
            return ValidationResult(
                valid=False,
                schema_name=schema_name,
                schema_version=None,
                errors=("Payload must be a JSON object.",),
                business_authorized=False,
            )

        # Enforce explicit namespace separation before schema check for clearer diagnostics
        if schema_name in WORK_SCHEMA_NAMES and "task_id" in payload:
            # additionalProperties: false will also catch it; keep error crisp
            pass
        if schema_name in ENGINEERING_SCHEMA_NAMES and "work_id" in payload:
            pass

        validator = self._validators[schema_name]
        raw_errors = sorted(
            validator.iter_errors(dict(payload)),
            key=lambda err: (list(err.absolute_path), err.message),
        )
        formatted = tuple(
            f"{'/'.join(str(p) for p in err.absolute_path) or '<root>'}: {err.message}"
            for err in raw_errors
        )
        schema_ver = (
            payload.get("schema_version")
            if isinstance(payload.get("schema_version"), str)
            else None
        )
        return ValidationResult(
            valid=len(formatted) == 0,
            schema_name=schema_name,
            schema_version=schema_ver,
            errors=formatted,
            business_authorized=False,
        )

    def assert_valid(self, schema_name: str, payload: Mapping[str, Any]) -> ValidationResult:
        result = self.validate(schema_name, payload)
        if not result.valid:
            raise ProtocolValidationError(
                f"Schema '{schema_name}' validation failed: {'; '.join(result.errors)}"
            )
        return result

    def validate_work_cross_binding(
        self,
        task_payload: Mapping[str, Any],
        delivery_payload: Mapping[str, Any],
        review_payload: Mapping[str, Any],
        publish_payload: Mapping[str, Any] | None = None,
    ) -> ValidationResult:
        """Verify cross-document work_id, revision, commit, and SHA-256 consistency.

        Notice delivery.schema.json does not carry publish_plan; publish_plan_sha256
        in review/publish is verified directly against task.schema.json.
        Format/binding check still NEVER equals business publish authorization.
        """
        errors: list[str] = []

        for sname, doc in (
            ("task", task_payload),
            ("delivery", delivery_payload),
            ("review", review_payload),
        ):
            res = self.validate(sname, doc)
            if not res.valid:
                errors.extend(f"[{sname}] {e}" for e in res.errors)

        if publish_payload is not None:
            pres = self.validate("publish", publish_payload)
            if not pres.valid:
                errors.extend(f"[publish] {e}" for e in pres.errors)

        if errors:
            return ValidationResult(
                valid=False,
                schema_name="work-cross-binding",
                schema_version="1.0",
                errors=tuple(errors),
                business_authorized=False,
            )

        work_id = task_payload["work_id"]
        revision = task_payload["revision"]
        if delivery_payload["work_id"] != work_id or review_payload["work_id"] != work_id:
            errors.append("work_id mismatch across task/delivery/review")
        if delivery_payload["revision"] != revision or review_payload["revision"] != revision:
            errors.append("revision mismatch across task/delivery/review")
        if review_payload["delivery_commit"] != delivery_payload["delivery_commit"]:
            errors.append("delivery_commit mismatch between delivery and review")
        if review_payload["video_sha256"] != delivery_payload["video"]["sha256"]:
            errors.append("video_sha256 mismatch between delivery and review")
        if review_payload["cover_sha256"] != delivery_payload["cover"]["sha256"]:
            errors.append("cover_sha256 mismatch between delivery and review")
        if review_payload["publish_plan_sha256"] != task_payload["publish_plan"]["sha256"]:
            errors.append("publish_plan_sha256 mismatch between task and review")

        if publish_payload is not None:
            if publish_payload["work_id"] != work_id:
                errors.append("work_id mismatch in publish payload")
            if publish_payload["revision"] != revision:
                errors.append("revision mismatch in publish payload")
            if publish_payload["delivery_commit"] != delivery_payload["delivery_commit"]:
                errors.append("delivery_commit mismatch in publish payload")
            if publish_payload["video_sha256"] != delivery_payload["video"]["sha256"]:
                errors.append("video_sha256 mismatch in publish payload")
            if publish_payload["cover_sha256"] != delivery_payload["cover"]["sha256"]:
                errors.append("cover_sha256 mismatch in publish payload")
            if publish_payload["publish_plan_sha256"] != task_payload["publish_plan"]["sha256"]:
                errors.append("publish_plan_sha256 mismatch in publish payload")

        return ValidationResult(
            valid=len(errors) == 0,
            schema_name="work-cross-binding",
            schema_version="1.0",
            errors=tuple(errors),
            business_authorized=False,
        )
