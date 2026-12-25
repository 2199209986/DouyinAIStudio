"""Unit, negative, boundary, and recovery tests for TaskStateMachine (DY-DEV-001-02-R1 V1.0)."""

from __future__ import annotations

import pytest

from core.safety import PublishingDisabledError, RuntimeSafetyConfig
from core.schema_validator import IdentifierIsolationError
from core.state_machine import (
    ActorRole,
    BlockContext,
    CompatibilityError,
    InstanceMode,
    InvalidTransitionError,
    ReadOnlySnapshotError,
    ReviewDecision,
    ReviewNamespace,
    ReviewRecord,
    RevisionIntegrityError,
    SimulatedReviewIsolationError,
    TaskKind,
    TaskStateMachine,
    TaskStatus,
    UnauthorizedActorError,
    UnauthorizedStateConstructionError,
    map_legacy_review_decision,
    map_legacy_status,
)


def _advance_to_review_pending(sm: TaskStateMachine) -> None:
    sm.transition(TaskStatus.CLAIMED, ActorRole.EXECUTOR, "claim")
    sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, "start")
    sm.transition(TaskStatus.TECH_QA, ActorRole.EXECUTOR, "self-check")
    sm.transition(TaskStatus.REVIEW_PENDING, ActorRole.EXECUTOR, "submit")


# =====================================================================
# Preserved original 11 state-machine tests (hardened to R1 security)
# =====================================================================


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
    assert sm.mode == InstanceMode.LIVE_EXECUTABLE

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
        sm.transition(TaskStatus.REVIEW_PENDING, ActorRole.OPERATIONS_REVIEWER)

    # Executor cannot unilaterally unblock (P0-03)
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, "unauthorized unblock")

    # Operations reviewer resumes prior legal state PRODUCING
    sm.transition(TaskStatus.PRODUCING, ActorRole.OPERATIONS_REVIEWER, "blocker resolved")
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
    history_before = sm.history

    # ALL simulated decisions (PASS/REVISE/REJECT/BLOCKED) rejected by apply_review() with zero mutation
    for dec in (
        ReviewDecision.PASS,
        ReviewDecision.REVISE,
        ReviewDecision.REJECT,
        ReviewDecision.BLOCKED,
    ):
        sim_rec = ReviewRecord(
            review_id=f"sim:{dec.value.lower()}-001",
            task_id="DY-WORK-0001",
            revision=1,
            decision=dec,
            reviewer_role=ActorRole.OPERATIONS_REVIEWER,
            namespace=ReviewNamespace.SIMULATED,
        )
        with pytest.raises(SimulatedReviewIsolationError):
            sm.apply_review(sim_rec)
        assert sm.status == TaskStatus.REVIEW_PENDING
        assert sm.current_valid_reviews() == ()
        assert sm.invalidated_reviews == ()
        assert sm.history == history_before
        assert sm.has_valid_formal_approval() is False

    # Pure side-effect-free simulation preview works without mutating formal state
    sim_pass = ReviewRecord(
        review_id="sim:preview-pass-001",
        task_id="DY-WORK-0001",
        revision=1,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.SIMULATED,
    )
    preview = sm.simulate_review_preview(sim_pass)
    assert preview.projected_status == TaskStatus.APPROVED
    assert preview.current_formal_status == TaskStatus.REVIEW_PENDING
    assert preview.formal_state_mutated is False
    assert preview.grants_authority is False
    assert preview.grants_publish_authority is False
    # Formal state still untouched
    assert sm.status == TaskStatus.REVIEW_PENDING
    assert sm.history == history_before
    assert sm.has_valid_formal_approval() is False
    with pytest.raises(InvalidTransitionError):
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


# =====================================================================
# DY-DEV-001-02-R1 Dedicated Negative, Boundary & Recovery Tests
# =====================================================================


