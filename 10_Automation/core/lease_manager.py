"""Isolated Persistent Lease State Machine & Concurrency Control (DY-DEV-001-05 V1.0).

Stage 5 Architecture & Safety Guarantees:
- Independent Draft 2020-12 lease schema (`lease_record_schema.json` + FormatChecker)
  binding repo, task_id, revision, task_commit_sha, task_blob_sha, task_content_sha256,
  immutable claim_commit_sha, claim_blob_sha, owner_id, lease_id, monotonic epoch /
  fencing_token, issued_at, last_heartbeat_at, expires_at, operation_id, and append-only
  audit_trail.
- Shared coordination via GitHub GraphQL `createCommitOnBranch(expectedHeadOid=...)` CAS
  on a FIXED isolated coordination branch and FIXED disjoint task/claim/lease directories.
- NEVER overwrites original `.claim.json` history.
- Monotonic Fencing Token (`fencing_token == epoch`, strictly increasing on every takeover):
  - All renewals, releases, takeovers, and fenced writes verify current `owner_id`, exact
    `epoch` / `fencing_token`, and exact `expectedHeadOid` + `expected_file_sha`.
  - Old/zombie lease holders (e.g., returning after GC pause or network partition) are
    rejected with `StaleFencingTokenError` and cannot perform protected isolated writes.
- Conservative clock-skew & takeover safety:
  - Candidate isolated test parameters: heartbeat=60s, TTL=300s, skew_margin=30s
    (explicitly isolated test candidates ONLY, NOT production SLA commitments).
  - Never declares a lease take-overable solely from local wall clock or missed heartbeats:
    requires `now >= expires_at + clock_skew_margin` AND explicit `PriorHolderStatusCheck`
    confirming prior execution halted & zero unresolved operations, plus zero unresolved
    local journal intents. Otherwise denies takeover (`TAKEOVER_DENIED_UNSAFE`).
- Durable atomic pre-request journal (`ClaimAttemptJournal`):
  - Single-lock atomic freeze check + `PENDING_BEFORE_SEND` registration.
  - Default-required for ALL non-mock transports.
  - Explicitly bounded: does NOT claim strict Exactly-Once execution or cross-machine
    global freezing via local files.

Stage 5 Hard Stop-Gate:
- Formal remote authorization remains hard-denied; all 4 safety switches default False;
  publishing remains hard-locked.
- NO ChatGPT auto-invocation, NO Antigravity auto-invocation, NO Python Worker,
  NO scheduler, NO real Douyin publishing. `execution_triggered` is ALWAYS `False`.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping

from jsonschema import Draft202012Validator

from adapters.github_adapter import (
    OPERATION_ID_PATTERN,
    SHA40_PATTERN,
    GitHubAdapter,
    GitHubAdapterError,
    GitHubConflictError,
    GitHubNetworkError,
    GitHubNotFoundError,
    GitHubReadbackMismatchError,
    GitHubServerError,
    GitHubTimeoutError,
    PendingWriteIntent,
    UnknownWriteReconciliation,
    compute_sha256,
    generate_operation_id,
    normalize_repo_path,
)

from .claim_manager import (
    DEFAULT_AUTHORITATIVE_SIMULATED_TASK_DIR,
    EXECUTOR_ID_PATTERN,
    ClaimAttemptJournal,
    ClaimFrozenError,
    ClaimJournalError,
    ClaimKey,
    IsolatedClaimManager,
    PendingClaimAttempt,
    RecoveredClaim,
)
from .safety import RuntimeSafetyConfig
from .schema_validator import ENGINEERING_TASK_ID_PATTERN, WORK_ID_PATTERN
from .task_manager import (
    TaskManager,
    TaskNamespace,
    TaskNamespaceViolationError,
    TaskVersionConflictError,
)

STAGE_5_ISOLATED_LEASE_ONLY: bool = True

# Isolated test candidate timing parameters ONLY (NOT production commitments!)
CANDIDATE_HEARTBEAT_INTERVAL_SECONDS: int = 60
CANDIDATE_LEASE_TTL_SECONDS: int = 300
CANDIDATE_CLOCK_SKEW_MARGIN_SECONDS: int = 30

LEASE_ID_PATTERN = re.compile(r"^lease-[A-Za-z0-9][A-Za-z0-9._-]{7,63}$")
LEASE_FILENAME_SUFFIX = ".lease.json"

_LEASE_SCHEMA_PATH = Path(__file__).resolve().with_name("lease_record_schema.json")
_LEASE_SCHEMA_RAW: dict[str, Any] = json.loads(
    _LEASE_SCHEMA_PATH.read_text(encoding="utf-8")
)
Draft202012Validator.check_schema(_LEASE_SCHEMA_RAW)
_LEASE_SCHEMA_VALIDATOR = Draft202012Validator(
    _LEASE_SCHEMA_RAW, format_checker=Draft202012Validator.FORMAT_CHECKER
)


class LeaseError(ValueError):
    """Base error for Stage 5 isolated lease control."""


class LeaseRecordCorruptError(LeaseError):
    """Raised when a remote lease JSON fails Draft 2020-12 schema, binding, or audit checks."""


class LeaseStateTransitionError(LeaseError):
    """Raised when an illegal lease state transition (e.g., duplicate release) is attempted."""


class LeaseOwnershipError(PermissionError):
    """Raised when a non-owner attempts to renew, release, or write under a lease."""


class StaleFencingTokenError(PermissionError):
    """Raised when an old/zombie holder presents a stale fencing token / epoch."""


class LeaseTakeoverDeniedError(PermissionError):
    """Raised when takeover pre-conditions (skew margin, prior status, unresolved ops) are unmet."""


class LeaseStatus(str, Enum):
    ACTIVE = "ACTIVE"
    RELEASED = "RELEASED"
    SUPERSEDED = "SUPERSEDED"
    FROZEN_UNKNOWN = "FROZEN_UNKNOWN"


class LeaseExpiryState(str, Enum):
    VALID = "VALID"
    EXPIRED_WITHIN_SKEW_MARGIN = "EXPIRED_WITHIN_SKEW_MARGIN"
    EXPIRED_PAST_SKEW_MARGIN = "EXPIRED_PAST_SKEW_MARGIN"


class LeaseOutcome(str, Enum):
    CREATED = "CREATED"
    RENEWED = "RENEWED"
    RELEASED = "RELEASED"
    TAKEN_OVER = "TAKEN_OVER"
    ALREADY_LEASED = "ALREADY_LEASED"
    CONFLICT_CAS = "CONFLICT_CAS"
    TAKEOVER_DENIED_UNSAFE = "TAKEOVER_DENIED_UNSAFE"
    UNKNOWN_FROZEN = "UNKNOWN_FROZEN"
    VERIFIED_BY_OP_ID = "VERIFIED_BY_OP_ID"


# Canonical Stage 5 lease state machine transition table
ALLOWED_LEASE_TRANSITIONS: Mapping[LeaseStatus, frozenset[LeaseStatus]] = {
    LeaseStatus.ACTIVE: frozenset(
        {
            LeaseStatus.ACTIVE,  # Heartbeat renewal (same owner/epoch) or takeover (new epoch+1)
            LeaseStatus.RELEASED,  # Safe release by current owner & epoch
            LeaseStatus.SUPERSEDED,  # Superseded snapshot marker
            LeaseStatus.FROZEN_UNKNOWN,  # Frozen on uncertain outcome
        }
    ),
    LeaseStatus.RELEASED: frozenset(),  # Strict terminal (duplicate release forbidden)
    LeaseStatus.SUPERSEDED: frozenset(),  # Strict terminal
    LeaseStatus.FROZEN_UNKNOWN: frozenset(),  # Frozen until explicit reconciliation
}


def generate_lease_id() -> str:
    return f"lease-{uuid.uuid4().hex[:16]}"


def _format_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: str) -> datetime:
    cleaned = raw.replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        raise LeaseRecordCorruptError(f"Timestamp missing timezone offset: '{raw}'.")
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class LeaseAuditEntry:
    """Single immutable entry in a lease record's append-only audit trail."""

    seq: int
    action: str  # "CREATE" | "RENEW" | "RELEASE" | "TAKEOVER" | "FREEZE"
    epoch: int
    fencing_token: int
    lease_id: str
    owner_id: str
    operation_id: str
    timestamp: str
    expected_head_oid: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "action": self.action,
            "epoch": self.epoch,
            "fencing_token": self.fencing_token,
            "lease_id": self.lease_id,
            "owner_id": self.owner_id,
            "operation_id": self.operation_id,
            "timestamp": self.timestamp,
            "expected_head_oid": self.expected_head_oid,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "LeaseAuditEntry":
        return cls(
            seq=data["seq"],
            action=data["action"],
            epoch=data["epoch"],
            fencing_token=data["fencing_token"],
            lease_id=data["lease_id"],
            owner_id=data["owner_id"],
            operation_id=data["operation_id"],
            timestamp=data["timestamp"],
            expected_head_oid=data["expected_head_oid"],
            detail=data["detail"],
        )


