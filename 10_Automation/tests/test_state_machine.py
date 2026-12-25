"""Unit tests for TaskStateMachine, legacy compatibility, rework, and safety gates (DY-DEV-001-02 V1.0)."""

from __future__ import annotations

import pytest

from core.safety import PublishingDisabledError, RuntimeSafetyConfig
from core.schema_validator import IdentifierIsolationError
from core.state_machine import (
    ActorRole,
    CompatibilityError,
    InvalidTransitionError,
    ReviewDecision,
    ReviewNamespace,
    ReviewRecord,
    RevisionIntegrityError,
    SimulatedReviewIsolationError,
    TaskKind,
    TaskStateMachine,
    TaskStatus,
    UnauthorizedActorError,
    map_legacy_review_decision,
    map_legacy_status,
)


def _advance_to_review_pending(sm: TaskStateMachine) -> None:
    sm.transition(TaskStatus.CLAIMED, ActorRole.EXECUTOR, "claim")
    sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, "start")
    sm.transition(TaskStatus.TECH_QA, ActorRole.EXECUTOR, "self-check")
    sm.transition(TaskStatus.REVIEW_PENDING, ActorRole.EXECUTOR, "submit")


def test_legacy_status_compatibility_mapping_is_readonly_and_no_authority() -> None:
    expected = {
        "READY": TaskStatus.PENDING,
        "DELIVERED": TaskStatus.TECH_QA,
        "REVIEWING": TaskStatus.REVIEW_PENDING,
        "ARCHIVED": TaskStatus.COMPLETED,
        "REVISE": TaskStatus.REVISION_REQUIRED,
        "UNKNOWN": TaskStatus.PUBLISH_UNKNOWN,
    }
    for legacy, canonical in expected.items():
        res = map_legacy_status(legacy)
        assert res.canonical_status == canonical
        assert res.is_legacy is True
        assert res.grants_authority is False


def test_legacy_non_executable_unknown_and_ambiguous_statuses_rejected() -> None:
    for bad in ("PLANNING", "PUBLISHING", "PLATFORM_REVIEW", "READY ", " PENDING", "", "MADE_UP"):
        with pytest.raises(CompatibilityError):
            map_legacy_status(bad)


def test_legacy_review_decision_mapping_includes_rejected() -> None:
    assert map_legacy_review_decision("PASS").canonical_status == TaskStatus.APPROVED
    assert map_legacy_review_decision("REVISE").canonical_status == TaskStatus.REVISION_REQUIRED
    assert map_legacy_review_decision("REJECT").canonical_status == TaskStatus.REJECTED
    assert map_legacy_review_decision("BLOCKED").canonical_status == TaskStatus.BLOCKED
    assert map_legacy_review_decision("PASS").grants_authority is False

    with pytest.raises(CompatibilityError):
        map_legacy_review_decision("AUTO_PUBLISH")


def test_work_task_accepts_legacy_ready_and_enforces_id_isolation() -> None:
    sm = TaskStateMachine("DY-WORK-0001", TaskKind.WORK, initial_status="READY", revision=1)
    assert sm.status == TaskStatus.PENDING

    with pytest.raises(IdentifierIsolationError):
        TaskStateMachine("DY-DEV-001-02", TaskKind.WORK)
    with pytest.raises(IdentifierIsolationError):
        TaskStateMachine("DY-WORK-0001", TaskKind.ENGINEERING)


def test_legal_engineering_lifecycle_end_to_end() -> None:
    sm = TaskStateMachine("DY-DEV-001-02", TaskKind.ENGINEERING)
    _advance_to_review_pending(sm)
    assert sm.status == TaskStatus.REVIEW_PENDING

    formal_pass = ReviewRecord(
        review_id="formal:rev-001",
        task_id="DY-DEV-001-02",
        revision=1,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.FORMAL,
        findings=("Independent review passed.",),
    )
    assert formal_pass.remote_identity_verified is False  # local logic check only
    sm.apply_review(formal_pass)
    assert sm.status == TaskStatus.APPROVED
    assert sm.has_valid_formal_approval() is True

    sm.transition(TaskStatus.COMPLETED, ActorRole.OPERATIONS_REVIEWER, "close engineering task")
    assert sm.status == TaskStatus.COMPLETED