def test_p0_02_formal_review_rejected_in_simulate_preview_and_simulated_never_mutates_history() -> None:
    sm = TaskStateMachine("DY-DEV-001-02", TaskKind.ENGINEERING)
    _advance_to_review_pending(sm)
    formal_pass = ReviewRecord(
        review_id="formal:not-sim",
        task_id="DY-DEV-001-02",
        revision=1,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.FORMAL,
    )
    with pytest.raises(SimulatedReviewIsolationError):
        sm.simulate_review_preview(formal_pass)

    # Simulated REJECT / REVISE / BLOCKED preview never mutates formal REVIEW_PENDING state
    for dec, expected in (
        (ReviewDecision.REVISE, TaskStatus.REVISION_REQUIRED),
        (ReviewDecision.REJECT, TaskStatus.REJECTED),
        (ReviewDecision.BLOCKED, TaskStatus.BLOCKED),
    ):
        sim_rec = ReviewRecord(
            review_id=f"sim:prev-{dec.value.lower()}",
            task_id="DY-DEV-001-02",
            revision=1,
            decision=dec,
            reviewer_role=ActorRole.OPERATIONS_REVIEWER,
            namespace=ReviewNamespace.SIMULATED,
        )
        p = sm.simulate_review_preview(sim_rec)
        assert p.projected_status == expected
        assert p.formal_state_mutated is False
        assert sm.status == TaskStatus.REVIEW_PENDING
        assert sm.current_valid_reviews() == ()


def test_p0_03_role_transition_matrix_enforced_and_unknown_roles_rejected() -> None:
    sm = TaskStateMachine("DY-DEV-001-02", TaskKind.ENGINEERING)

    # Unknown / raw string / None roles strictly rejected
    for bad_role in ("ChatGPT", "Admin", "", None, 123):
        with pytest.raises(UnauthorizedActorError):
            sm.transition(TaskStatus.CLAIMED, bad_role)  # type: ignore[arg-type]

    # Operations reviewer & ProjectOwner cannot claim or produce
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.CLAIMED, ActorRole.OPERATIONS_REVIEWER)
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.CLAIMED, ActorRole.PROJECT_OWNER)

    # Executor claims, but cannot cancel
    sm.transition(TaskStatus.CLAIMED, ActorRole.EXECUTOR)
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.CANCELLED, ActorRole.EXECUTOR)

    # Reviewer cannot drive PRODUCING / TECH_QA / REVIEW_PENDING
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.PRODUCING, ActorRole.OPERATIONS_REVIEWER)
    sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR)
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.TECH_QA, ActorRole.PROJECT_OWNER)
    sm.transition(TaskStatus.TECH_QA, ActorRole.EXECUTOR)
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.REVIEW_PENDING, ActorRole.OPERATIONS_REVIEWER)
    sm.transition(TaskStatus.REVIEW_PENDING, ActorRole.EXECUTOR)

    # Executor cannot block a REVIEW_PENDING task or close an APPROVED task
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.BLOCKED, ActorRole.EXECUTOR)

    sm.apply_review(
        ReviewRecord(
            review_id="formal:pass-role-test",
            task_id="DY-DEV-001-02",
            revision=1,
            decision=ReviewDecision.PASS,
            reviewer_role=ActorRole.OPERATIONS_REVIEWER,
            namespace=ReviewNamespace.FORMAL,
        )
    )
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.COMPLETED, ActorRole.EXECUTOR)
    with pytest.raises(UnauthorizedActorError):
        sm.transition(TaskStatus.BLOCKED, ActorRole.EXECUTOR)
    sm.transition(TaskStatus.COMPLETED, ActorRole.PROJECT_OWNER, "owner accepted")
    assert sm.status == TaskStatus.COMPLETED


