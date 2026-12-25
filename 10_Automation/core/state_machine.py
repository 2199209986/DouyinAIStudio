"""Task protocol compatibility layer and state machine (DY-DEV-001-02-R1 V1.0).

Implements DY-COMPATIBILITY-001, DY-DEV-001-02, and R1 security/isolation fixes:
- P0-02: Simulated reviews NEVER mutate formal task state, active/invalidated review
  records, or transition history. Pure side-effect-free simulation runs via
  simulate_review_preview() on an immutable projection.
- P0-03: Explicit ROLE_TRANSITION_MATRIX governs every legal (from_status, to_status)
  edge; unknown/invalid actor roles are rejected. Role checks remain local logic only
  (remote GitHub cryptographic/account identity verification is deferred to later stage).
- P1-04: BLOCKED recovery requires a trusted BlockContext; missing/untrusted context
  is default-denied. APPROVED -> BLOCKED cannot jump back to APPROVED/PUBLISHED; its
  only legal non-cancel recovery is BLOCKED -> REVISION_REQUIRED (invalidating prior
  approval and forcing revision + 1 rework and fresh review).
- P1-05: Strict boundary between fresh LIVE_EXECUTABLE tasks (PENDING/legacy READY only),
  READ_ONLY_IMPORT historical snapshots (from_historical_snapshot, zero mutations allowed),
  and explicitly authorized RECOVERED_AUTHORIZED execution (restore_for_execution).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Sequence

from .safety import PublishingDisabledError, RuntimeSafetyConfig
from .schema_validator import validate_engineering_task_id, validate_work_id


class StateMachineError(ValueError):
    """Base error for state machine violations."""


class CompatibilityError(StateMachineError):
    """Raised when a legacy status or decision is unknown, ambiguous, or non-executable."""


class InvalidTransitionError(StateMachineError):
    """Raised on any illegal state transition, missing recovery context, or terminal mutation."""


class UnauthorizedActorError(PermissionError):
    """Raised when an actor role is unknown or not permitted for a transition/action."""


class ReadOnlySnapshotError(UnauthorizedActorError):
    """Raised when any state mutation is attempted on a read-only historical import."""


class UnauthorizedStateConstructionError(InvalidTransitionError):
    """Raised when attempting to construct an executable state machine in an arbitrary mid-lifecycle state."""


class SimulatedReviewIsolationError(PermissionError):
    """Raised when a simulated review attempts to touch formal state, approval, or publish paths."""


class RevisionIntegrityError(StateMachineError):
    """Raised when rework fails to increment revision or uses an invalidated prior review."""


class TaskKind(str, Enum):
    ENGINEERING = "engineering"
    WORK = "work"


class InstanceMode(str, Enum):
    """Execution boundary distinguishing fresh live tasks, read-only imports, and authorized recovery."""

    LIVE_EXECUTABLE = "live_executable"
    READ_ONLY_IMPORT = "read_only_import"
    RECOVERED_AUTHORIZED = "recovered_authorized"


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
            # Only recoverable to a verified prior non-approved state; APPROVED->BLOCKED
            # can only recover into REVISION_REQUIRED (forcing revision+1 rework).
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

# States allowed as direct prior-state resumption targets from BLOCKED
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

# P0-03: Explicit local role-to-transition permission matrix (every legal non-review edge)
_EXECUTOR_ONLY = frozenset({ActorRole.EXECUTOR})
_OPS_OR_OWNER = frozenset({ActorRole.OPERATIONS_REVIEWER, ActorRole.PROJECT_OWNER})
_ANY_VALID_ROLE = frozenset(
    {ActorRole.EXECUTOR, ActorRole.OPERATIONS_REVIEWER, ActorRole.PROJECT_OWNER}
)
_EXEC_OR_OPS = frozenset({ActorRole.EXECUTOR, ActorRole.OPERATIONS_REVIEWER})

ROLE_TRANSITION_MATRIX: Mapping[tuple[TaskStatus, TaskStatus], frozenset[ActorRole]] = {
    # Execution pipeline (strictly Executor)
    (TaskStatus.PENDING, TaskStatus.CLAIMED): _EXECUTOR_ONLY,
    (TaskStatus.CLAIMED, TaskStatus.PRODUCING): _EXECUTOR_ONLY,
    (TaskStatus.PRODUCING, TaskStatus.TECH_QA): _EXECUTOR_ONLY,
    (TaskStatus.TECH_QA, TaskStatus.REVIEW_PENDING): _EXECUTOR_ONLY,
    (TaskStatus.TECH_QA, TaskStatus.REVISION_REQUIRED): _EXECUTOR_ONLY,
    (TaskStatus.REVISION_REQUIRED, TaskStatus.PRODUCING): _EXECUTOR_ONLY,
    # Engineering approval completion (strictly Operations Reviewer or Project Owner)
    (TaskStatus.APPROVED, TaskStatus.COMPLETED): _OPS_OR_OWNER,
    # Blocking may be raised by any valid role
    (TaskStatus.PENDING, TaskStatus.BLOCKED): _ANY_VALID_ROLE,
    (TaskStatus.CLAIMED, TaskStatus.BLOCKED): _ANY_VALID_ROLE,
    (TaskStatus.PRODUCING, TaskStatus.BLOCKED): _ANY_VALID_ROLE,
    (TaskStatus.TECH_QA, TaskStatus.BLOCKED): _ANY_VALID_ROLE,
    (TaskStatus.REVIEW_PENDING, TaskStatus.BLOCKED): _OPS_OR_OWNER,
    (TaskStatus.APPROVED, TaskStatus.BLOCKED): _OPS_OR_OWNER,
    (TaskStatus.REVISION_REQUIRED, TaskStatus.BLOCKED): _ANY_VALID_ROLE,
    # Unblock recovery strictly requires Operations Reviewer or Project Owner
    (TaskStatus.BLOCKED, TaskStatus.PENDING): _OPS_OR_OWNER,
    (TaskStatus.BLOCKED, TaskStatus.CLAIMED): _OPS_OR_OWNER,
    (TaskStatus.BLOCKED, TaskStatus.PRODUCING): _OPS_OR_OWNER,
    (TaskStatus.BLOCKED, TaskStatus.TECH_QA): _OPS_OR_OWNER,
    (TaskStatus.BLOCKED, TaskStatus.REVIEW_PENDING): _OPS_OR_OWNER,
    (TaskStatus.BLOCKED, TaskStatus.REVISION_REQUIRED): _OPS_OR_OWNER,
    # Failure & post-failure rework authorization
    (TaskStatus.CLAIMED, TaskStatus.FAILED): _EXEC_OR_OPS,
    (TaskStatus.PRODUCING, TaskStatus.FAILED): _EXEC_OR_OPS,
    (TaskStatus.TECH_QA, TaskStatus.FAILED): _EXEC_OR_OPS,
    (TaskStatus.FAILED, TaskStatus.REVISION_REQUIRED): _OPS_OR_OWNER,
    # Cancellation strictly requires Operations Reviewer or Project Owner
    (TaskStatus.PENDING, TaskStatus.CANCELLED): _OPS_OR_OWNER,
    (TaskStatus.CLAIMED, TaskStatus.CANCELLED): _OPS_OR_OWNER,
    (TaskStatus.PRODUCING, TaskStatus.CANCELLED): _OPS_OR_OWNER,
    (TaskStatus.TECH_QA, TaskStatus.CANCELLED): _OPS_OR_OWNER,
    (TaskStatus.APPROVED, TaskStatus.CANCELLED): _OPS_OR_OWNER,
    (TaskStatus.REVISION_REQUIRED, TaskStatus.CANCELLED): _OPS_OR_OWNER,
    (TaskStatus.BLOCKED, TaskStatus.CANCELLED): _OPS_OR_OWNER,
    (TaskStatus.FAILED, TaskStatus.CANCELLED): _OPS_OR_OWNER,
}

# States allowed for explicit authorized execution recovery (excludes terminal & publishing)
RECOVERABLE_EXECUTION_STATES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.PENDING,
        TaskStatus.CLAIMED,
        TaskStatus.PRODUCING,
        TaskStatus.TECH_QA,
        TaskStatus.REVIEW_PENDING,
        TaskStatus.REVISION_REQUIRED,
        TaskStatus.BLOCKED,
        TaskStatus.FAILED,
        TaskStatus.APPROVED,
    }
)


def _require_valid_actor(actor_role: object) -> ActorRole:
    if not isinstance(actor_role, ActorRole):
        raise UnauthorizedActorError(
            f"Unknown or invalid actor_role: {actor_role!r}. Expected an ActorRole enum value."
        )
    return actor_role


@dataclass(frozen=True)
class BlockContext:
    """Trusted prior-state context required to legally recover a BLOCKED task."""

    prior_status: TaskStatus
    reason: str = ""
    trusted: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.prior_status, TaskStatus):
            raise InvalidTransitionError("BlockContext.prior_status must be a TaskStatus.")
        if self.prior_status == TaskStatus.BLOCKED or self.prior_status in TERMINAL_STATES:
            raise InvalidTransitionError(
                f"Invalid BlockContext prior_status: '{self.prior_status.value}'."
            )
        if type(self.trusted) is not bool:
            raise InvalidTransitionError("BlockContext.trusted must be a strict bool.")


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
        _require_valid_actor(self.reviewer_role)
        if not isinstance(self.revision, int) or isinstance(self.revision, bool) or self.revision < 1:
            raise RevisionIntegrityError("Review revision must be an integer >= 1.")
        if not isinstance(self.namespace, ReviewNamespace):
            raise SimulatedReviewIsolationError("Invalid review namespace.")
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
class SimulatedReviewPreview:
    """Pure, side-effect-free simulation result. Never mutates formal task state."""

    review_id: str
    task_id: str
    revision: int
    current_formal_status: TaskStatus
    projected_status: TaskStatus
    decision: ReviewDecision
    namespace: ReviewNamespace = ReviewNamespace.SIMULATED
    formal_state_mutated: bool = False
    grants_authority: bool = False
    grants_publish_authority: bool = False


@dataclass(frozen=True)
class TransitionEvent:
    """Audit log entry for every accepted formal state transition."""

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
    """Deterministic state machine with compatibility intake, strict role matrix,
    rework revisioning, review namespace isolation, trusted block recovery,
    read-only historical import boundary, and default-deny publishing protection."""

    def __init__(
        self,
        task_id: str,
        task_kind: TaskKind,
        initial_status: str | TaskStatus = TaskStatus.PENDING,
        revision: int = 1,
        safety_config: RuntimeSafetyConfig | None = None,
        *,
        _mode: InstanceMode = InstanceMode.LIVE_EXECUTABLE,
        _block_context: BlockContext | None = None,
        _restored_reviews: Sequence[ReviewRecord] = (),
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

        # P1-05: Direct LIVE_EXECUTABLE construction is strictly limited to PENDING (or legacy READY -> PENDING).
        # Historical/mid-lifecycle states must use from_historical_snapshot() (read-only) or
        # explicit authorized restore_for_execution().
        if _mode == InstanceMode.LIVE_EXECUTABLE:
            if resolved_status in PUBLISHING_STATES:
                raise PublishingDisabledError(
                    f"Cannot initialize task in publishing state '{resolved_status.value}' during Stage 2."
                )
            if resolved_status != TaskStatus.PENDING:
                raise UnauthorizedStateConstructionError(
                    f"Direct executable construction only permits initial status PENDING (or legacy READY); "
                    f"got '{resolved_status.value}'. Use from_historical_snapshot() for read-only inspection "
                    "or restore_for_execution() with explicit recovery authorization."
                )

        if _mode == InstanceMode.RECOVERED_AUTHORIZED:
            if resolved_status in PUBLISHING_STATES:
                raise PublishingDisabledError(
                    f"Cannot restore executable task in publishing state '{resolved_status.value}' during Stage 2."
                )
            if resolved_status not in RECOVERABLE_EXECUTION_STATES:
                raise UnauthorizedStateConstructionError(
                    f"Status '{resolved_status.value}' is not recoverable for execution."
                )

        self.task_id: str = task_id
        self.task_kind: TaskKind = task_kind
        self.mode: InstanceMode = _mode
        self.status: TaskStatus = resolved_status
        self.revision: int = revision
        self.safety_config: RuntimeSafetyConfig = safety_config or RuntimeSafetyConfig()
        self._block_context: BlockContext | None = (
            _block_context if resolved_status == TaskStatus.BLOCKED else None
        )
        self._active_reviews: dict[int, list[ReviewRecord]] = {}
        self._invalidated_reviews: list[ReviewRecord] = []
        self._history: list[TransitionEvent] = []

        for rec in _restored_reviews:
            if rec.is_simulated:
                raise SimulatedReviewIsolationError(
                    "Simulated reviews cannot be loaded into formal task review state."
                )
            if rec.task_id != self.task_id:
                raise RevisionIntegrityError("Restored review task_id mismatch.")
            if rec.revision == self.revision:
                self._active_reviews.setdefault(self.revision, []).append(rec)
            elif rec.revision < self.revision:
                self._invalidated_reviews.append(rec)
            else:
                raise RevisionIntegrityError("Restored review revision exceeds current task revision.")

    @classmethod
    def from_historical_snapshot(
        cls,
        task_id: str,
        task_kind: TaskKind,
        snapshot_status: str | TaskStatus,
        revision: int = 1,
        safety_config: RuntimeSafetyConfig | None = None,
        block_context: BlockContext | None = None,
    ) -> "TaskStateMachine":
        """Read-only import of any legacy or canonical historical status snapshot.

        Imported instances strictly forbid all mutations, reviews, and publishing checks.
        """
        return cls(
            task_id=task_id,
            task_kind=task_kind,
            initial_status=snapshot_status,
            revision=revision,
            safety_config=safety_config,
            _mode=InstanceMode.READ_ONLY_IMPORT,
            _block_context=block_context,
        )

    @classmethod
    def restore_for_execution(
        cls,
        task_id: str,
        task_kind: TaskKind,
        restored_status: str | TaskStatus,
        revision: int,
        *,
        recovery_authorized_by: ActorRole,
        safety_config: RuntimeSafetyConfig | None = None,
        block_context: BlockContext | None = None,
        formal_reviews: Sequence[ReviewRecord] = (),
    ) -> "TaskStateMachine":
        """Explicitly authorized local recovery of a mid-lifecycle task.

        Note: recovery_authorized_by enforces local role logic only (Operations Reviewer
        or Project Owner); remote authentication is deferred to a later stage.
        Restoring into BLOCKED without a trusted BlockContext is allowed for inspection/cancel,
        but unblock recovery remains default-denied until trusted context exists.
        """
        actor = _require_valid_actor(recovery_authorized_by)
        if actor not in _OPS_OR_OWNER:
            raise UnauthorizedActorError(
                f"Role '{actor.value}' is not authorized to restore a task for execution."
            )
        return cls(
            task_id=task_id,
            task_kind=task_kind,
            initial_status=restored_status,
            revision=revision,
            safety_config=safety_config,
            _mode=InstanceMode.RECOVERED_AUTHORIZED,
            _block_context=block_context,
            _restored_reviews=formal_reviews,
        )

    @property
    def is_read_only(self) -> bool:
        return self.mode == InstanceMode.READ_ONLY_IMPORT

    @property
    def block_context(self) -> BlockContext | None:
        return self._block_context

    @property
    def history(self) -> tuple[TransitionEvent, ...]:
        return tuple(self._history)

    @property
    def invalidated_reviews(self) -> tuple[ReviewRecord, ...]:
        return tuple(self._invalidated_reviews)

    def current_valid_reviews(self) -> tuple[ReviewRecord, ...]:
        """Return formal reviews bound strictly to the current active revision."""
        return tuple(self._active_reviews.get(self.revision, ()))

    def has_valid_formal_approval(self) -> bool:
        """True iff current revision has a formal PASS review (local check only)."""
        return any(
            r.decision == ReviewDecision.PASS
            and r.namespace == ReviewNamespace.FORMAL
            and r.revision == self.revision
            for r in self._active_reviews.get(self.revision, ())
        )

    def _assert_executable_mode(self) -> None:
        if self.is_read_only:
            raise ReadOnlySnapshotError(
                f"Task '{self.task_id}' was imported as a read-only historical snapshot "
                "and has no execution authority."
            )

    def transition(
        self,
        target: TaskStatus | str,
        actor_role: ActorRole,
        note: str = "",
        *,
        new_revision: int | None = None,
    ) -> TransitionEvent:
        """Execute a validated non-review formal state transition."""
        self._assert_executable_mode()
        actor = _require_valid_actor(actor_role)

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
                "must use apply_review() with a valid formal ReviewRecord."
            )

        # 4. Prevent direct bypass into APPROVED from any state
        if target_status == TaskStatus.APPROVED:
            raise InvalidTransitionError(
                "Direct transition to APPROVED is forbidden; requires REVIEW_PENDING + apply_review()."
            )

        # 5. Check legal transition graph
        allowed = ALLOWED_TRANSITIONS.get(self.status, frozenset())
        if target_status not in allowed:
            raise InvalidTransitionError(
                f"Illegal state transition: {self.status.value} -> {target_status.value}."
            )

        # 6. P0-03: Enforce explicit local role transition permission matrix
        allowed_roles = ROLE_TRANSITION_MATRIX.get((self.status, target_status), frozenset())
        if actor not in allowed_roles:
            raise UnauthorizedActorError(
                f"Role '{actor.value}' is not permitted to perform transition "
                f"{self.status.value} -> {target_status.value}."
            )

        # 7. Engineering vs Work completion rule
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

        # 8. P1-04: Safe BLOCKED recovery with default-deny on missing/untrusted context
        if self.status == TaskStatus.BLOCKED and target_status != TaskStatus.CANCELLED:
            if self._block_context is None or not self._block_context.trusted:
                raise InvalidTransitionError(
                    "Cannot recover BLOCKED task without trusted prior-state recovery context "
                    "(default-deny)."
                )
            prior = self._block_context.prior_status
            if prior == TaskStatus.APPROVED:
                # Post-approval block MUST NOT return directly to APPROVED/PUBLISHED;
                # only legal safe recovery path is REVISION_REQUIRED (invalidating prior approval).
                if target_status != TaskStatus.REVISION_REQUIRED:
                    raise InvalidTransitionError(
                        "Post-approval BLOCKED task can only recover to REVISION_REQUIRED "
                        "to force revision+1 rework and fresh review; "
                        f"got '{target_status.value}'."
                    )
                self._invalidate_reviews_up_to(self.revision)
            else:
                if target_status not in VALID_UNBLOCK_STATES or target_status != prior:
                    raise InvalidTransitionError(
                        f"BLOCKED task must resume trusted prior legal state "
                        f"'{prior.value}', not '{target_status.value}'."
                    )

        # 9. Rework guard: REVISION_REQUIRED -> PRODUCING MUST increment revision and invalidate old reviews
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

        # 10. Commit formal transition & maintain trusted BlockContext
        prev = self.status
        if target_status == TaskStatus.BLOCKED:
            self._block_context = BlockContext(prior_status=prev, reason=note, trusted=True)
        else:
            self._block_context = None

        self.status = target_status
        event = TransitionEvent(
            from_status=prev,
            to_status=target_status,
            actor_role=actor,
            revision=self.revision,
            note=note,
        )
        self._history.append(event)
        return event

    def apply_review(self, review: ReviewRecord) -> TransitionEvent:
        """Apply a FORMAL independent review verdict while in REVIEW_PENDING.

        P0-02 guarantee: ALL simulated reviews (PASS/REVISE/REJECT/BLOCKED) are strictly
        rejected here and NEVER mutate formal status, review records, or history.
        Use simulate_review_preview() for side-effect-free simulation.
        """
        self._assert_executable_mode()
        if review.is_simulated:
            raise SimulatedReviewIsolationError(
                f"Simulated review '{review.review_id}' ({review.decision.value}) "
                "cannot mutate formal task state. Use simulate_review_preview() instead."
            )

        target_status = self._validate_review_common(review)

        prev = self.status
        if target_status == TaskStatus.BLOCKED:
            self._block_context = BlockContext(
                prior_status=prev,
                reason="; ".join(review.findings) or "review_blocked",
                trusted=True,
            )
        else:
            self._block_context = None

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

    def simulate_review_preview(self, review: ReviewRecord) -> SimulatedReviewPreview:
        """Pure, side-effect-free preview of a SIMULATED review verdict.

        Strictly rejects formal reviews here (keeps namespaces completely separate),
        performs full validation, and returns an immutable projection WITHOUT touching
        formal status, active/invalidated reviews, block_context, or transition history.
        """
        if not review.is_simulated:
            raise SimulatedReviewIsolationError(
                "simulate_review_preview() only accepts reviews in the SIMULATED ('sim:') namespace."
            )
        projected = self._validate_review_common(review)
        return SimulatedReviewPreview(
            review_id=review.review_id,
            task_id=self.task_id,
            revision=self.revision,
            current_formal_status=self.status,
            projected_status=projected,
            decision=review.decision,
            namespace=ReviewNamespace.SIMULATED,
            formal_state_mutated=False,
            grants_authority=False,
            grants_publish_authority=False,
        )

    def _validate_review_common(self, review: ReviewRecord) -> TaskStatus:
        if self.status in TERMINAL_STATES:
            raise InvalidTransitionError(
                f"Cannot apply review to terminal state '{self.status.value}'."
            )
        if self.status != TaskStatus.REVIEW_PENDING:
            raise InvalidTransitionError(
                f"Reviews may only be evaluated in REVIEW_PENDING; current status is '{self.status.value}'."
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
        if review.reviewer_role == ActorRole.EXECUTOR:
            raise UnauthorizedActorError(
                "Executor role ('Antigravity') is forbidden from submitting review verdicts."
            )
        if review.reviewer_role != ActorRole.OPERATIONS_REVIEWER:
            raise UnauthorizedActorError(
                f"Only independent operations reviewer ('ChatGPT') may issue review verdicts; "
                f"got '{review.reviewer_role.value}'."
            )
        return map_legacy_review_decision(review.decision.value).canonical_status

    def request_publish_readiness(self, actor_role: ActorRole) -> None:
        """Explicit publishing gate check.

        - Requires executable mode, valid actor role, WORK task kind, APPROVED status,
          and a valid formal PASS review for the current revision.
        - Enforces RuntimeSafetyConfig default-deny + Stage 2 hard publishing lock.
        """
        self._assert_executable_mode()
        actor = _require_valid_actor(actor_role)
        if actor not in _OPS_OR_OWNER:
            raise UnauthorizedActorError(
                f"Role '{actor.value}' cannot request publish readiness."
            )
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
        self.safety_config.assert_publishing_allowed()

    def _invalidate_reviews_below(self, new_revision: int) -> None:
        for rev in sorted(list(self._active_reviews.keys())):
            if rev < new_revision:
                self._invalidated_reviews.extend(self._active_reviews.pop(rev))

    def _invalidate_reviews_up_to(self, max_revision: int) -> None:
        for rev in sorted(list(self._active_reviews.keys())):
            if rev <= max_revision:
                self._invalidated_reviews.extend(self._active_reviews.pop(rev))