def test_illegal_transitions_and_self_approval_blocked() -> None:
    sm = TaskStateMachine("DY-DEV-001-02", TaskKind.ENGINEERING)

    # Cannot skip CLAIMED
    with pytest.raises(InvalidTransitionError):
        sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR)

    # Cannot jump directly to APPROVED
    with pytest.raises(InvalidTransitionError):
        sm.transition(TaskStatus.APPROVED, ActorRole.OPERATIONS_REVIEWER)

    _advance_to_review_pending(sm)

    # Cannot bypass apply_review() to reach APPROVED
    with pytest.raises(InvalidTransitionError):
        sm.transition(TaskStatus.APPROVED, ActorRole.OPERATIONS_REVIEWER)

    # Executor (Antigravity) cannot self-approve
    self_approve = ReviewRecord(
        review_id="formal:self-001",
        task_id="DY-DEV-001-02",
        revision=1,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.EXECUTOR,
        namespace=ReviewNamespace.FORMAL,
    )
    with pytest.raises(UnauthorizedActorError):
        sm.apply_review(self_approve)


def test_blocked_recovery_only_returns_to_legal_prior_state() -> None:
    sm = TaskStateMachine("DY-DEV-001-02", TaskKind.ENGINEERING)
    sm.transition(TaskStatus.CLAIMED, ActorRole.EXECUTOR)
    sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR)
    sm.transition(TaskStatus.BLOCKED, ActorRole.EXECUTOR, "external blocker")

    # Cannot unblock directly to APPROVED or skip ahead to REVIEW_PENDING
    with pytest.raises(InvalidTransitionError):
        sm.transition(TaskStatus.APPROVED, ActorRole.OPERATIONS_REVIEWER)
    with pytest.raises(InvalidTransitionError):
        sm.transition(TaskStatus.REVIEW_PENDING, ActorRole.EXECUTOR)

    # Must resume prior legal state PRODUCING
    sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, "blocker resolved")
    assert sm.status == TaskStatus.PRODUCING


def test_rejected_is_strict_terminal_state() -> None:
    sm = TaskStateMachine("DY-DEV-001-02", TaskKind.ENGINEERING)
    _advance_to_review_pending(sm)

    reject_review = ReviewRecord(
        review_id="formal:rej-001",
        task_id="DY-DEV-001-02",
        revision=1,
        decision=ReviewDecision.REJECT,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.FORMAL,
        findings=("Rejected; requires new authorized project.",),
    )
    sm.apply_review(reject_review)
    assert sm.status == TaskStatus.REJECTED

    for target in (
        TaskStatus.PENDING,
        TaskStatus.CLAIMED,
        TaskStatus.PRODUCING,
        TaskStatus.REVISION_REQUIRED,
        TaskStatus.APPROVED,
        TaskStatus.COMPLETED,
    ):
        with pytest.raises(InvalidTransitionError):
            sm.transition(target, ActorRole.OPERATIONS_REVIEWER, new_revision=2)


def test_rework_requires_revision_increment_and_invalidates_prior_reviews() -> None:
    sm = TaskStateMachine("DY-DEV-001-02", TaskKind.ENGINEERING, revision=1)
    _advance_to_review_pending(sm)

    revise_v1 = ReviewRecord(
        review_id="formal:revise-v1",
        task_id="DY-DEV-001-02",
        revision=1,
        decision=ReviewDecision.REVISE,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.FORMAL,
        findings=("Fix edge case and increment revision.",),
    )
    sm.apply_review(revise_v1)
    assert sm.status == TaskStatus.REVISION_REQUIRED
    assert len(sm.current_valid_reviews()) == 1

    # Rework without incrementing revision MUST fail
    with pytest.raises(RevisionIntegrityError):
        sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR)
    with pytest.raises(RevisionIntegrityError):
        sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, new_revision=1)
    with pytest.raises(RevisionIntegrityError):
        sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, new_revision=3)

    # Rework with revision=2 succeeds and invalidates revision 1 reviews
    sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, "rework v2", new_revision=2)
    assert sm.revision == 2
    assert sm.status == TaskStatus.PRODUCING
    assert len(sm.current_valid_reviews()) == 0
    assert len(sm.invalidated_reviews) == 1
    assert sm.invalidated_reviews[0].review_id == "formal:revise-v1"

    sm.transition(TaskStatus.TECH_QA, ActorRole.EXECUTOR)
    sm.transition(TaskStatus.REVIEW_PENDING, ActorRole.EXECUTOR)

    # Stale revision 1 PASS review MUST be rejected on revision 2
    stale_pass = ReviewRecord(
        review_id="formal:stale-pass-v1",
        task_id="DY-DEV-001-02",
        revision=1,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.FORMAL,
    )
    with pytest.raises(RevisionIntegrityError):
        sm.apply_review(stale_pass)

    # Fresh revision 2 formal PASS succeeds
    fresh_pass = ReviewRecord(
        review_id="formal:pass-v2",
        task_id="DY-DEV-001-02",
        revision=2,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.FORMAL,
    )
    sm.apply_review(fresh_pass)
    assert sm.status == TaskStatus.APPROVED
    assert sm.has_valid_formal_approval() is True