@dataclass(frozen=True)
class LeaseRecord:
    """Immutable isolated persistent lease record validated against Draft 2020-12 schema."""

    schema_version: str
    namespace: str
    lease_id: str
    claim_key: str
    repo: str
    task_id: str
    task_kind: str
    revision: int
    task_path: str
    task_commit_sha: str
    task_blob_sha: str
    task_content_sha256: str
    claim_commit_sha: str
    claim_blob_sha: str
    owner_id: str
    epoch: int
    fencing_token: int
    status: str
    issued_at: str
    last_heartbeat_at: str
    expires_at: str
    heartbeat_interval_seconds: int
    lease_ttl_seconds: int
    operation_id: str
    previous_lease_id: str | None
    previous_epoch: int | None
    audit_trail: tuple[LeaseAuditEntry, ...]
    formal_execution_authorized: bool = False

    def to_json_bytes(self) -> bytes:
        payload = {
            "schema_version": self.schema_version,
            "namespace": self.namespace,
            "lease_id": self.lease_id,
            "claim_key": self.claim_key,
            "repo": self.repo,
            "task_id": self.task_id,
            "task_kind": self.task_kind,
            "revision": self.revision,
            "task_path": self.task_path,
            "task_commit_sha": self.task_commit_sha,
            "task_blob_sha": self.task_blob_sha,
            "task_content_sha256": self.task_content_sha256,
            "claim_commit_sha": self.claim_commit_sha,
            "claim_blob_sha": self.claim_blob_sha,
            "owner_id": self.owner_id,
            "epoch": self.epoch,
            "fencing_token": self.fencing_token,
            "status": self.status,
            "issued_at": self.issued_at,
            "last_heartbeat_at": self.last_heartbeat_at,
            "expires_at": self.expires_at,
            "heartbeat_interval_seconds": self.heartbeat_interval_seconds,
            "lease_ttl_seconds": self.lease_ttl_seconds,
            "operation_id": self.operation_id,
            "previous_lease_id": self.previous_lease_id,
            "previous_epoch": self.previous_epoch,
            "audit_trail": [e.to_dict() for e in self.audit_trail],
            "formal_execution_authorized": False,
        }
        return (
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

    @classmethod
    def from_json_bytes(
        cls,
        raw_bytes: bytes,
        *,
        expected_repo: str | None = None,
        expected_filename: str | None = None,
        expected_task_directory: str | None = None,
        task_manager: TaskManager | None = None,
    ) -> "LeaseRecord":
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception as err:
            raise LeaseRecordCorruptError(f"Invalid lease JSON syntax: {err}") from err
        if not isinstance(data, dict):
            raise LeaseRecordCorruptError("Lease JSON must be a JSON object.")

        schema_errors = sorted(
            _LEASE_SCHEMA_VALIDATOR.iter_errors(data),
            key=lambda e: (list(e.absolute_path), e.message),
        )
        if schema_errors:
            formatted = "; ".join(
                f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
                for e in schema_errors
            )
            raise LeaseRecordCorruptError(
                f"Lease record schema validation failed: {formatted}"
            )

        # Strict Python bool-vs-int guards
        for int_field in (
            "revision",
            "epoch",
            "fencing_token",
            "heartbeat_interval_seconds",
            "lease_ttl_seconds",
        ):
            if type(data[int_field]) is not int or data[int_field] < 1:
                raise LeaseRecordCorruptError(
                    f"Lease record '{int_field}' must be a strict positive integer."
                )
        if data["previous_epoch"] is not None and (
            type(data["previous_epoch"]) is not int or data["previous_epoch"] < 1
        ):
            raise LeaseRecordCorruptError("previous_epoch must be a strict int or null.")
        if type(data["formal_execution_authorized"]) is not bool or (
            data["formal_execution_authorized"] is not False
        ):
            raise LeaseRecordCorruptError(
                "formal_execution_authorized MUST be strict boolean false."
            )

        if data["fencing_token"] != data["epoch"]:
            raise LeaseRecordCorruptError(
                f"fencing_token ({data['fencing_token']}) must equal monotonic epoch ({data['epoch']})."
            )
        if data["epoch"] == 1:
            if data["previous_epoch"] is not None or data["previous_lease_id"] is not None:
                raise LeaseRecordCorruptError(
                    "Epoch 1 lease must have null previous_epoch and previous_lease_id."
                )
        else:
            if data["previous_epoch"] != data["epoch"] - 1 or data["previous_lease_id"] is None:
                raise LeaseRecordCorruptError(
                    f"Epoch {data['epoch']} lease must link previous_epoch={data['epoch'] - 1} "
                    "and non-null previous_lease_id."
                )

        task_id = data["task_id"]
        task_kind = data["task_kind"]
        revision = data["revision"]
        if task_kind == "engineering" and not ENGINEERING_TASK_ID_PATTERN.fullmatch(task_id):
            raise LeaseRecordCorruptError(
                f"Lease task_kind='engineering' mismatches task_id '{task_id}'."
            )
        if task_kind == "work" and not WORK_ID_PATTERN.fullmatch(task_id):
            raise LeaseRecordCorruptError(
                f"Lease task_kind='work' mismatches task_id '{task_id}'."
            )

        key = ClaimKey(task_id, revision)
        if data["claim_key"] != key.canonical:
            raise LeaseRecordCorruptError(
                f"Lease claim_key '{data['claim_key']}' mismatches '{key.canonical}'."
            )
        if expected_repo is not None and data["repo"] != expected_repo:
            raise LeaseRecordCorruptError(
                f"Lease repo '{data['repo']}' mismatches expected '{expected_repo}'."
            )
        expected_fn = f"{task_id}__rev{revision}{LEASE_FILENAME_SUFFIX}"
        if expected_filename is not None and expected_filename != expected_fn:
            raise LeaseRecordCorruptError(
                f"Lease filename '{expected_filename}' mismatches expected '{expected_fn}'."
            )

        norm_task_path = normalize_repo_path(data["task_path"])
        if norm_task_path != data["task_path"]:
            raise LeaseRecordCorruptError("Lease task_path is not canonically normalized.")
        if expected_task_directory is not None and not norm_task_path.startswith(
            expected_task_directory.rstrip("/") + "/"
        ):
            raise LeaseRecordCorruptError(
                f"Lease task_path '{norm_task_path}' outside fixed task_directory '{expected_task_directory}/'."
            )
        if task_manager is not None:
            try:
                task_manager.assert_file_namespace(norm_task_path, TaskNamespace.SIMULATED)
            except Exception as err:
                raise LeaseRecordCorruptError(
                    f"Lease task_path violates simulated namespace: {err}"
                ) from err

        # Validate timestamps & monotonic ordering
        issued_dt = _parse_utc(data["issued_at"])
        hb_dt = _parse_utc(data["last_heartbeat_at"])
        exp_dt = _parse_utc(data["expires_at"])
        if hb_dt < issued_dt:
            raise LeaseRecordCorruptError("last_heartbeat_at cannot precede issued_at.")
        if exp_dt <= hb_dt:
            raise LeaseRecordCorruptError("expires_at must be strictly after last_heartbeat_at.")

        # Validate append-only monotonic audit_trail
        entries: list[LeaseAuditEntry] = []
        prev_epoch = 0
        for idx, raw_entry in enumerate(data["audit_trail"], start=1):
            entry = LeaseAuditEntry.from_dict(raw_entry)
            if type(entry.seq) is not int or entry.seq != idx:
                raise LeaseRecordCorruptError(
                    f"Audit trail seq must be strictly contiguous 1..N; got {entry.seq} at index {idx}."
                )
            if type(entry.epoch) is not int or type(entry.fencing_token) is not int:
                raise LeaseRecordCorruptError("Audit trail epoch/fencing_token must be strict ints.")
            if entry.fencing_token != entry.epoch or entry.epoch < prev_epoch:
                raise LeaseRecordCorruptError(
                    "Audit trail fencing_token/epoch monotonicity violated."
                )
            prev_epoch = entry.epoch
            entries.append(entry)
        if entries[-1].epoch != data["epoch"] or entries[-1].operation_id != data["operation_id"]:
            raise LeaseRecordCorruptError(
                "Latest audit_trail entry must match current lease epoch and operation_id."
            )

        return cls(
            schema_version=data["schema_version"],
            namespace=data["namespace"],
            lease_id=data["lease_id"],
            claim_key=data["claim_key"],
            repo=data["repo"],
            task_id=task_id,
            task_kind=task_kind,
            revision=revision,
            task_path=norm_task_path,
            task_commit_sha=data["task_commit_sha"],
            task_blob_sha=data["task_blob_sha"],
            task_content_sha256=data["task_content_sha256"],
            claim_commit_sha=data["claim_commit_sha"],
            claim_blob_sha=data["claim_blob_sha"],
            owner_id=data["owner_id"],
            epoch=data["epoch"],
            fencing_token=data["fencing_token"],
            status=data["status"],
            issued_at=data["issued_at"],
            last_heartbeat_at=data["last_heartbeat_at"],
            expires_at=data["expires_at"],
            heartbeat_interval_seconds=data["heartbeat_interval_seconds"],
            lease_ttl_seconds=data["lease_ttl_seconds"],
            operation_id=data["operation_id"],
            previous_lease_id=data["previous_lease_id"],
            previous_epoch=data["previous_epoch"],
            audit_trail=tuple(entries),
            formal_execution_authorized=False,
        )


@dataclass(frozen=True)
class RecoveredLease:
    """Strictly validated remote lease record with Git snapshot metadata."""

    path: str
    ref_commit_sha: str
    blob_sha: str
    content_sha256: str
    record: LeaseRecord


@dataclass(frozen=True)
class PriorHolderStatusCheck:
    """Explicit pre-takeover verification evidence confirming prior holder halted safely.

    Stage 5 security invariant: takeover CANNOT proceed solely from local wall clock or
    missed heartbeat; caller must explicitly supply verifiable prior execution status and
    confirmation of no unresolved operations (otherwise takeover is denied).
    """

    prior_owner_id: str
    prior_epoch: int
    execution_halted_confirmed: bool
    no_unresolved_operations_confirmed: bool
    evidence_source: str


@dataclass(frozen=True)
class LeaseOperationResult:
    """Result of any lease lifecycle mutation or reconciliation."""

    outcome: LeaseOutcome
    claim_key: str
    owner_id: str
    operation_id: str | None
    lease_branch: str
    lease_path: str
    lease_record: LeaseRecord | None = None
    existing_lease: LeaseRecord | None = None
    lease_commit_sha: str | None = None
    lease_blob_sha: str | None = None
    reconciliation: UnknownWriteReconciliation | None = None
    detail: str = ""
    frozen: bool = False
    auto_retry_allowed: bool = False
    execution_triggered: bool = False
    formal_execution_authorized: bool = False


@dataclass(frozen=True)
class FencedWriteResult:
    """Result of a fencing-token-protected isolated artifact write."""

    claim_key: str
    owner_id: str
    fencing_token: int
    artifact_path: str
    commit_sha: str
    blob_sha: str
    operation_id: str
    execution_triggered: bool = False
    formal_execution_authorized: bool = False


class IsolatedLeaseManager:
    """Isolated GitHub-CAS persistent lease manager with monotonic fencing tokens."""

    def __init__(
        self,
        adapter: GitHubAdapter,
        *,
        coordination_branch: str,
        task_directory: str = DEFAULT_AUTHORITATIVE_SIMULATED_TASK_DIR,
        claim_directory: str,
        lease_directory: str,
        executor_id: str,
        journal: ClaimAttemptJournal | None = None,
        task_manager: TaskManager | None = None,
        safety_config: RuntimeSafetyConfig | None = None,
        heartbeat_interval_seconds: int = CANDIDATE_HEARTBEAT_INTERVAL_SECONDS,
        lease_ttl_seconds: int = CANDIDATE_LEASE_TTL_SECONDS,
        clock_skew_margin_seconds: int = CANDIDATE_CLOCK_SKEW_MARGIN_SECONDS,
        clock: Callable[[], datetime] | None = None,
        require_durable_journal: bool | None = None,
    ) -> None:
        if not isinstance(executor_id, str) or not EXECUTOR_ID_PATTERN.fullmatch(
            executor_id
        ):
            raise LeaseError(f"Invalid executor_id '{executor_id}'.")
        if type(heartbeat_interval_seconds) is not int or heartbeat_interval_seconds < 1:
            raise LeaseError("heartbeat_interval_seconds must be a positive integer.")
        if type(lease_ttl_seconds) is not int or lease_ttl_seconds <= heartbeat_interval_seconds:
            raise LeaseError(
                "lease_ttl_seconds must be a positive integer strictly greater than heartbeat_interval_seconds."
            )
        if type(clock_skew_margin_seconds) is not int or clock_skew_margin_seconds < 0:
            raise LeaseError("clock_skew_margin_seconds must be a non-negative integer.")

        norm_task_dir = normalize_repo_path(task_directory.rstrip("/"))
        norm_claim_dir = normalize_repo_path(claim_directory.rstrip("/"))
        norm_lease_dir = normalize_repo_path(lease_directory.rstrip("/"))

        # Enforce disjoint fixed isolated directories and isolated branch
        for name, d in (
            ("claim_directory", norm_claim_dir),
            ("lease_directory", norm_lease_dir),
        ):
            adapter.policy.assert_write_target(
                coordination_branch, f"{d}/__scope_probe__.json"
            )
        dirs = [norm_task_dir, norm_claim_dir, norm_lease_dir]
        for i in range(len(dirs)):
            for j in range(i + 1, len(dirs)):
                a, b = dirs[i], dirs[j]
                if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                    raise TaskNamespaceViolationError(
                        f"Coordination directories must be strictly disjoint: '{a}' overlaps '{b}'."
                    )

        resolved_safety = safety_config or RuntimeSafetyConfig()
        resolved_tm = task_manager or TaskManager(adapter, safety_config=resolved_safety)
        expected_repo = f"{adapter.policy.owner}/{adapter.policy.repo}"
        if resolved_tm.repo_full_name != expected_repo:
            raise TaskVersionConflictError(
                f"TaskManager repo '{resolved_tm.repo_full_name}' mismatches adapter repo '{expected_repo}'."
            )
        resolved_tm.assert_file_namespace(
            f"{norm_task_dir}/__scope_probe__.task.json", TaskNamespace.SIMULATED
        )

        # Default-require durable journal for ALL non-mock transports
        transport = getattr(adapter, "_transport", None)
        is_explicit_test_mock = bool(getattr(transport, "is_in_memory_test_mock", False) is True)
        must_be_durable = (
            (not is_explicit_test_mock)
            if require_durable_journal is None
            else bool(require_durable_journal)
        )
        resolved_journal = journal if journal is not None else ClaimAttemptJournal()
        if must_be_durable and not resolved_journal.is_durable:
            raise ClaimJournalError(
                "Real or non-mock GitHub lease operations require a durable file-backed "
                "ClaimAttemptJournal(journal_path=...)."
            )

        # Bind an IsolatedClaimManager strictly on the same fixed coordination scope
        self._claim_manager = IsolatedClaimManager(
            adapter,
            claim_branch=coordination_branch,
            claim_directory=norm_claim_dir,
            task_directory=norm_task_dir,
            executor_id=executor_id,
            task_manager=resolved_tm,
            safety_config=resolved_safety,
            journal=resolved_journal,
            require_durable_journal=must_be_durable,
        )

        self._adapter = adapter
        self._task_manager = resolved_tm
        self._coordination_branch = coordination_branch
        self._task_directory = norm_task_dir
        self._claim_directory = norm_claim_dir
        self._lease_directory = norm_lease_dir
        self._executor_id = executor_id
        self._journal = resolved_journal
        self._safety = resolved_safety
        self._heartbeat_interval = heartbeat_interval_seconds
        self._lease_ttl = lease_ttl_seconds
        self._clock_skew_margin = clock_skew_margin_seconds
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))

    @property
    def repo_full_name(self) -> str:
        return f"{self._adapter.policy.owner}/{self._adapter.policy.repo}"

    @property
    def coordination_branch(self) -> str:
        return self._coordination_branch

    @property
    def lease_directory(self) -> str:
        return self._lease_directory

    @property
    def journal(self) -> ClaimAttemptJournal:
        return self._journal

    @property
    def executor_id(self) -> str:
        return self._executor_id

    def lease_path_for(self, key: ClaimKey) -> str:
        return f"{self._lease_directory}/{key.task_id}__rev{key.revision}{LEASE_FILENAME_SUFFIX}"

    def _lease_journal_key(self, key: ClaimKey) -> str:
        return f"lease::{key.canonical}"

    def evaluate_expiry(
        self, lease: LeaseRecord, *, now: datetime | None = None
    ) -> LeaseExpiryState:
        """Conservatively evaluate lease expiration with explicit clock-skew safety margin."""
        cur = now if now is not None else self._clock()
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=timezone.utc)
        else:
            cur = cur.astimezone(timezone.utc)
        exp_dt = _parse_utc(lease.expires_at)
        skew_deadline = exp_dt + timedelta(seconds=self._clock_skew_margin)
        if cur < exp_dt:
            return LeaseExpiryState.VALID
        if cur < skew_deadline:
            return LeaseExpiryState.EXPIRED_WITHIN_SKEW_MARGIN
        return LeaseExpiryState.EXPIRED_PAST_SKEW_MARGIN

    def get_lease(
        self, task_id: str, revision: int, *, ref: str | None = None
    ) -> RecoveredLease | None:
        """Read and strictly validate a single lease record from the isolated branch."""
        key = ClaimKey(task_id, revision)
        path = self.lease_path_for(key)
        resolved_ref = (
            ref
            if (ref is not None and SHA40_PATTERN.fullmatch(ref))
            else self._adapter.get_ref(self._coordination_branch).commit_sha
        )
        try:
            file_obj = self._adapter.get_file(path, ref=resolved_ref)
        except GitHubNotFoundError:
            return None
        record = LeaseRecord.from_json_bytes(
            file_obj.content_bytes,
            expected_repo=self.repo_full_name,
            expected_filename=f"{task_id}__rev{revision}{LEASE_FILENAME_SUFFIX}",
            expected_task_directory=self._task_directory,
            task_manager=self._task_manager,
        )
        return RecoveredLease(
            path=path,
            ref_commit_sha=resolved_ref,
            blob_sha=file_obj.blob_sha,
            content_sha256=file_obj.content_sha256,
            record=record,
        )

    def recover_all_leases(
        self, *, ref: str | None = None
    ) -> tuple[RecoveredLease, ...]:
        """Recover and strictly validate ALL lease records in `lease_directory` (fail-closed)."""
        resolved_commit = (
            ref
            if (ref is not None and SHA40_PATTERN.fullmatch(ref))
            else self._adapter.get_ref(self._coordination_branch).commit_sha
        )
        try:
            tree_listing = self._adapter.list_directory_complete(
                self._lease_directory, ref=resolved_commit
            )
        except GitHubNotFoundError:
            return ()

        recovered: list[RecoveredLease] = []
        seen_keys: set[str] = set()
        for entry in tree_listing.entries:
            if entry.entry_type != "file" or not entry.name.endswith(LEASE_FILENAME_SUFFIX):
                continue
            file_obj = self._adapter.get_file(entry.path, ref=resolved_commit)
            if file_obj.blob_sha != entry.blob_sha:
                raise LeaseRecordCorruptError(
                    f"Blob SHA drift on lease file '{entry.path}'@{resolved_commit[:8]}."
                )
            record = LeaseRecord.from_json_bytes(
                file_obj.content_bytes,
                expected_repo=self.repo_full_name,
                expected_filename=entry.name,
                expected_task_directory=self._task_directory,
                task_manager=self._task_manager,
            )
            if record.claim_key in seen_keys:
                raise LeaseRecordCorruptError(
                    f"Duplicate lease claim_key '{record.claim_key}' during recovery."
                )
            seen_keys.add(record.claim_key)
            recovered.append(
                RecoveredLease(
                    path=entry.path,
                    ref_commit_sha=resolved_commit,
                    blob_sha=file_obj.blob_sha,
                    content_sha256=file_obj.content_sha256,
                    record=record,
                )
            )
        return tuple(recovered)

    def _assert_no_unresolved_journal_intents(self, key: ClaimKey) -> None:
        for jkey in (key.canonical, self._lease_journal_key(key)):
            frozen = self._journal.has_frozen_attempt(jkey)
            if frozen is not None:
                raise ClaimFrozenError(
                    f"Key '{jkey}' is frozen by unresolved intent "
                    f"(operation_id='{frozen.operation_id}', state='{frozen.state}'); "
                    "reconcile before any lease mutation."
                )

    def _execute_cas_lease_write(
        self,
        *,
        key: ClaimKey,
        new_record: LeaseRecord,
        expected_branch_sha: str,
        expected_file_sha: str | None,
        commit_headline: str,
        success_outcome: LeaseOutcome,
        detail: str,
    ) -> LeaseOperationResult:
        lease_path = self.lease_path_for(key)
        payload_bytes = new_record.to_json_bytes()
        # Self-validate serialized record strictly before writing
        LeaseRecord.from_json_bytes(
            payload_bytes,
            expected_repo=self.repo_full_name,
            expected_filename=f"{key.task_id}__rev{key.revision}{LEASE_FILENAME_SUFFIX}",
            expected_task_directory=self._task_directory,
            task_manager=self._task_manager,
        )
        payload_sha256 = compute_sha256(payload_bytes)
        op_id = new_record.operation_id
        jkey = self._lease_journal_key(key)

        pending = PendingClaimAttempt(
            operation_id=op_id,
            claim_key=jkey,
            task_id=key.task_id,
            revision=key.revision,
            executor_id=self._executor_id,
            claim_branch=self._coordination_branch,
            claim_path=lease_path,
            expected_branch_sha=expected_branch_sha,
            payload_sha256=payload_sha256,
            created_at=new_record.last_heartbeat_at,
            state="PENDING_BEFORE_SEND",
        )
        # Single-lock atomic check-and-register BEFORE send!
        self._journal.check_and_record_pending(pending, enforce_unfrozen_key=True)

        def _verify_saved(_intent: PendingWriteIntent) -> None:
            if self._journal.get(op_id) is None:
                raise ClaimJournalError(
                    f"Pre-send invariant violated: lease op '{op_id}' missing from journal."
                )

        try:
            write_res = self._adapter.controlled_write_file(
                branch=self._coordination_branch,
                path=lease_path,
                content_bytes=payload_bytes,
                commit_message=commit_headline,
                expected_branch_sha=expected_branch_sha,
                expected_file_sha=expected_file_sha,
                operation_id=op_id,
                on_before_send=_verify_saved,
            )
            self._journal.update_state(op_id, "CLAIMED")
            return LeaseOperationResult(
                outcome=success_outcome,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                operation_id=op_id,
                lease_branch=self._coordination_branch,
                lease_path=lease_path,
                lease_record=new_record,
                lease_commit_sha=write_res.commit_sha,
                lease_blob_sha=write_res.blob_sha,
                detail=detail,
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )
        except GitHubConflictError as err:
            try:
                latest_head = self._adapter.get_ref(self._coordination_branch).commit_sha
                reread = self.get_lease(key.task_id, key.revision, ref=latest_head)
            except LeaseRecordCorruptError as corrupt_err:
                self._journal.update_state(
                    op_id, "UNKNOWN_FROZEN", last_error=str(corrupt_err)
                )
                raise
            except Exception as q_err:
                self._journal.update_state(
                    op_id, "UNKNOWN_FROZEN", last_error=str(q_err)
                )
                return LeaseOperationResult(
                    outcome=LeaseOutcome.UNKNOWN_FROZEN,
                    claim_key=key.canonical,
                    owner_id=self._executor_id,
                    operation_id=op_id,
                    lease_branch=self._coordination_branch,
                    lease_path=lease_path,
                    detail=f"Post-conflict lease query failed ({q_err}); frozen.",
                    frozen=True,
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )

            if reread is not None and reread.record.operation_id == op_id:
                try:
                    rec = self._adapter.reconcile_unknown_write(
                        branch=self._coordination_branch,
                        path=lease_path,
                        expected_branch_sha=expected_branch_sha,
                        expected_content_sha256=payload_sha256,
                        operation_id=op_id,
                    )
                except Exception as rec_err:
                    self._journal.update_state(
                        op_id, "UNKNOWN_FROZEN", last_error=str(rec_err)
                    )
                    return LeaseOperationResult(
                        outcome=LeaseOutcome.UNKNOWN_FROZEN,
                        claim_key=key.canonical,
                        owner_id=self._executor_id,
                        operation_id=op_id,
                        lease_branch=self._coordination_branch,
                        lease_path=lease_path,
                        detail=f"Post-conflict reconciliation failed ({rec_err}); frozen.",
                        frozen=True,
                        auto_retry_allowed=False,
                        execution_triggered=False,
                        formal_execution_authorized=False,
                    )
                if rec.outcome == "APPLIED_VERIFIED_BY_OP_ID":
                    self._journal.update_state(op_id, "CLAIMED")
                    return LeaseOperationResult(
                        outcome=LeaseOutcome.VERIFIED_BY_OP_ID,
                        claim_key=key.canonical,
                        owner_id=self._executor_id,
                        operation_id=op_id,
                        lease_branch=self._coordination_branch,
                        lease_path=lease_path,
                        lease_record=reread.record,
                        existing_lease=reread.record,
                        lease_commit_sha=rec.matched_commit_sha,
                        lease_blob_sha=reread.blob_sha,
                        reconciliation=rec,
                        detail="Verified own lease write via Operation-Id on conflict reread.",
                        frozen=False,
                        auto_retry_allowed=False,
                        execution_triggered=False,
                        formal_execution_authorized=False,
                    )
                # Same op_id but unproven attribution -> MUST stay UNKNOWN_FROZEN!
                self._journal.update_state(
                    op_id, "UNKNOWN_FROZEN", last_error=f"Unproven same op_id ({rec.outcome})"
                )
                return LeaseOperationResult(
                    outcome=LeaseOutcome.UNKNOWN_FROZEN,
                    claim_key=key.canonical,
                    owner_id=self._executor_id,
                    operation_id=op_id,
                    lease_branch=self._coordination_branch,
                    lease_path=lease_path,
                    existing_lease=reread.record,
                    lease_commit_sha=latest_head,
                    lease_blob_sha=reread.blob_sha,
                    reconciliation=rec,
                    detail=f"Same operation_id unproven ({rec.outcome}); keeping UNKNOWN_FROZEN.",
                    frozen=True,
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )

            self._journal.update_state(op_id, "CONFLICT", last_error=str(err))
            return LeaseOperationResult(
                outcome=LeaseOutcome.CONFLICT_CAS,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                operation_id=op_id,
                lease_branch=self._coordination_branch,
                lease_path=lease_path,
                existing_lease=reread.record if reread else None,
                lease_commit_sha=latest_head,
                lease_blob_sha=reread.blob_sha if reread else None,
                detail=f"Atomic CAS conflict ({err}); re-read remote lease without overwriting.",
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )
        except (
            GitHubTimeoutError,
            GitHubNetworkError,
            GitHubServerError,
            GitHubReadbackMismatchError,
            GitHubAdapterError,
        ) as err:
            self._journal.update_state(op_id, "UNKNOWN_FROZEN", last_error=str(err))
            return LeaseOperationResult(
                outcome=LeaseOutcome.UNKNOWN_FROZEN,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                operation_id=op_id,
                lease_branch=self._coordination_branch,
                lease_path=lease_path,
                detail=(
                    f"Uncertain lease write outcome ({type(err).__name__}: {err}); "
                    f"frozen with operation_id='{op_id}'."
                ),
                frozen=True,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

    def create_lease(
        self,
        task_id: str,
        revision: int,
        *,
        claim_commit_sha: str,
        operation_id: str | None = None,
        observed_branch_sha: str | None = None,
    ) -> LeaseOperationResult:
        """Create initial Epoch-1 persistent lease strictly bound to an existing verified claim.

        Guarantees:
        - Verifies the original `.claim.json` at `claim_commit_sha` (NEVER overwrites it!).
        - Requires caller `executor_id` == original claim's `executor_id`.
        - Re-verifies authoritative task version at `expected_branch_sha`.
        - Rejects duplicate lease creation (`ALREADY_LEASED`).
        """
        key = ClaimKey(task_id, revision)
        if not SHA40_PATTERN.fullmatch(claim_commit_sha):
            raise LeaseError(f"claim_commit_sha must be a 40-hex commit SHA; got '{claim_commit_sha}'.")
        self._assert_no_unresolved_journal_intents(key)

        expected_branch_sha = (
            observed_branch_sha
            if observed_branch_sha is not None
            else self._adapter.get_ref(self._coordination_branch).commit_sha
        )
        if not SHA40_PATTERN.fullmatch(expected_branch_sha):
            raise TaskVersionConflictError("observed_branch_sha must be a 40-hex commit SHA.")

        # Verify immutable claim record exists & belongs to this executor
        claim = self._claim_manager.get_existing_claim(
            task_id, revision, ref=claim_commit_sha
        )
        if claim is None:
            raise LeaseError(
                f"Cannot create lease: verified claim for '{key.canonical}' not found at commit {claim_commit_sha[:8]}."
            )
        if claim.record.executor_id != self._executor_id:
            raise LeaseOwnershipError(
                f"Executor '{self._executor_id}' cannot create initial lease for claim owned by '{claim.record.executor_id}'."
            )

        # Ensure claim still exists identically at expected_branch_sha (history preserved)
        claim_at_head = self._claim_manager.get_existing_claim(
            task_id, revision, ref=expected_branch_sha
        )
        if claim_at_head is None or claim_at_head.blob_sha != claim.blob_sha:
            raise TaskVersionConflictError(
                f"Claim history integrity mismatch for '{key.canonical}' between {claim_commit_sha[:8]} and {expected_branch_sha[:8]}."
            )

        # Verify authoritative task snapshot bound to expected_branch_sha
        reverified_task = self._task_manager.load_and_bind_task(
            claim.record.task_path,
            commit_sha=claim.record.task_commit_sha,
            namespace=TaskNamespace.SIMULATED,
            expected_repo=self.repo_full_name,
            expected_blob_sha=claim.record.task_blob_sha,
            expected_content_sha256=claim.record.task_content_sha256,
            expected_task_id=task_id,
            expected_revision=revision,
            strict_schema=True,
        )
        auth_ver = self._task_manager.verify_authoritative_task_version(
            task_directory=self._task_directory,
            authority_commit_sha=expected_branch_sha,
            candidate=reverified_task,
        )
        if not auth_ver.is_latest:
            raise TaskVersionConflictError(
                f"Cannot create lease for obsolete revision {revision}; latest published is {auth_ver.latest_published_revision}."
            )

        # Fail-closed check of existing leases at expected_branch_sha
        existing = self.get_lease(task_id, revision, ref=expected_branch_sha)
        if existing is not None:
            return LeaseOperationResult(
                outcome=LeaseOutcome.ALREADY_LEASED,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                operation_id=None,
                lease_branch=self._coordination_branch,
                lease_path=self.lease_path_for(key),
                existing_lease=existing.record,
                lease_commit_sha=expected_branch_sha,
                lease_blob_sha=existing.blob_sha,
                detail=f"Lease already exists for '{key.canonical}' (epoch={existing.record.epoch}, owner={existing.record.owner_id}).",
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise LeaseError(f"Invalid operation_id '{op_id}'.")

        now_dt = self._clock()
        now_iso = _format_utc(now_dt)
        exp_iso = _format_utc(now_dt + timedelta(seconds=self._lease_ttl))
        lease_id = generate_lease_id()

        audit_entry = LeaseAuditEntry(
            seq=1,
            action="CREATE",
            epoch=1,
            fencing_token=1,
            lease_id=lease_id,
            owner_id=self._executor_id,
            operation_id=op_id,
            timestamp=now_iso,
            expected_head_oid=expected_branch_sha,
            detail=f"Initial isolated lease epoch=1 created from claim_commit={claim_commit_sha[:8]}",
        )
        new_lease = LeaseRecord(
            schema_version="1.0",
            namespace=TaskNamespace.SIMULATED.value,
            lease_id=lease_id,
            claim_key=key.canonical,
            repo=self.repo_full_name,
            task_id=task_id,
            task_kind=claim.record.task_kind,
            revision=revision,
            task_path=claim.record.task_path,
            task_commit_sha=claim.record.task_commit_sha,
            task_blob_sha=claim.record.task_blob_sha,
            task_content_sha256=claim.record.task_content_sha256,
            claim_commit_sha=claim_commit_sha,
            claim_blob_sha=claim.blob_sha,
            owner_id=self._executor_id,
            epoch=1,
            fencing_token=1,
            status=LeaseStatus.ACTIVE.value,
            issued_at=now_iso,
            last_heartbeat_at=now_iso,
            expires_at=exp_iso,
            heartbeat_interval_seconds=self._heartbeat_interval,
            lease_ttl_seconds=self._lease_ttl,
            operation_id=op_id,
            previous_lease_id=None,
            previous_epoch=None,
            audit_trail=(audit_entry,),
            formal_execution_authorized=False,
        )

        return self._execute_cas_lease_write(
            key=key,
            new_record=new_lease,
            expected_branch_sha=expected_branch_sha,
            expected_file_sha=None,
            commit_headline=f"lease(create): {key.canonical} epoch=1 by {self._executor_id}",
            success_outcome=LeaseOutcome.CREATED,
            detail="Atomic GraphQL expectedHeadOid lease epoch=1 created.",
        )

    def renew_lease(
        self,
        task_id: str,
        revision: int,
        *,
        expected_epoch: int,
        operation_id: str | None = None,
        observed_branch_sha: str | None = None,
    ) -> LeaseOperationResult:
        """Renew heartbeat & extend TTL for an ACTIVE lease verifying owner, epoch, and HEAD."""
        key = ClaimKey(task_id, revision)
        if type(expected_epoch) is not int or expected_epoch < 1:
            raise LeaseError("expected_epoch must be a positive integer.")
        self._assert_no_unresolved_journal_intents(key)

        expected_branch_sha = (
            observed_branch_sha
            if observed_branch_sha is not None
            else self._adapter.get_ref(self._coordination_branch).commit_sha
        )
        current = self.get_lease(task_id, revision, ref=expected_branch_sha)
        if current is None:
            raise LeaseError(f"Lease for '{key.canonical}' not found at {expected_branch_sha[:8]}.")
        rec = current.record

        if rec.epoch != expected_epoch or rec.fencing_token != expected_epoch:
            raise StaleFencingTokenError(
                f"Stale fencing token/epoch on renew: caller presented epoch={expected_epoch}, "
                f"authoritative remote epoch={rec.epoch} (owner={rec.owner_id})."
            )
        if rec.owner_id != self._executor_id:
            raise LeaseOwnershipError(
                f"Executor '{self._executor_id}' cannot renew lease owned by '{rec.owner_id}'."
            )
        if LeaseStatus(rec.status) is not LeaseStatus.ACTIVE:
            raise LeaseStateTransitionError(
                f"Cannot renew lease in non-ACTIVE status '{rec.status}'."
            )

        now_dt = self._clock()
        expiry_state = self.evaluate_expiry(rec, now=now_dt)
        if expiry_state is not LeaseExpiryState.VALID:
            raise LeaseStateTransitionError(
                f"Cannot renew expired lease (state={expiry_state.value}, expires_at={rec.expires_at})."
            )

        # Guard against backward local clock jump relative to last_heartbeat_at
        prev_hb_dt = _parse_utc(rec.last_heartbeat_at)
        effective_hb_dt = now_dt if now_dt >= prev_hb_dt else prev_hb_dt
        hb_iso = _format_utc(effective_hb_dt)
        new_exp_dt = effective_hb_dt + timedelta(seconds=self._lease_ttl)
        prev_exp_dt = _parse_utc(rec.expires_at)
        if new_exp_dt <= prev_exp_dt:
            new_exp_dt = prev_exp_dt + timedelta(seconds=1)
        exp_iso = _format_utc(new_exp_dt)

        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise LeaseError(f"Invalid operation_id '{op_id}'.")

        next_seq = len(rec.audit_trail) + 1
        audit_entry = LeaseAuditEntry(
            seq=next_seq,
            action="RENEW",
            epoch=rec.epoch,
            fencing_token=rec.fencing_token,
            lease_id=rec.lease_id,
            owner_id=self._executor_id,
            operation_id=op_id,
            timestamp=hb_iso,
            expected_head_oid=expected_branch_sha,
            detail=f"Heartbeat renewed epoch={rec.epoch}; expires_at={exp_iso}",
        )
        updated = LeaseRecord(
            schema_version=rec.schema_version,
            namespace=rec.namespace,
            lease_id=rec.lease_id,
            claim_key=rec.claim_key,
            repo=rec.repo,
            task_id=rec.task_id,
            task_kind=rec.task_kind,
            revision=rec.revision,
            task_path=rec.task_path,
            task_commit_sha=rec.task_commit_sha,
            task_blob_sha=rec.task_blob_sha,
            task_content_sha256=rec.task_content_sha256,
            claim_commit_sha=rec.claim_commit_sha,
            claim_blob_sha=rec.claim_blob_sha,
            owner_id=rec.owner_id,
            epoch=rec.epoch,
            fencing_token=rec.fencing_token,
            status=LeaseStatus.ACTIVE.value,
            issued_at=rec.issued_at,
            last_heartbeat_at=hb_iso,
            expires_at=exp_iso,
            heartbeat_interval_seconds=self._heartbeat_interval,
            lease_ttl_seconds=self._lease_ttl,
            operation_id=op_id,
            previous_lease_id=rec.previous_lease_id,
            previous_epoch=rec.previous_epoch,
            audit_trail=rec.audit_trail + (audit_entry,),
            formal_execution_authorized=False,
        )

        return self._execute_cas_lease_write(
            key=key,
            new_record=updated,
            expected_branch_sha=expected_branch_sha,
            expected_file_sha=current.blob_sha,
            commit_headline=f"lease(renew): {key.canonical} epoch={rec.epoch} by {self._executor_id}",
            success_outcome=LeaseOutcome.RENEWED,
            detail=f"Heartbeat renewed for epoch={rec.epoch}; new expires_at={exp_iso}.",
        )

    def release_lease(
        self,
        task_id: str,
        revision: int,
        *,
        expected_epoch: int,
        reason: str = "isolated test safe release",
        operation_id: str | None = None,
        observed_branch_sha: str | None = None,
    ) -> LeaseOperationResult:
        """Safely release an ACTIVE lease verifying owner, epoch, and HEAD (rejects duplicate release)."""
        key = ClaimKey(task_id, revision)
        if type(expected_epoch) is not int or expected_epoch < 1:
            raise LeaseError("expected_epoch must be a positive integer.")
        self._assert_no_unresolved_journal_intents(key)

        expected_branch_sha = (
            observed_branch_sha
            if observed_branch_sha is not None
            else self._adapter.get_ref(self._coordination_branch).commit_sha
        )
        current = self.get_lease(task_id, revision, ref=expected_branch_sha)
        if current is None:
            raise LeaseError(f"Lease for '{key.canonical}' not found at {expected_branch_sha[:8]}.")
        rec = current.record

        if rec.epoch != expected_epoch or rec.fencing_token != expected_epoch:
            raise StaleFencingTokenError(
                f"Stale fencing token/epoch on release: caller epoch={expected_epoch}, "
                f"authoritative remote epoch={rec.epoch}."
            )
        if rec.owner_id != self._executor_id:
            raise LeaseOwnershipError(
                f"Executor '{self._executor_id}' cannot release lease owned by '{rec.owner_id}'."
            )
        if LeaseStatus(rec.status) is not LeaseStatus.ACTIVE:
            raise LeaseStateTransitionError(
                f"Illegal release: lease '{key.canonical}' is already in terminal/non-ACTIVE status '{rec.status}'."
            )

        now_dt = self._clock()
        prev_hb_dt = _parse_utc(rec.last_heartbeat_at)
        rel_dt = now_dt if now_dt >= prev_hb_dt else prev_hb_dt
        rel_iso = _format_utc(rel_dt)
        exp_dt = _parse_utc(rec.expires_at)
        if exp_dt <= rel_dt:
            exp_dt = rel_dt + timedelta(seconds=1)
        exp_iso = _format_utc(exp_dt)

        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise LeaseError(f"Invalid operation_id '{op_id}'.")

        audit_entry = LeaseAuditEntry(
            seq=len(rec.audit_trail) + 1,
            action="RELEASE",
            epoch=rec.epoch,
            fencing_token=rec.fencing_token,
            lease_id=rec.lease_id,
            owner_id=self._executor_id,
            operation_id=op_id,
            timestamp=rel_iso,
            expected_head_oid=expected_branch_sha,
            detail=f"Safe release: {reason.strip() or 'released'}",
        )
        released = LeaseRecord(
            schema_version=rec.schema_version,
            namespace=rec.namespace,
            lease_id=rec.lease_id,
            claim_key=rec.claim_key,
            repo=rec.repo,
            task_id=rec.task_id,
            task_kind=rec.task_kind,
            revision=rec.revision,
            task_path=rec.task_path,
            task_commit_sha=rec.task_commit_sha,
            task_blob_sha=rec.task_blob_sha,
            task_content_sha256=rec.task_content_sha256,
            claim_commit_sha=rec.claim_commit_sha,
            claim_blob_sha=rec.claim_blob_sha,
            owner_id=rec.owner_id,
            epoch=rec.epoch,
            fencing_token=rec.fencing_token,
            status=LeaseStatus.RELEASED.value,
            issued_at=rec.issued_at,
            last_heartbeat_at=rel_iso,
            expires_at=exp_iso,
            heartbeat_interval_seconds=rec.heartbeat_interval_seconds,
            lease_ttl_seconds=rec.lease_ttl_seconds,
            operation_id=op_id,
            previous_lease_id=rec.previous_lease_id,
            previous_epoch=rec.previous_epoch,
            audit_trail=rec.audit_trail + (audit_entry,),
            formal_execution_authorized=False,
        )

        return self._execute_cas_lease_write(
            key=key,
            new_record=released,
            expected_branch_sha=expected_branch_sha,
            expected_file_sha=current.blob_sha,
            commit_headline=f"lease(release): {key.canonical} epoch={rec.epoch} by {self._executor_id}",
            success_outcome=LeaseOutcome.RELEASED,
            detail=f"Lease epoch={rec.epoch} safely released.",
        )

    def takeover_lease(
        self,
        task_id: str,
        revision: int,
        *,
        expected_prior_owner: str,
        expected_prior_epoch: int,
        prior_status_evidence: PriorHolderStatusCheck | None,
        operation_id: str | None = None,
        observed_branch_sha: str | None = None,
    ) -> LeaseOperationResult:
        """Safely take over an expired ACTIVE lease, monotonically incrementing epoch/fencing_token.

        Conservative safety rules (Section VI):
        - NEVER takes over solely from local time or a missed heartbeat.
        - Requires `EXPIRED_PAST_SKEW_MARGIN` (`now >= expires_at + clock_skew_margin`).
        - Requires explicit `prior_status_evidence` confirming prior execution halted AND
          zero unresolved operations, PLUS zero unresolved intents in local durable journal.
        - Atomically increments `epoch = prior_epoch + 1` and `fencing_token = epoch`,
          preserving full `audit_trail` and original `claim_commit_sha` untouched.
        """
        key = ClaimKey(task_id, revision)
        if type(expected_prior_epoch) is not int or expected_prior_epoch < 1:
            raise LeaseError("expected_prior_epoch must be a positive integer.")
        self._assert_no_unresolved_journal_intents(key)

        expected_branch_sha = (
            observed_branch_sha
            if observed_branch_sha is not None
            else self._adapter.get_ref(self._coordination_branch).commit_sha
        )
        current = self.get_lease(task_id, revision, ref=expected_branch_sha)
        if current is None:
            raise LeaseError(f"Lease for '{key.canonical}' not found at {expected_branch_sha[:8]}.")
        rec = current.record
        lease_path = self.lease_path_for(key)

        if rec.epoch != expected_prior_epoch or rec.owner_id != expected_prior_owner:
            raise StaleFencingTokenError(
                f"Takeover precondition mismatch: expected (owner={expected_prior_owner}, "
                f"epoch={expected_prior_epoch}), authoritative remote is (owner={rec.owner_id}, epoch={rec.epoch})."
            )
        if LeaseStatus(rec.status) is not LeaseStatus.ACTIVE:
            return LeaseOperationResult(
                outcome=LeaseOutcome.TAKEOVER_DENIED_UNSAFE,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                operation_id=None,
                lease_branch=self._coordination_branch,
                lease_path=lease_path,
                existing_lease=rec,
                detail=f"Takeover denied: lease status is '{rec.status}' (must be ACTIVE).",
                frozen=(LeaseStatus(rec.status) is LeaseStatus.FROZEN_UNKNOWN),
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        now_dt = self._clock()
        expiry_state = self.evaluate_expiry(rec, now=now_dt)
        if expiry_state is not LeaseExpiryState.EXPIRED_PAST_SKEW_MARGIN:
            return LeaseOperationResult(
                outcome=LeaseOutcome.TAKEOVER_DENIED_UNSAFE,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                operation_id=None,
                lease_branch=self._coordination_branch,
                lease_path=lease_path,
                existing_lease=rec,
                detail=(
                    f"Takeover denied: lease is {expiry_state.value} "
                    f"(expires_at={rec.expires_at}, skew_margin={self._clock_skew_margin}s); "
                    "cannot take over before expiration + clock-skew safety margin."
                ),
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        # Mandatory prior execution status & unresolved-op verification (never time-only!)
        if (
            prior_status_evidence is None
            or prior_status_evidence.prior_owner_id != rec.owner_id
            or prior_status_evidence.prior_epoch != rec.epoch
            or prior_status_evidence.execution_halted_confirmed is not True
            or prior_status_evidence.no_unresolved_operations_confirmed is not True
            or not prior_status_evidence.evidence_source.strip()
        ):
            return LeaseOperationResult(
                outcome=LeaseOutcome.TAKEOVER_DENIED_UNSAFE,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                operation_id=None,
                lease_branch=self._coordination_branch,
                lease_path=lease_path,
                existing_lease=rec,
                detail=(
                    "Takeover denied: cannot take over solely on elapsed time/missed heartbeat; "
                    "prior holder execution halt and zero unresolved operations are unconfirmed. "
                    "Keep frozen and escalate for human inspection."
                ),
                frozen=True,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise LeaseError(f"Invalid operation_id '{op_id}'.")

        new_epoch = rec.epoch + 1
        new_lease_id = generate_lease_id()
        now_iso = _format_utc(now_dt)
        exp_iso = _format_utc(now_dt + timedelta(seconds=self._lease_ttl))

        audit_entry = LeaseAuditEntry(
            seq=len(rec.audit_trail) + 1,
            action="TAKEOVER",
            epoch=new_epoch,
            fencing_token=new_epoch,
            lease_id=new_lease_id,
            owner_id=self._executor_id,
            operation_id=op_id,
            timestamp=now_iso,
            expected_head_oid=expected_branch_sha,
            detail=(
                f"Safe takeover from {rec.owner_id} (epoch={rec.epoch}) -> "
                f"{self._executor_id} (epoch={new_epoch}); evidence={prior_status_evidence.evidence_source}"
            ),
        )
        taken_over = LeaseRecord(
            schema_version=rec.schema_version,
            namespace=rec.namespace,
            lease_id=new_lease_id,
            claim_key=rec.claim_key,
            repo=rec.repo,
            task_id=rec.task_id,
            task_kind=rec.task_kind,
            revision=rec.revision,
            task_path=rec.task_path,
            task_commit_sha=rec.task_commit_sha,
            task_blob_sha=rec.task_blob_sha,
            task_content_sha256=rec.task_content_sha256,
            claim_commit_sha=rec.claim_commit_sha,
            claim_blob_sha=rec.claim_blob_sha,
            owner_id=self._executor_id,
            epoch=new_epoch,
            fencing_token=new_epoch,
            status=LeaseStatus.ACTIVE.value,
            issued_at=now_iso,
            last_heartbeat_at=now_iso,
            expires_at=exp_iso,
            heartbeat_interval_seconds=self._heartbeat_interval,
            lease_ttl_seconds=self._lease_ttl,
            operation_id=op_id,
            previous_lease_id=rec.lease_id,
            previous_epoch=rec.epoch,
            audit_trail=rec.audit_trail + (audit_entry,),
            formal_execution_authorized=False,
        )

        return self._execute_cas_lease_write(
            key=key,
            new_record=taken_over,
            expected_branch_sha=expected_branch_sha,
            expected_file_sha=current.blob_sha,
            commit_headline=(
                f"lease(takeover): {key.canonical} epoch={rec.epoch}->{new_epoch} by {self._executor_id}"
            ),
            success_outcome=LeaseOutcome.TAKEN_OVER,
            detail=f"Safe takeover succeeded: monotonic fencing_token={new_epoch} issued to {self._executor_id}.",
        )

    def verify_fenced_write_authority(
        self,
        task_id: str,
        revision: int,
        *,
        fencing_token: int,
        ref: str | None = None,
    ) -> RecoveredLease:
        """Verify holder owns an unexpired ACTIVE lease matching exact highest fencing_token."""
        if type(fencing_token) is not int or fencing_token < 1:
            raise StaleFencingTokenError(f"Invalid fencing_token: {fencing_token!r}.")
        current = self.get_lease(task_id, revision, ref=ref)
        if current is None:
            raise StaleFencingTokenError(
                f"Protected write rejected: no active lease exists for '{task_id}@r{revision}'."
            )
        rec = current.record
        if fencing_token < rec.fencing_token or fencing_token != rec.epoch:
            raise StaleFencingTokenError(
                f"Protected write rejected: stale fencing_token={fencing_token} "
                f"(authoritative remote fencing_token={rec.fencing_token}, owner={rec.owner_id})."
            )
        if rec.owner_id != self._executor_id:
            raise LeaseOwnershipError(
                f"Protected write rejected: lease epoch={rec.epoch} is owned by '{rec.owner_id}', not '{self._executor_id}'."
            )
        if LeaseStatus(rec.status) is not LeaseStatus.ACTIVE:
            raise LeaseStateTransitionError(
                f"Protected write rejected: lease status is '{rec.status}' (must be ACTIVE)."
            )
        if self.evaluate_expiry(rec) is not LeaseExpiryState.VALID:
            raise StaleFencingTokenError(
                f"Protected write rejected: lease epoch={rec.epoch} expired at {rec.expires_at}."
            )
        return current

    def fenced_isolated_write(
        self,
        task_id: str,
        revision: int,
        *,
        fencing_token: int,
        artifact_path: str,
        content_bytes: bytes,
        operation_id: str | None = None,
    ) -> FencedWriteResult:
        """Perform a harmless isolated artifact write fenced by authoritative lease token + HEAD CAS."""
        key = ClaimKey(task_id, revision)
        norm_artifact = normalize_repo_path(artifact_path)
        # Disallow overwriting claim, lease, or task files via fenced artifact write!
        for protected_dir in (self._task_directory, self._claim_directory, self._lease_directory):
            if norm_artifact.startswith(protected_dir + "/"):
                raise TaskNamespaceViolationError(
                    f"Fenced artifact write cannot overwrite coordination directory '{protected_dir}/'."
                )
        self._adapter.policy.assert_write_target(self._coordination_branch, norm_artifact)

        head_sha = self._adapter.get_ref(self._coordination_branch).commit_sha
        # Strictly verify fencing token against authoritative remote lease at head_sha
        self.verify_fenced_write_authority(
            task_id, revision, fencing_token=fencing_token, ref=head_sha
        )

        existing_sha: str | None = None
        try:
            existing_sha = self._adapter.get_file(norm_artifact, ref=head_sha).blob_sha
        except GitHubNotFoundError:
            existing_sha = None

        op_id = operation_id or generate_operation_id()
        res = self._adapter.controlled_write_file(
            branch=self._coordination_branch,
            path=norm_artifact,
            content_bytes=content_bytes,
            commit_message=f"fenced(isolated): {key.canonical} token={fencing_token} by {self._executor_id}",
            expected_branch_sha=head_sha,
            expected_file_sha=existing_sha,
            operation_id=op_id,
        )
        return FencedWriteResult(
            claim_key=key.canonical,
            owner_id=self._executor_id,
            fencing_token=fencing_token,
            artifact_path=norm_artifact,
            commit_sha=res.commit_sha,
            blob_sha=res.blob_sha,
            operation_id=op_id,
            execution_triggered=False,
            formal_execution_authorized=False,
        )

    def reconcile_frozen_lease(self, operation_id: str) -> LeaseOperationResult:
        """Observe remote state for any unresolved lease intent without blind retries."""
        attempt = self._journal.get(operation_id)
        if attempt is None:
            raise LeaseError(
                f"No lease attempt found in journal for operation_id '{operation_id}'."
            )
        key = ClaimKey(attempt.task_id, attempt.revision)
        rec = self._adapter.reconcile_unknown_write(
            branch=attempt.claim_branch,
            path=attempt.claim_path,
            expected_branch_sha=attempt.expected_branch_sha,
            expected_content_sha256=attempt.payload_sha256,
            operation_id=attempt.operation_id,
        )

        if rec.outcome == "APPLIED_VERIFIED_BY_OP_ID":
            loaded = self.get_lease(attempt.task_id, attempt.revision, ref=rec.remote_branch_sha)
            if loaded is None or loaded.record.operation_id != attempt.operation_id:
                raise LeaseRecordCorruptError(
                    f"Reconciled commit matched op_id '{attempt.operation_id}' but lease record mismatches."
                )
            self._journal.update_state(operation_id, "CLAIMED")
            return LeaseOperationResult(
                outcome=LeaseOutcome.VERIFIED_BY_OP_ID,
                claim_key=key.canonical,
                owner_id=attempt.executor_id,
                operation_id=attempt.operation_id,
                lease_branch=attempt.claim_branch,
                lease_path=attempt.claim_path,
                lease_record=loaded.record,
                existing_lease=loaded.record,
                lease_commit_sha=rec.matched_commit_sha,
                lease_blob_sha=rec.remote_blob_sha,
                reconciliation=rec,
                detail="Verified lease write via exact standalone Operation-Id + parent + SHA-256.",
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        # Attribution unproven -> remain frozen (never mark lost/applied without proof!)
        if attempt.state == "PENDING_BEFORE_SEND":
            self._journal.update_state(
                operation_id,
                "UNKNOWN_FROZEN",
                last_error=f"Reconciliation inconclusive ({rec.outcome})",
            )
        loaded = self.get_lease(attempt.task_id, attempt.revision, ref=rec.remote_branch_sha)
        return LeaseOperationResult(
            outcome=LeaseOutcome.UNKNOWN_FROZEN,
            claim_key=key.canonical,
            owner_id=attempt.executor_id,
            operation_id=attempt.operation_id,
            lease_branch=attempt.claim_branch,
            lease_path=attempt.claim_path,
            existing_lease=loaded.record if loaded else None,
            lease_commit_sha=rec.remote_branch_sha,
            lease_blob_sha=rec.remote_blob_sha,
            reconciliation=rec,
            detail=f"Lease write attribution unproven ({rec.outcome}); remains UNKNOWN_FROZEN.",
            frozen=True,
            auto_retry_allowed=False,
            execution_triggered=False,
            formal_execution_authorized=False,
        )