def test_p1_04_blocked_without_trusted_context_default_denied() -> None:
    # Restored BLOCKED without BlockContext -> recovery default-denied
    sm_no_ctx = TaskStateMachine.restore_for_execution(
        "DY-DEV-001-02",
        TaskKind.ENGINEERING,
        TaskStatus.BLOCKED,
        revision=1,
        recovery_authorized_by=ActorRole.OPERATIONS_REVIEWER,
        block_context=None,
    )
    for target in (
        TaskStatus.PENDING,
        TaskStatus.CLAIMED,
        TaskStatus.PRODUCING,
        TaskStatus.TECH_QA,
        TaskStatus.REVIEW_PENDING,
        TaskStatus.REVISION_REQUIRED,
    ):
        with pytest.raises(InvalidTransitionError):
            sm_no_ctx.transition(target, ActorRole.OPERATIONS_REVIEWER)

    # Restored BLOCKED with untrusted BlockContext -> recovery default-denied
    untrusted_ctx = BlockContext(prior_status=TaskStatus.PRODUCING, reason="unverified", trusted=False)
    sm_untrusted = TaskStateMachine.restore_for_execution(
        "DY-DEV-001-02",
        TaskKind.ENGINEERING,
        TaskStatus.BLOCKED,
        revision=1,
        recovery_authorized_by=ActorRole.PROJECT_OWNER,
        block_context=untrusted_ctx,
    )
    with pytest.raises(InvalidTransitionError):
        sm_untrusted.transition(TaskStatus.PRODUCING, ActorRole.PROJECT_OWNER)

    # Cancellation by Operations/Owner remains legal when unrecoverable
    sm_untrusted.transition(TaskStatus.CANCELLED, ActorRole.PROJECT_OWNER, "cancel unrecoverable block")
    assert sm_untrusted.status == TaskStatus.CANCELLED


def test_p1_04_post_approval_blocked_forces_revision_increment_and_fresh_review() -> None:
    sm = TaskStateMachine("DY-DEV-001-02", TaskKind.ENGINEERING, revision=1)
    _advance_to_review_pending(sm)
    sm.apply_review(
        ReviewRecord(
            review_id="formal:pass-v1",
            task_id="DY-DEV-001-02",
            revision=1,
            decision=ReviewDecision.PASS,
            reviewer_role=ActorRole.OPERATIONS_REVIEWER,
            namespace=ReviewNamespace.FORMAL,
        )
    )
    assert sm.status == TaskStatus.APPROVED
    assert sm.has_valid_formal_approval() is True

    # Post-approval compliance/risk block raised by Operations Reviewer
    sm.transition(TaskStatus.BLOCKED, ActorRole.OPERATIONS_REVIEWER, "post-approval compliance hold")
    assert sm.status == TaskStatus.BLOCKED
    assert sm.block_context is not None
    assert sm.block_context.prior_status == TaskStatus.APPROVED

    # Cannot jump back to APPROVED, PRODUCING, or REVIEW_PENDING directly
    for illegal_target in (
        TaskStatus.APPROVED,
        TaskStatus.PRODUCING,
        TaskStatus.REVIEW_PENDING,
        TaskStatus.PENDING,
    ):
        with pytest.raises(InvalidTransitionError):
            sm.transition(illegal_target, ActorRole.OPERATIONS_REVIEWER)

    # Safe recovery ONLY via BLOCKED -> REVISION_REQUIRED, invalidating prior approval
    sm.transition(
        TaskStatus.REVISION_REQUIRED,
        ActorRole.OPERATIONS_REVIEWER,
        "route post-approval block to rework",
    )
    assert sm.status == TaskStatus.REVISION_REQUIRED
    assert sm.has_valid_formal_approval() is False
    assert len(sm.invalidated_reviews) == 1
    assert sm.invalidated_reviews[0].review_id == "formal:pass-v1"

    # Rework MUST increment revision to 2 and complete fresh review before APPROVED/COMPLETED
    with pytest.raises(RevisionIntegrityError):
        sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, new_revision=1)
    sm.transition(TaskStatus.PRODUCING, ActorRole.EXECUTOR, "rework after post-approval block", new_revision=2)
    sm.transition(TaskStatus.TECH_QA, ActorRole.EXECUTOR)
    sm.transition(TaskStatus.REVIEW_PENDING, ActorRole.EXECUTOR)
    sm.apply_review(
        ReviewRecord(
            review_id="formal:pass-v2",
            task_id="DY-DEV-001-02",
            revision=2,
            decision=ReviewDecision.PASS,
            reviewer_role=ActorRole.OPERATIONS_REVIEWER,
            namespace=ReviewNamespace.FORMAL,
        )
    )
    sm.transition(TaskStatus.COMPLETED, ActorRole.OPERATIONS_REVIEWER)
    assert sm.status == TaskStatus.COMPLETED
    assert sm.revision == 2