def test_simulated_review_strictly_isolated_from_formal_and_publishing() -> None:
    # Wrong namespace prefix rejected immediately
    with pytest.raises(SimulatedReviewIsolationError):
        ReviewRecord(
            review_id="formal:bad-prefix",
            task_id="DY-WORK-0001",
            revision=1,
            decision=ReviewDecision.PASS,
            reviewer_role=ActorRole.OPERATIONS_REVIEWER,
            namespace=ReviewNamespace.SIMULATED,
        )

    sm = TaskStateMachine("DY-WORK-0001", TaskKind.WORK, initial_status="READY")
    _advance_to_review_pending(sm)

    sim_pass = ReviewRecord(
        review_id="sim:preview-001",
        task_id="DY-WORK-0001",
        revision=1,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.SIMULATED,
    )
    # Default apply_review strictly rejects simulated PASS from granting APPROVED
    with pytest.raises(SimulatedReviewIsolationError):
        sm.apply_review(sim_pass)
    assert sm.status == TaskStatus.REVIEW_PENDING

    # Even in explicit preview mode, simulated PASS NEVER counts as formal approval or publish auth
    sm.apply_review(sim_pass, allow_simulated_state_preview=True)
    assert sm.status == TaskStatus.APPROVED
    assert sm.has_valid_formal_approval() is False
    with pytest.raises(SimulatedReviewIsolationError):
        sm.request_publish_readiness(ActorRole.OPERATIONS_REVIEWER)


def test_publishing_is_disabled_by_default_and_approved_not_publish_ready() -> None:
    default_cfg = RuntimeSafetyConfig()
    assert default_cfg.production_enabled is False
    assert default_cfg.review_enabled is False
    assert default_cfg.publishing_enabled is False
    assert default_cfg.analytics_enabled is False

    sm = TaskStateMachine(
        "DY-WORK-0001",
        TaskKind.WORK,
        initial_status="READY",
        safety_config=default_cfg,
    )
    _advance_to_review_pending(sm)
    formal_pass = ReviewRecord(
        review_id="formal:work-pass-001",
        task_id="DY-WORK-0001",
        revision=1,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.FORMAL,
    )
    sm.apply_review(formal_pass)
    assert sm.status == TaskStatus.APPROVED

    # APPROVED does NOT equal PUBLISH_READY; publishing transitions strictly blocked
    with pytest.raises(PublishingDisabledError):
        sm.transition(TaskStatus.PUBLISH_READY, ActorRole.OPERATIONS_REVIEWER)
    with pytest.raises(PublishingDisabledError):
        sm.transition(TaskStatus.PUBLISHED, ActorRole.OPERATIONS_REVIEWER)
    with pytest.raises(PublishingDisabledError):
        sm.request_publish_readiness(ActorRole.OPERATIONS_REVIEWER)

    # Even if a caller attempts publishing_enabled=True in Stage 2, hard lock blocks publishing
    unsafe_cfg = RuntimeSafetyConfig(publishing_enabled=True)
    sm2 = TaskStateMachine("DY-WORK-0002", TaskKind.WORK, safety_config=unsafe_cfg)
    _advance_to_review_pending(sm2)
    sm2.apply_review(
        ReviewRecord(
            review_id="formal:work-pass-002",
            task_id="DY-WORK-0002",
            revision=1,
            decision=ReviewDecision.PASS,
            reviewer_role=ActorRole.OPERATIONS_REVIEWER,
            namespace=ReviewNamespace.FORMAL,
        )
    )
    with pytest.raises(PublishingDisabledError):
        sm2.request_publish_readiness(ActorRole.OPERATIONS_REVIEWER)

    # Work task also cannot skip verified publishing by jumping APPROVED -> COMPLETED
    with pytest.raises(InvalidTransitionError):
        sm.transition(TaskStatus.COMPLETED, ActorRole.OPERATIONS_REVIEWER)
