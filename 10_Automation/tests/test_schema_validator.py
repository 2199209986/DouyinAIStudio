"""Unit & regression tests for ProtocolSchemaValidator (DY-DEV-001-02 V1.0)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from core.safety import RuntimeSafetyConfig, SafetyConfigError
from core.schema_validator import (
    ALL_SCHEMA_NAMES,
    IdentifierIsolationError,
    ProtocolSchemaValidator,
    ProtocolValidationError,
    validate_engineering_task_id,
    validate_work_id,
)

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
SHA_D = "d" * 64
SHA_E = "e" * 64
SHA_F = "f" * 64
COMMIT_1 = "1" * 40
COMMIT_2 = "2" * 40
COMMIT_3 = "3" * 40


def _artifact(uri: str, sha: str, media_type: str = "text/markdown") -> dict:
    return {"uri": uri, "sha256": sha, "media_type": media_type}


def _valid_work_task() -> dict:
    return {
        "schema_version": "1.0",
        "work_id": "DY-WORK-0001",
        "revision": 1,
        "objective": "Produce test short video",
        "priority": "P0",
        "script": _artifact("03_Content_Planning/script.md", SHA_A),
        "storyboard": _artifact("03_Content_Planning/storyboard.md", SHA_B),
        "publish_plan": _artifact("08_Publishing/plan.json", SHA_C, "application/json"),
        "assets": [_artifact("05_Assets/ref.png", SHA_D, "image/png")],
        "acceptance": ["Audio sync verified", "Rights verified"],
        "dependencies": [],
        "status": "READY",
    }


def _valid_work_delivery() -> dict:
    return {
        "schema_version": "1.0",
        "work_id": "DY-WORK-0001",
        "revision": 1,
        "task_commit": COMMIT_1,
        "delivery_commit": COMMIT_2,
        "video": _artifact("06_Deliverables/final.mp4", SHA_D, "video/mp4"),
        "cover": _artifact("06_Deliverables/cover.png", SHA_E, "image/png"),
        "subtitle": _artifact("06_Deliverables/sub.srt", SHA_F, "application/x-subrip"),
        "asset_manifest": _artifact("06_Deliverables/assets.json", SHA_A, "application/json"),
        "production_report": _artifact("06_Deliverables/report.md", SHA_B),
        "rights_report": _artifact("06_Deliverables/rights.md", SHA_C),
        "project_files": [_artifact("06_Deliverables/project.zip", SHA_A, "application/zip")],
        "status": "DELIVERED",
    }


def _valid_work_review() -> dict:
    return {
        "schema_version": "1.0",
        "work_id": "DY-WORK-0001",
        "revision": 1,
        "delivery_commit": COMMIT_2,
        "video_sha256": SHA_D,
        "cover_sha256": SHA_E,
        "publish_plan_sha256": SHA_C,
        "reviewer": "ChatGPT",
        "score": 94,
        "checks": {
            "full_video": True,
            "audio": True,
            "rights": True,
            "compliance": True,
            "version": True,
        },
        "decision": "PASS",
        "findings": ["All technical checks passed."],
    }


def _valid_work_publish() -> dict:
    return {
        "schema_version": "1.0",
        "work_id": "DY-WORK-0001",
        "revision": 1,
        "review_commit": COMMIT_3,
        "delivery_commit": COMMIT_2,
        "video_sha256": SHA_D,
        "cover_sha256": SHA_E,
        "publish_plan_sha256": SHA_C,
        "account_alias": "main_studio_account",
        "authorization_ref": "auth-placeholder-ref",
        "scheduled_at": "2026-12-25T10:00:00Z",
        "idempotency_key": SHA_F,
        "status": "APPROVED",
    }


def _valid_publish_result() -> dict:
    return {
        "schema_version": "1.0",
        "work_id": "DY-WORK-0001",
        "idempotency_key": SHA_F,
        "status": "PLATFORM_REVIEW",
        "platform_item_id": None,
        "observed_at": "2026-12-25T10:05:00+08:00",
        "evidence": "platform-receipt-placeholder",
    }


def _valid_analytics() -> dict:
    return {
        "schema_version": "1.0",
        "work_id": "DY-WORK-0001",
        "platform_item_id": "item-0001",
        "observed_at": "2026-12-26T10:00:00Z",
        "window": "24h",
        "source": "official_api",
        "metrics": {
            "views": {
                "value": 1200,
                "unit": "count",
                "definition": "Total verified plays within 24h",
            }
        },
        "status": "ANALYZING",
    }


def _valid_engineering_task() -> dict:
    return {
        "schema_version": "1.0",
        "task_kind": "engineering",
        "task_id": "DY-DEV-001-02",
        "parent_task_id": "DY-DEV-001",
        "revision": 1,
        "title": "Protocol compatibility and state machine",
        "objective": "Implement Draft 2020-12 validator, engineering schema, and state machine.",
        "priority": "P0",
        "status": "PENDING",
        "created_at": "2026-12-25T09:30:00+08:00",
        "scope": ["schema_validator.py", "state_machine.py", "engineering-task.schema.json"],
        "acceptance": ["All unit and legacy regression tests pass"],
        "dependencies": ["DY-DEV-001-01"],
        "stop_gate": "Stop after Stage 2 report and await ChatGPT independent review.",
        "disallowed_actions": ["No Worker", "No GitHub adapter", "No real Douyin publish"],
    }


@pytest.fixture(scope="module")
def validator() -> ProtocolSchemaValidator:
    return ProtocolSchemaValidator()


def test_all_seven_schemas_load_cleanly(validator: ProtocolSchemaValidator) -> None:
    assert set(validator.loaded_schemas) == set(ALL_SCHEMA_NAMES)


def test_legacy_six_work_schemas_regression_valid(validator: ProtocolSchemaValidator) -> None:
    cases = [
        ("task", _valid_work_task()),
        ("delivery", _valid_work_delivery()),
        ("review", _valid_work_review()),
        ("publish", _valid_work_publish()),
        ("publish-result", _valid_publish_result()),
        ("analytics", _valid_analytics()),
    ]
    for name, payload in cases:
        res = validator.validate(name, payload)
        assert res.valid, f"Schema '{name}' failed unexpectedly: {res.errors}"
        # Passing schema format check must NEVER equal business authorization
        assert res.business_authorized is False


def test_engineering_task_schema_valid_and_independent_versioning(
    validator: ProtocolSchemaValidator,
) -> None:
    payload = _valid_engineering_task()
    payload["revision"] = 3  # revision independent from schema_version "1.0"
    res = validator.validate("engineering-task", payload)
    assert res.valid, res.errors
    assert res.schema_version == "1.0"
    assert res.business_authorized is False


def test_engineering_task_rejects_wrong_schema_version_and_revision(
    validator: ProtocolSchemaValidator,
) -> None:
    bad_ver = _valid_engineering_task()
    bad_ver["schema_version"] = "2.0"
    assert not validator.validate("engineering-task", bad_ver).valid

    bad_rev = _valid_engineering_task()
    bad_rev["revision"] = 0
    assert not validator.validate("engineering-task", bad_rev).valid


def test_format_checker_enforces_rfc3339_datetime(validator: ProtocolSchemaValidator) -> None:
    # Engineering task created_at
    bad_eng = _valid_engineering_task()
    bad_eng["created_at"] = "2026-13-45 99:00:00"
    res_eng = validator.validate("engineering-task", bad_eng)
    assert not res_eng.valid
    assert any("date-time" in e for e in res_eng.errors)

    # Legacy publish scheduled_at
    bad_pub = _valid_work_publish()
    bad_pub["scheduled_at"] = "tomorrow-morning"
    res_pub = validator.validate("publish", bad_pub)
    assert not res_pub.valid
    assert any("date-time" in e for e in res_pub.errors)

    # Legacy publish-result observed_at
    bad_pr = _valid_publish_result()
    bad_pr["observed_at"] = "2026-02-30T10:00:00Z"
    res_pr = validator.validate("publish-result", bad_pr)
    assert not res_pr.valid

    # Legacy analytics observed_at
    bad_an = _valid_analytics()
    bad_an["observed_at"] = "2026/12/25"
    res_an = validator.validate("analytics", bad_an)
    assert not res_an.valid


def test_unknown_fields_strictly_rejected(validator: ProtocolSchemaValidator) -> None:
    eng = _valid_engineering_task()
    eng["video_score"] = 95  # engineering tasks MUST NOT accept video scoring or unknown fields
    res_eng = validator.validate("engineering-task", eng)
    assert not res_eng.valid
    assert any("Additional properties are not allowed" in e for e in res_eng.errors)

    work = _valid_work_task()
    work["unexpected_field"] = "forbidden"
    res_work = validator.validate("task", work)
    assert not res_work.valid
    assert any("Additional properties are not allowed" in e for e in res_work.errors)


def test_strict_id_namespace_isolation(validator: ProtocolSchemaValidator) -> None:
    assert validate_work_id("DY-WORK-0001") == "DY-WORK-0001"
    assert validate_engineering_task_id("DY-DEV-001-02") == "DY-DEV-001-02"
    assert validate_engineering_task_id("DY-INIT-004") == "DY-INIT-004"

    # Never coerce work_id into engineering task_id or vice versa
    with pytest.raises(IdentifierIsolationError):
        validate_engineering_task_id("DY-WORK-0001")
    with pytest.raises(IdentifierIsolationError):
        validate_work_id("DY-DEV-001-02")

    # Schema-level isolation
    eng_with_work_id = _valid_engineering_task()
    eng_with_work_id["task_id"] = "DY-WORK-0001"
    assert not validator.validate("engineering-task", eng_with_work_id).valid

    work_with_dev_id = _valid_work_task()
    work_with_dev_id["work_id"] = "DY-DEV-001-02"
    assert not validator.validate("task", work_with_dev_id).valid


def test_cross_document_hash_and_version_binding(validator: ProtocolSchemaValidator) -> None:
    task = _valid_work_task()
    delivery = _valid_work_delivery()
    review = _valid_work_review()
    publish = _valid_work_publish()

    ok = validator.validate_work_cross_binding(task, delivery, review, publish)
    assert ok.valid, ok.errors
    assert ok.business_authorized is False

    # Tampered publish_plan_sha256 (verified across task -> review)
    tampered_review = copy.deepcopy(review)
    tampered_review["publish_plan_sha256"] = SHA_F
    bad_plan = validator.validate_work_cross_binding(task, delivery, tampered_review)
    assert not bad_plan.valid
    assert any("publish_plan_sha256" in e for e in bad_plan.errors)

    # Tampered video_sha256 (verified across delivery -> review)
    tampered_video = copy.deepcopy(review)
    tampered_video["video_sha256"] = SHA_A
    bad_vid = validator.validate_work_cross_binding(task, delivery, tampered_video)
    assert not bad_vid.valid
    assert any("video_sha256" in e for e in bad_vid.errors)


def test_config_example_has_all_four_safety_switches_false() -> None:
    cfg_path = Path(__file__).resolve().parents[1] / "config.example.json"
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg = RuntimeSafetyConfig.from_mapping(raw)
    assert cfg.production_enabled is False
    assert cfg.review_enabled is False
    assert cfg.publishing_enabled is False
    assert cfg.analytics_enabled is False


def test_unknown_schema_name_raises(validator: ProtocolSchemaValidator) -> None:
    with pytest.raises(ProtocolValidationError):
        validator.validate("non-existent-schema", {})


# === DY-DEV-001-02-R1 P0-01: Strict boolean safety config tests ===

@pytest.mark.parametrize(
    "bad_value",
    ["false", "true", "0", "1", "", 0, 1, 1.0, None, [], {}],
)
def test_p0_01_safety_config_rejects_non_boolean_switch_values(bad_value: object) -> None:
    with pytest.raises(SafetyConfigError):
        RuntimeSafetyConfig.from_mapping({"publishing_enabled": bad_value})
    with pytest.raises(SafetyConfigError):
        RuntimeSafetyConfig.from_mapping(
            {"safety_switches": {"production_enabled": bad_value}}
        )
    with pytest.raises(SafetyConfigError):
        RuntimeSafetyConfig(publishing_enabled=bad_value)  # type: ignore[arg-type]


def test_p0_01_safety_config_rejects_unknown_switches_and_defaults_missing_to_false() -> None:
    # Missing switches strictly default to False
    partial = RuntimeSafetyConfig.from_mapping({"safety_switches": {"review_enabled": False}})
    assert partial.production_enabled is False
    assert partial.review_enabled is False
    assert partial.publishing_enabled is False
    assert partial.analytics_enabled is False

    # Unknown switch keys rejected (both top-level and nested safety_switches)
    with pytest.raises(SafetyConfigError):
        RuntimeSafetyConfig.from_mapping({"auto_publish": True})
    with pytest.raises(SafetyConfigError):
        RuntimeSafetyConfig.from_mapping({"safety_switches": {"unknown_flag": False}})
    with pytest.raises(SafetyConfigError):
        RuntimeSafetyConfig.from_mapping({"safety_switches": "false"})
    with pytest.raises(SafetyConfigError):
        RuntimeSafetyConfig.from_mapping("invalid")  # type: ignore[arg-type]