def test_p1_05_arbitrary_state_construction_rejected_and_historical_import_readonly() -> None:
    # Direct construction in non-PENDING states MUST be rejected
    for forbidden in (
        TaskStatus.CLAIMED,
        TaskStatus.PRODUCING,
        TaskStatus.TECH_QA,
        TaskStatus.REVIEW_PENDING,
        TaskStatus.APPROVED,
        TaskStatus.BLOCKED,
        TaskStatus.REVISION_REQUIRED,
        TaskStatus.COMPLETED,
        "DELIVERED",
        "REVIEWING",
        "ARCHIVED",
    ):
        with pytest.raises(UnauthorizedStateConstructionError):
            TaskStateMachine("DY-WORK-0001", TaskKind.WORK, initial_status=forbidden)

    # Historical import supports reading legacy/canonical states strictly read-only
    snap = TaskStateMachine.from_historical_snapshot(
        "DY-WORK-0001",
        TaskKind.WORK,
        snapshot_status="DELIVERED",
        revision=2,
    )
    assert snap.mode == InstanceMode.READ_ONLY_IMPORT
    assert snap.is_read_only is True
    assert snap.status == TaskStatus.TECH_QA
    assert snap.revision == 2

    # ALL mutations & reviews on read-only snapshot strictly rejected
    with pytest.raises(ReadOnlySnapshotError):
        snap.transition(TaskStatus.REVIEW_PENDING, ActorRole.EXECUTOR)
    with pytest.raises(ReadOnlySnapshotError):
        snap.request_publish_readiness(ActorRole.OPERATIONS_REVIEWER)

    approved_snap = TaskStateMachine.from_historical_snapshot(
        "DY-DEV-001-02",
        TaskKind.ENGINEERING,
        snapshot_status=TaskStatus.APPROVED,
        revision=1,
    )
    with pytest.raises(ReadOnlySnapshotError):
        approved_snap.transition(TaskStatus.COMPLETED, ActorRole.OPERATIONS_REVIEWER)


def test_p1_05_authorized_recovery_boundary() -> None:
    # Executor cannot authorize mid-lifecycle recovery
    with pytest.raises(UnauthorizedActorError):
        TaskStateMachine.restore_for_execution(
            "DY-DEV-001-02",
            TaskKind.ENGINEERING,
            TaskStatus.PRODUCING,
            revision=1,
            recovery_authorized_by=ActorRole.EXECUTOR,
        )

    # Cannot restore terminal state (REJECTED) for execution
    with pytest.raises(UnauthorizedStateConstructionError):
        TaskStateMachine.restore_for_execution(
            "DY-DEV-001-02",
            TaskKind.ENGINEERING,
            TaskStatus.REJECTED,
            revision=1,
            recovery_authorized_by=ActorRole.PROJECT_OWNER,
        )

    # Restoring APPROVED without formal PASS review record still blocks completion
    restored_no_rev = TaskStateMachine.restore_for_execution(
        "DY-DEV-001-02",
        TaskKind.ENGINEERING,
        TaskStatus.APPROVED,
        revision=1,
        recovery_authorized_by=ActorRole.OPERATIONS_REVIEWER,
    )
    assert restored_no_rev.mode == InstanceMode.RECOVERED_AUTHORIZED
    assert restored_no_rev.has_valid_formal_approval() is False
    with pytest.raises(SimulatedReviewIsolationError):
        restored_no_rev.transition(TaskStatus.COMPLETED, ActorRole.OPERATIONS_REVIEWER)

    # Restoring with simulated review record strictly rejected
    sim_rev = ReviewRecord(
        review_id="sim:forged-restore",
        task_id="DY-DEV-001-02",
        revision=1,
        decision=ReviewDecision.PASS,
        reviewer_role=ActorRole.OPERATIONS_REVIEWER,
        namespace=ReviewNamespace.SIMULATED,
    )
    with pytest.raises(SimulatedReviewIsolationError):
        TaskStateMachine.restore_for_execution(
            "DY-DEV-001-02",
            TaskKind.ENGINEERING,
            TaskStatus.APPROVED,
            revision=1,
            recovery_authorized_by=ActorRole.OPERATIONS_REVIEWER,
            formal_reviews=(sim_rev,),
        )
