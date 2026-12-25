"""Task protocol compatibility layer and state machine (DY-DEV-001-02 V1.0).

Implements the approved rulings in DY-COMPATIBILITY-001 and DY-DEV-001-02:
- Engineering main flow: PENDING -> CLAIMED -> PRODUCING -> TECH_QA -> REVIEW_PENDING -> APPROVED -> COMPLETED
- Exception / terminal states: BLOCKED, FAILED, REVISION_REQUIRED, CANCELLED, REJECTED, PUBLISH_UNKNOWN
- REJECTED is a strict terminal state; re-initiation requires a brand-new authorized task.
- Legacy status/decision compatibility mapping is read-only and NEVER grants authority.
- Rework (REVISION_REQUIRED -> PRODUCING) MUST increment revision and invalidate all prior reviews.
- Simulated reviews and formal reviews use strictly separated namespaces; simulated reviews can
  NEVER satisfy formal review approval or grant publish authorization.
- APPROVED does NOT equal PUBLISH_READY; all publishing transitions are disabled in Stage 2.
- Reviewer role verification is local state-machine logic only and does NOT claim remote GitHub identity auth.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping

from .safety import PublishingDisabledError, RuntimeSafetyConfig
from .schema_validator import validate_engineering_task_id, validate_work_id


class StateMachineError(ValueError):
    """Base error for state machine violations."""


class CompatibilityError(StateMachineError):
    """Raised when a legacy status or decision is unknown, ambiguous, or non-executable."""


class InvalidTransitionError(StateMachineError):
    """Raised on any illegal state transition or terminal-state mutation."""


class UnauthorizedActorError(PermissionError):
    """Raised when an actor attempts a transition outside its local role boundary."""


class SimulatedReviewIsolationError(PermissionError):
    """Raised when a simulated review attempts to cross into formal approval/publish paths."""


class RevisionIntegrityError(StateMachineError):
    """Raised when rework fails to increment revision or uses an invalidated prior review."""


class TaskKind(str, Enum):
    ENGINEERING = "engineering"
    WORK = "work"


class ActorRole(str, Enum):
    OPERATIONS_REVIEWER = "ChatGPT"
    EXECUTOR = "Antigravity"
    PROJECT_OWNER = "ProjectOwner"


class TaskStatus(str, Enum):
    # Canonical main states
    PENDING = "PENDING"
    CLAIMED = "CLAIMED"
    PRODUCING = "PRODUCING"
    TECH_QA = "TECH_QA"
    REVIEW_PENDING = "REVIEW_PENDING"
    APPROVED = "APPROVED"
    PUBLISH_READY = "PUBLISH_READY"
    PUBLISHED = "PUBLISHED"
    ANALYZING = "ANALYZING"
    COMPLETED = "COMPLETED"
    # Exception & terminal states
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    REVISION_REQUIRED = "REVISION_REQUIRED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    PUBLISH_UNKNOWN = "PUBLISH_UNKNOWN"


class ReviewNamespace(str, Enum):
    FORMAL = "formal"
    SIMULATED = "simulated"


class ReviewDecision(str, Enum):
    PASS = "PASS"
    REVISE = "REVISE"
    REJECT = "REJECT"
    BLOCKED = "BLOCKED"


TERMINAL_STATES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.COMPLETED,
        TaskStatus.CANCELLED,
        TaskStatus.REJECTED,
    }
)

PUBLISHING_STATES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.PUBLISH_READY,
        TaskStatus.PUBLISHED,
        TaskStatus.ANALYZING,
        TaskStatus.PUBLISH_UNKNOWN,
    }
)

# Read-only legacy compatibility table per DY-COMPATIBILITY-001
LEGACY_STATUS_MAP: Mapping[str, TaskStatus] = {
    "READY": TaskStatus.PENDING,
    "DELIVERED": TaskStatus.TECH_QA,
    "REVIEWING": TaskStatus.REVIEW_PENDING,
    "ARCHIVED": TaskStatus.COMPLETED,
    "REVISE": TaskStatus.REVISION_REQUIRED,
    "UNKNOWN": TaskStatus.PUBLISH_UNKNOWN,
}

# Legacy statuses explicitly recognized as non-executable or sub-flow (never mapped to ready/success)
LEGACY_NON_EXECUTABLE_STATUSES: Mapping[str, str] = {
    "PLANNING": "Legacy PLANNING is a preparation stage and cannot be mapped to executable PENDING.",
    "PUBLISHING": "Legacy PUBLISHING is a publishing sub-flow and must never map to PUBLISHED/success.",
    "PLATFORM_REVIEW": "Legacy PLATFORM_REVIEW is a platform sub-flow and must never map to PUBLISHED/success.",
}

LEGACY_DECISION_TO_STATUS: Mapping[str, TaskStatus] = {
    "PASS": TaskStatus.APPROVED,
    "REVISE": TaskStatus.REVISION_REQUIRED,
    "REJECT": TaskStatus.REJECTED,
    "BLOCKED": TaskStatus.BLOCKED,
}

# Allowed transitions for non-publishing tasks (all publishing transitions excluded / hard-locked)
ALLOWED_TRANSITIONS: Mapping[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset(
        {TaskStatus.CLAIMED, TaskStatus.BLOCKED, TaskStatus.CANCELLED}
    ),
    TaskStatus.CLAIMED: frozenset(
        {TaskStatus.PRODUCING, TaskStatus.BLOCKED, TaskStatus.FAILED, TaskStatus.CANCELLED}
    ),
    TaskStatus.PRODUCING: frozenset(
        {TaskStatus.TECH_QA, TaskStatus.BLOCKED, TaskStatus.FAILED, TaskStatus.CANCELLED}
    ),
    TaskStatus.TECH_QA: frozenset(
        {
            TaskStatus.REVIEW_PENDING,
            TaskStatus.REVISION_REQUIRED,
            TaskStatus.BLOCKED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.REVIEW_PENDING: frozenset(
        {
            TaskStatus.APPROVED,
            TaskStatus.REVISION_REQUIRED,
            TaskStatus.REJECTED,
            TaskStatus.BLOCKED,
        }
    ),
    TaskStatus.APPROVED: frozenset(
        {
            # Non-publishing engineering tasks may complete after approval.
            # Work publishing (APPROVED -> PUBLISH_READY) is intentionally blocked in Stage 2.
            TaskStatus.COMPLETED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.REVISION_REQUIRED: frozenset(
        {TaskStatus.PRODUCING, TaskStatus.BLOCKED, TaskStatus.CANCELLED}
    ),
    TaskStatus.BLOCKED: frozenset(
        {
            # Only recoverable to a valid prior non-approved state (never directly to APPROVED/PUBLISHED)
            TaskStatus.PENDING,
            TaskStatus.CLAIMED,
            TaskStatus.PRODUCING,
            TaskStatus.TECH_QA,
            TaskStatus.REVIEW_PENDING,
            TaskStatus.REVISION_REQUIRED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.FAILED: frozenset({TaskStatus.REVISION_REQUIRED, TaskStatus.CANCELLED}),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
    TaskStatus.REJECTED: frozenset(),
    TaskStatus.PUBLISH_READY: frozenset(),
    TaskStatus.PUBLISHED: frozenset(),
    TaskStatus.ANALYZING: frozenset(),
    TaskStatus.PUBLISH_UNKNOWN: frozenset(),
}

# States allowed as recovery targets when unblocking a BLOCKED task
VALID_UNBLOCK_STATES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.PENDING,
        TaskStatus.CLAIMED,
        TaskStatus.PRODUCING,
        TaskStatus.TECH_QA,
        TaskStatus.REVIEW_PENDING,
        TaskStatus.REVISION_REQUIRED,
    }
)


@dataclass(frozen=True)
class CompatibilityMappingResult:
    """Result of mapping a legacy status/decision to canonical state.

    grants_authority is strictly False: compatibility translation NEVER authorizes
    execution, review approval, or publishing.
    """

    source_value: str
    canonical_status: TaskStatus
    is_legacy: bool
    grants_authority: bool = False


@dataclass(frozen=True)
class ReviewRecord:
    """Immutable review verdict record with namespace isolation.

    Note: reviewer_role is a local logic check only and does NOT constitute
    remote GitHub cryptographic or account-permission identity verification.
    """

    review_id: str
    task_id: str
    revision: int
    decision: ReviewDecision
    reviewer_role: ActorRole
    namespace: ReviewNamespace
    findings: tuple[str, ...] = field(default_factory=tuple)
    review_commit: str | None = None
    remote_identity_verified: bool = False

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise RevisionIntegrityError("Review revision must be >= 1.")
        if self.namespace == ReviewNamespace.SIMULATED:
            if not self.review_id.startswith("sim:"):
                raise SimulatedReviewIsolationError(
                    "Simulated review_id must reside in the 'sim:' namespace."
                )
        elif self.namespace == ReviewNamespace.FORMAL:
            if not self.review_id.startswith("formal:"):
                raise SimulatedReviewIsolationError(
                    "Formal review_id must reside in the 'formal:' namespace."
                )

    @property
    def is_simulated(self) -> bool:
        return self.namespace == ReviewNamespace.SIMULATED


@dataclass(frozen=True)
class TransitionEvent:
    """Audit log entry for every accepted state transition."""

    from_status: TaskStatus
    to_status: TaskStatus
    actor_role: ActorRole
    revision: int
    note: str
    review_id: str | None = None
    review_namespace: ReviewNamespace | None = None


def map_legacy_status(raw_status: str) -> CompatibilityMappingResult:
    """Map legacy DY-WORKFLOW-001 / Schema V1.0 status to canonical TaskStatus.

    Strictly read-only compatibility translation:
    - Unknown or ambiguous values are rejected.
    - PLANNING / PUBLISHING / PLATFORM_REVIEW are rejected as non-executable/sub-flow.
    - grants_authority is always False.
    """
    if not isinstance(raw_status, str) or not raw_status.strip():
        raise CompatibilityError("Status must be a non-empty string.")
    normalized = raw_status.strip()
    if normalized != raw_status:
        raise CompatibilityError(
            f"Ambiguous status with surrounding whitespace: '{raw_status}'."
        )
    if normalized in LEGACY_NON_EXECUTABLE_STATUSES:
        raise CompatibilityError(LEGACY_NON_EXECUTABLE_STATUSES[normalized])
    if normalized in LEGACY_STATUS_MAP:
        return CompatibilityMappingResult(
            source_value=normalized,
            canonical_status=LEGACY_STATUS_MAP[normalized],
            is_legacy=True,
            grants_authority=False,
        )
    try:
        canonical = TaskStatus(normalized)
    except ValueError as exc:
        raise CompatibilityError(f"Unknown task status: '{normalized}'.") from exc
    return CompatibilityMappingResult(
        source_value=normalized,
        canonical_status=canonical,
        is_legacy=False,
        grants_authority=False,
    )


def map_legacy_review_decision(raw_decision: str) -> CompatibilityMappingResult:
    """Map review.schema.json decision enum to canonical target state.

    Mapping NEVER automatically grants approval; it only translates the verdict token.
    """
    if not isinstance(raw_decision, str) or raw_decision not in LEGACY_DECISION_TO_STATUS:
        raise CompatibilityError(f"Unknown or invalid review decision: '{raw_decision}'.")
    return CompatibilityMappingResult(
        source_value=raw_decision,
        canonical_status=LEGACY_DECISION_TO_STATUS[raw_decision],
        is_legacy=True,
        grants_authority=False,
    )


class TaskStateMachine:
    """Deterministic state machine with compatibility intake, rework revisioning,
    review namespace isolation, and default-deny publishing protection."""

    def __init__(
        self,
        task_id: str,
        task_kind: TaskKind,
        initial_status: str | TaskStatus = TaskStatus.PENDING,
        revision: int = 1,
        safety_config: RuntimeSafetyConfig | None = None,
    ) -> None:
        if task_kind == TaskKind.WORK:
            validate_work_id(task_id)
        elif task_kind == TaskKind.ENGINEERING:
            validate_engineering_task_id(task_id)
        else:
            raise StateMachineError(f"Unsupported task_kind: {task_kind}")

        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise RevisionIntegrityError("revision must be an integer >= 1.")

        if isinstance(initial_status, TaskStatus):
            resolved_status = initial_status
        else:
            resolved_status = map_legacy_status(initial_status).canonical_status

        if resolved_status in PUBLISHING_STATES:
            raise PublishingDisabledError(
                f"Cannot initialize task in publishing state '{resolved_status.value}' during Stage 2."
            )
        if task_kind == TaskKind.ENGINEERING and resolved_status in PUBLISHING_STATES:
            raise InvalidTransitionError(
                "Engineering tasks do not support publishing states."
            )

        self.task_id: str = task_id
        self.task_kind: TaskKind = task_kind
        self.status: TaskStatus = resolved_status
        self.revision: int = revision
        self.safety_config: RuntimeSafetyConfig = safety_config or RuntimeSafetyConfig()
        self._last_non_blocked_status: TaskStatus | None = (
            None if resolved_status == TaskStatus.BLOCKED else resolved_status
        )
        self._active_reviews: dict[int, list[ReviewRecord]] = {}
        self._invalidated_reviews: list[ReviewRecord] = []
        self._history: list[TransitionEvent] = []

    @property
    def history(self) -> tuple[TransitionEvent, ...]:
        return tuple(self._history)

    @property
    def invalidated_reviews(self) -> tuple[ReviewRecord, ...]:
        return tuple(self._invalidated_reviews)

    def current_valid_reviews(self) -> tuple[ReviewRecord, ...]:
        """Return reviews bound strictly to the current active revision."""
        return tuple(self._active_reviews.get(self.revision, ()))

    def has_valid_formal_approval(self) -> bool:
        """True iff current revision has a formal PASS review (local check only)."""
        return any(
            r.decision == ReviewDecision.PASS
            and r.namespace == ReviewNamespace.FORMAL
            and r.revision == self.revision
            for r in self._active_reviews.get(self.revision, ())
        )

    def transition(
        self,
        target: TaskStatus | str,
        actor_role: ActorRole,
        note: str = "",
        *,
        new_revision: int | None = None,
    ) -> TransitionEvent:
        """Execute a validated non-review transition."""
        target_status = (
            target if isinstance(target, TaskStatus) else map_legacy_status(target).canonical_status
        )

        # 1. Hard-block ALL publishing states in Stage 2 (APPROVED != PUBLISH_READY)
        if target_status in PUBLISHING_STATES:
            self.safety_config.assert_publishing_allowed()
            raise PublishingDisabledError(
                f"Publishing transition to '{target_status.value}' is disabled in Stage 2."
            )

        # 2. Strict terminal state protection (especially REJECTED)
        if self.status in TERMINAL_STATES:
            raise InvalidTransitionError(
                f"Task '{self.task_id}' is in terminal state '{self.status.value}'; "
                "no outgoing transitions are allowed. Re-initiation requires a new authorized task."
            )

        # 3. Review outcomes MUST go through apply_review(), never raw transition()
        if self.status == TaskStatus.REVIEW_PENDING and target_status in {
            TaskStatus.APPROVED,
            TaskStatus.REVISION_REQUIRED,
            TaskStatus.REJECTED,
        }:
            raise InvalidTransitionError(
                "Transitions out of REVIEW_PENDING to APPROVED/REVISION_REQUIRED/REJECTED "
                "must use apply_review() with a valid ReviewRecord."
            )

        # 4. Prevent direct bypass into APPROVED from any state
        if target_status == TaskStatus.APPROVED:
            raise InvalidTransitionError(
                "Direct transition to APPROVED is forbidden; requires REVIEW_PENDING + apply_review()."
            )

        # 5. Check transition table
        allowed = ALLOWED_TRANSITIONS.get(self.status, frozenset())
        if target_status not in allowed:
            raise InvalidTransitionError(
                f"Illegal state transition: {self.status.value} -> {target_status.value}."
            )

        # 6. Engineering vs Work completion rule
        if self.status == TaskStatus.APPROVED and target_status == TaskStatus.COMPLETED:
            if self.task_kind == TaskKind.WORK:
                raise InvalidTransitionError(
                    "Work tasks cannot jump directly from APPROVED to COMPLETED without verified publishing."
                )
            if not self.has_valid_formal_approval():
                raise SimulatedReviewIsolationError(
                    "Cannot complete an engineering task without a valid formal PASS review "
                    "for the current revision."
                )

        # 7. Unblocking guard: BLOCKED can only resume a legal prior non-approved state
        if self.status == TaskStatus.BLOCKED and target_status != TaskStatus.CANCELLED:
            if target_status not in VALID_UNBLOCK_STATES:
                raise InvalidTransitionError(
                    f"Cannot unblock directly into '{target_status.value}'."
                )
            if (
                self._last_non_blocked_status is not None
                and target_status != self._last_non_blocked_status
            ):
                raise InvalidTransitionError(
                    f"BLOCKED task must resume prior legal state "
                    f"'{self._last_non_blocked_status.value}', not '{target_status.value}'."
                )

        # 8. Rework guard: REVISION_REQUIRED -> PRODUCING MUST increment revision and invalidate old reviews
        if self.status == TaskStatus.REVISION_REQUIRED and target_status == TaskStatus.PRODUCING:
            expected_rev = self.revision + 1
            if new_revision != expected_rev:
                raise RevisionIntegrityError(
                    f"Rework requires strictly incrementing revision from {self.revision} to {expected_rev}; "
                    f"got {new_revision}."
                )
            self._invalidate_reviews_below(expected_rev)
            self.revision = expected_rev
        elif new_revision is not None and new_revision != self.revision:
            raise RevisionIntegrityError(
                "Revision may only be incremented on REVISION_REQUIRED -> PRODUCING rework."
            )

        # 9. Commit transition
        prev = self.status
        if prev != TaskStatus.BLOCKED:
            self._last_non_blocked_status = prev
        self.status = target_status
        event = TransitionEvent(
            from_status=prev,
            to_status=target_status,
            actor_role=actor_role,
            revision=self.revision,
            note=note,
        )
        self._history.append(event)
        return event

    def apply_review(
        self,
        review: ReviewRecord,
        *,
        allow_simulated_state_preview: bool = False,
    ) -> TransitionEvent:
        """Apply an independent review verdict while in REVIEW_PENDING.

        - Enforces local reviewer role check (executor cannot self-approve).
        - Enforces task_id & exact current revision binding (rejects stale prior reviews).
        - Strictly isolates SIMULATED reviews from FORMAL approval.
        """
        if self.status in TERMINAL_STATES:
            raise InvalidTransitionError(
                f"Cannot apply review to terminal state '{self.status.value}'."
            )
        if self.status != TaskStatus.REVIEW_PENDING:
            raise InvalidTransitionError(
                f"Reviews may only be applied in REVIEW_PENDING; current status is '{self.status.value}'."
            )
        if review.task_id != self.task_id:
            raise RevisionIntegrityError(
                f"Review task_id '{review.task_id}' does not match '{self.task_id}'."
            )
        if review.revision != self.revision:
            raise RevisionIntegrityError(
                f"Stale or mismatched review revision {review.revision}; "
                f"current task revision is {self.revision}."
            )

        # Local role check: executor (Antigravity) cannot approve its own delivery
        if review.reviewer_role == ActorRole.EXECUTOR:
            raise UnauthorizedActorError(
                "Executor role ('Antigravity') is forbidden from submitting review approvals."
            )
        if review.reviewer_role != ActorRole.OPERATIONS_REVIEWER:
            raise UnauthorizedActorError(
                f"Only independent operations reviewer ('ChatGPT') may issue review verdicts; "
                f"got '{review.reviewer_role.value}'."
            )

        # Simulated vs formal namespace isolation
        if review.is_simulated:
            if review.decision == ReviewDecision.PASS and not allow_simulated_state_preview:
                raise SimulatedReviewIsolationError(
                    "Simulated PASS review cannot grant formal APPROVED state."
                )

        mapped = map_legacy_review_decision(review.decision.value)
        target_status = mapped.canonical_status

        prev = self.status
        self._last_non_blocked_status = prev
        self._active_reviews.setdefault(self.revision, []).append(review)
        self.status = target_status
        event = TransitionEvent(
            from_status=prev,
            to_status=target_status,
            actor_role=review.reviewer_role,
            revision=self.revision,
            note=f"review:{review.namespace.value}:{review.decision.value}",
            review_id=review.review_id,
            review_namespace=review.namespace,
        )
        self._history.append(event)
        return event

    def request_publish_readiness(self, actor_role: ActorRole) -> None:
        """Explicit publishing gate check.

        - Verifies APPROVED does NOT imply publish authorization.
        - Rejects simulated reviews even if local preview approved.
        - Enforces RuntimeSafetyConfig default-deny + Stage 2 hard publishing lock.
        """
        if self.task_kind != TaskKind.WORK:
            raise InvalidTransitionError("Engineering tasks can never be published.")
        if self.status != TaskStatus.APPROVED:
            raise InvalidTransitionError(
                f"Task must be APPROVED before publish check; current status is '{self.status.value}'."
            )
        if not self.has_valid_formal_approval():
            raise SimulatedReviewIsolationError(
                "Simulated or missing formal review cannot authorize publishing."
            )
        # Default-deny & Stage 2 hard lock
        self.safety_config.assert_publishing_allowed()

    def _invalidate_reviews_below(self, new_revision: int) -> None:
        for rev in sorted(list(self._active_reviews.keys())):
            if rev < new_revision:
                self._invalidated_reviews.extend(self._active_reviews.pop(rev))
