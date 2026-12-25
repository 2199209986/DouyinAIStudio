"""Isolated Persistent Lease State Machine & Concurrency Control (DY-DEV-001-05-R1 V1.0).

Stage 5-R1 Security & Durability Guarantees:
- P0-01 (Protected Artifact Write Journal & Unified Freeze Scope):
  - `fenced_isolated_write` atomically checks unified per-task unresolved intents across
    claim, lease, AND artifact scopes under ONE journal lock, persists `PENDING_BEFORE_SEND`
    (binding target path, content SHA-256, task_commit_sha, epoch, fencing_token, owner_id,
    expected HEAD, and operation_id) BEFORE sending GraphQL CAS, enforces read-back, freezes
    ALL uncertain outcomes (`UNKNOWN_FROZEN`), prohibits blind retries, and supports post-restart
    reconciliation (`reconcile_frozen_artifact_write`).
  - Renew, release, and takeover also enforce the exact same unified per-task unresolved scope.
- P0-02 (Strict Simulated Takeover Evidence Boundary):
  - `STAGE_5_REAL_EXECUTION_TAKEOVER_HARD_DENY = True`: real cross-machine execution takeover
    is default-denied; raw caller booleans/strings (`PriorHolderStatusCheck`) are rejected.
  - Only `SimulatedTakeoverEvidence` (`evidence_mode="SIMULATED_ISOLATED_TEST_ONLY"`) bound to
    `(task_id, revision, prior_lease_id, prior_owner_id, prior_epoch, fixed_head_oid,
    evidence_source, issued_at, expires_at, evidence_id)` is accepted on the isolated simulated
    takeover entry (`takeover_lease_simulated`). Expired, mismatched, or replayed `evidence_id`
    (tracked durably in the journal) is strictly rejected.
- P1-03 (Authoritative Task Version, Claim Binding & Per-Task Artifact Isolation):
  - Fixed disjoint `artifact_directory` per manager; every artifact path MUST reside under
    `<artifact_directory>/<task_id>__rev<revision>/` (blocking cross-task overwrite & escape).
  - `renew_lease`, `takeover_lease_simulated`, and `fenced_isolated_write` re-verify BOTH
    authoritative task version AND immutable `.claim.json` binding at the exact CAS HEAD,
    rejecting higher published revisions, task content drift, or altered claim records.
  - `release_lease` permits controlled halt & release of obsolete revisions while recording
    the superseding revision in the append-only audit trail.
- P1-04 (Clock Rollback Fail-Closed, Deep Audit Validation & Ancestor Reconciliation):
  - Raises `ClockRollbackError` whenever local clock precedes recorded `last_heartbeat_at` or
    `issued_at` (never silently clamping a rolled-back clock).
  - Validates semantic `audit_trail` consistency (CREATE-first, unique `operation_id`s,
    monotonic timestamps, legal state transitions, epoch/owner/lease_id continuity, terminal
    RELEASE enforcement, `previous_lease_id` link, and top-level status alignment).
  - Unknown-write reconciliation checks bounded commit ancestry via `reconcile_unknown_write`
    at the exact matched commit so subsequent legitimate updates never misattribute history.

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
    DuplicateOperationIdError,
    IsolatedClaimManager,
    PendingClaimAttempt,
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
STAGE_5_REAL_EXECUTION_TAKEOVER_HARD_DENY: bool = True
SIMULATED_EVIDENCE_MODE: str = "SIMULATED_ISOLATED_TEST_ONLY"

DEFAULT_ISOLATED_ARTIFACT_DIR: str = "11_Tests/sandbox_probes/dy_dev_001_05_artifacts"

# Isolated test candidate timing parameters ONLY (NOT production commitments!)
CANDIDATE_HEARTBEAT_INTERVAL_SECONDS: int = 60
CANDIDATE_LEASE_TTL_SECONDS: int = 300
CANDIDATE_CLOCK_SKEW_MARGIN_SECONDS: int = 30

LEASE_ID_PATTERN = re.compile(r"^lease-[A-Za-z0-9][A-Za-z0-9._-]{7,63}$")
EVIDENCE_ID_PATTERN = re.compile(r"^ev-[A-Za-z0-9][A-Za-z0-9._-]{7,63}$")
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
    """Raised when a remote lease JSON fails Draft 2020-12 schema, binding, or semantic audit checks."""


class LeaseStateTransitionError(LeaseError):
    """Raised when an illegal lease state transition (e.g., duplicate release) is attempted."""


class ClockRollbackError(LeaseError):
    """Raised when local clock rolls back earlier than recorded lease timestamps."""


class LeaseOwnershipError(PermissionError):
    """Raised when a non-owner attempts to renew, release, or write under a lease."""


class StaleFencingTokenError(PermissionError):
    """Raised when an old/zombie holder presents a stale fencing token / epoch."""


class LeaseTakeoverDeniedError(PermissionError):
    """Raised when takeover pre-conditions or simulated evidence validation fail."""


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
    WRITTEN = "WRITTEN"
    ALREADY_LEASED = "ALREADY_LEASED"
    CONFLICT_CAS = "CONFLICT_CAS"
    TAKEOVER_DENIED_UNSAFE = "TAKEOVER_DENIED_UNSAFE"
    UNKNOWN_FROZEN = "UNKNOWN_FROZEN"
    VERIFIED_BY_OP_ID = "VERIFIED_BY_OP_ID"


ALLOWED_LEASE_TRANSITIONS: Mapping[LeaseStatus, frozenset[LeaseStatus]] = {
    LeaseStatus.ACTIVE: frozenset(
        {
            LeaseStatus.ACTIVE,
            LeaseStatus.RELEASED,
            LeaseStatus.SUPERSEDED,
            LeaseStatus.FROZEN_UNKNOWN,
        }
    ),
    LeaseStatus.RELEASED: frozenset(),
    LeaseStatus.SUPERSEDED: frozenset(),
    LeaseStatus.FROZEN_UNKNOWN: frozenset(),
}


def generate_lease_id() -> str:
    return f"lease-{uuid.uuid4().hex[:16]}"


def generate_evidence_id() -> str:
    return f"ev-{uuid.uuid4().hex[:16]}"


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


def _normalize_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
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
    """Immutable isolated persistent lease record validated against Draft 2020-12 schema & semantic audit rules."""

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

        issued_dt = _parse_utc(data["issued_at"])
        hb_dt = _parse_utc(data["last_heartbeat_at"])
        exp_dt = _parse_utc(data["expires_at"])
        if hb_dt < issued_dt:
            raise LeaseRecordCorruptError("last_heartbeat_at cannot precede issued_at.")
        if exp_dt <= hb_dt:
            raise LeaseRecordCorruptError("expires_at must be strictly after last_heartbeat_at.")

        # P1-04 Deep Semantic Audit Trail Verification (far beyond structural schema!)
        entries: list[LeaseAuditEntry] = []
        seen_op_ids: set[str] = set()
        epoch_to_lease_id: dict[int, str] = {}
        prev_entry: LeaseAuditEntry | None = None
        prev_ts: datetime | None = None

        for idx, raw_entry in enumerate(data["audit_trail"], start=1):
            entry = LeaseAuditEntry.from_dict(raw_entry)
            if type(entry.seq) is not int or entry.seq != idx:
                raise LeaseRecordCorruptError(
                    f"Audit trail seq must be strictly contiguous 1..N; got {entry.seq} at index {idx}."
                )
            if type(entry.epoch) is not int or type(entry.fencing_token) is not int:
                raise LeaseRecordCorruptError("Audit trail epoch/fencing_token must be strict ints.")
            if entry.fencing_token != entry.epoch:
                raise LeaseRecordCorruptError("Audit trail fencing_token must equal epoch.")
            if entry.operation_id in seen_op_ids:
                raise LeaseRecordCorruptError(
                    f"Audit trail contains duplicate operation_id '{entry.operation_id}'."
                )
            seen_op_ids.add(entry.operation_id)

            entry_ts = _parse_utc(entry.timestamp)
            if prev_ts is not None and entry_ts < prev_ts:
                raise LeaseRecordCorruptError(
                    f"Audit trail timestamp regression at seq={idx} ({entry.timestamp} < {prev_entry.timestamp if prev_entry else ''})."
                )

            if idx == 1:
                if entry.action != "CREATE" or entry.epoch != 1:
                    raise LeaseRecordCorruptError(
                        "Audit trail seq=1 MUST be action='CREATE' with epoch=1."
                    )
            else:
                assert prev_entry is not None
                if prev_entry.action in ("RELEASE", "FREEZE"):
                    raise LeaseRecordCorruptError(
                        f"Illegal audit trail transition after terminal/frozen action '{prev_entry.action}' at seq={idx}."
                    )
                if entry.action == "CREATE":
                    raise LeaseRecordCorruptError(
                        f"Duplicate CREATE action in audit trail at seq={idx}."
                    )
                elif entry.action in ("RENEW", "RELEASE", "FREEZE"):
                    if (
                        entry.epoch != prev_entry.epoch
                        or entry.lease_id != prev_entry.lease_id
                        or entry.owner_id != prev_entry.owner_id
                    ):
                        raise LeaseRecordCorruptError(
                            f"Audit trail {entry.action} at seq={idx} mutated epoch/lease_id/owner_id unexpectedly."
                        )
                elif entry.action == "TAKEOVER":
                    if entry.epoch != prev_entry.epoch + 1:
                        raise LeaseRecordCorruptError(
                            f"Audit trail TAKEOVER at seq={idx} must increment epoch by exactly +1 "
                            f"(got {prev_entry.epoch}->{entry.epoch})."
                        )
                    if entry.lease_id == prev_entry.lease_id:
                        raise LeaseRecordCorruptError(
                            f"Audit trail TAKEOVER at seq={idx} must issue a fresh lease_id."
                        )

            epoch_to_lease_id[entry.epoch] = entry.lease_id
            prev_entry = entry
            prev_ts = entry_ts
            entries.append(entry)

        last = entries[-1]
        if (
            last.epoch != data["epoch"]
            or last.fencing_token != data["fencing_token"]
            or last.lease_id != data["lease_id"]
            or last.owner_id != data["owner_id"]
            or last.operation_id != data["operation_id"]
            or last.timestamp != data["last_heartbeat_at"]
        ):
            raise LeaseRecordCorruptError(
                "Latest audit_trail entry must exactly match top-level epoch, lease_id, owner_id, operation_id, and last_heartbeat_at."
            )

        # Verify top-level status matches final audit action semantically
        status_val = data["status"]
        if status_val == LeaseStatus.RELEASED.value and last.action != "RELEASE":
            raise LeaseRecordCorruptError("status='RELEASED' requires final audit action='RELEASE'.")
        if status_val == LeaseStatus.ACTIVE.value and last.action not in (
            "CREATE",
            "RENEW",
            "TAKEOVER",
        ):
            raise LeaseRecordCorruptError(
                f"status='ACTIVE' inconsistent with final audit action='{last.action}'."
            )
        if status_val == LeaseStatus.FROZEN_UNKNOWN.value and last.action != "FREEZE":
            raise LeaseRecordCorruptError("status='FROZEN_UNKNOWN' requires final audit action='FREEZE'.")

        # Verify previous_lease_id matches the recorded lease_id of epoch - 1
        if data["epoch"] > 1:
            expected_prev_lid = epoch_to_lease_id.get(data["epoch"] - 1)
            if expected_prev_lid is None or data["previous_lease_id"] != expected_prev_lid:
                raise LeaseRecordCorruptError(
                    f"previous_lease_id '{data['previous_lease_id']}' does not match epoch {data['epoch'] - 1} "
                    f"lease_id '{expected_prev_lid}' in audit_trail."
                )

        # Verify issued_at equals the timestamp of the current epoch's CREATE/TAKEOVER entry
        epoch_start_entries = [
            e for e in entries if e.epoch == data["epoch"] and e.action in ("CREATE", "TAKEOVER")
        ]
        if len(epoch_start_entries) != 1 or epoch_start_entries[0].timestamp != data["issued_at"]:
            raise LeaseRecordCorruptError(
                "issued_at must match the CREATE/TAKEOVER audit timestamp of the current epoch."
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
            status=status_val,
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
    """DEPRECATED Stage 5 raw-boolean placeholder — REJECTED by DY-DEV-001-05-R1 P0-02!

    Retained strictly so callers/tests can verify that raw booleans & non-empty strings
    are NEVER accepted as trusted takeover evidence.
    """

    prior_owner_id: str
    prior_epoch: int
    execution_halted_confirmed: bool
    no_unresolved_operations_confirmed: bool
    evidence_source: str


@dataclass(frozen=True)
class SimulatedTakeoverEvidence:
    """P0-02 Strict simulated-only takeover evidence for isolated Stage 5 testing.

    Explicit boundary:
    - Valid ONLY for isolated simulated prototype testing (`evidence_mode == SIMULATED_EVIDENCE_MODE`).
    - NEVER proves real cross-machine execution halt or global zero-unresolved-ops!
    - Binds task_id, revision, prior_lease_id, prior_owner_id, prior_epoch, fixed_head_oid,
      evidence_source, issued_at, expires_at, and one-time `evidence_id` (replay-protected).
    """

    evidence_id: str
    task_id: str
    revision: int
    prior_lease_id: str
    prior_owner_id: str
    prior_epoch: int
    fixed_head_oid: str
    evidence_source: str
    issued_at: str
    expires_at: str
    simulated_prior_halt_confirmed: bool = True
    simulated_no_unresolved_ops_confirmed: bool = True
    evidence_mode: str = SIMULATED_EVIDENCE_MODE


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
    """Result of a fencing-token-protected isolated artifact write or reconciliation."""

    outcome: LeaseOutcome
    claim_key: str
    owner_id: str
    fencing_token: int
    artifact_path: str
    operation_id: str
    commit_sha: str | None = None
    blob_sha: str | None = None
    content_sha256: str | None = None
    reconciliation: UnknownWriteReconciliation | None = None
    detail: str = ""
    frozen: bool = False
    auto_retry_allowed: bool = False
    execution_triggered: bool = False
    formal_execution_authorized: bool = False


class IsolatedLeaseManager:
    """Isolated GitHub-CAS persistent lease manager with monotonic fencing tokens & R1 safeguards."""

    def __init__(
        self,
        adapter: GitHubAdapter,
        *,
        coordination_branch: str,
        task_directory: str = DEFAULT_AUTHORITATIVE_SIMULATED_TASK_DIR,
        claim_directory: str,
        lease_directory: str,
        artifact_directory: str = DEFAULT_ISOLATED_ARTIFACT_DIR,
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
        norm_artifact_dir = normalize_repo_path(artifact_directory.rstrip("/"))

        for d in (norm_claim_dir, norm_lease_dir, norm_artifact_dir):
            adapter.policy.assert_write_target(
                coordination_branch, f"{d}/__scope_probe__.json"
            )
        dirs = [norm_task_dir, norm_claim_dir, norm_lease_dir, norm_artifact_dir]
        for i in range(len(dirs)):
            for j in range(i + 1, len(dirs)):
                a, b = dirs[i], dirs[j]
                if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                    raise TaskNamespaceViolationError(
                        f"Coordination & artifact directories must be strictly disjoint: '{a}' overlaps '{b}'."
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
        self._artifact_directory = norm_artifact_dir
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
    def artifact_directory(self) -> str:
        return self._artifact_directory

    @property
    def journal(self) -> ClaimAttemptJournal:
        return self._journal

    @property
    def executor_id(self) -> str:
        return self._executor_id

    def lease_path_for(self, key: ClaimKey) -> str:
        return f"{self._lease_directory}/{key.task_id}__rev{key.revision}{LEASE_FILENAME_SUFFIX}"

    def artifact_prefix_for(self, key: ClaimKey) -> str:
        return f"{self._artifact_directory}/{key.task_id}__rev{key.revision}/"

    def _lease_journal_key(self, key: ClaimKey) -> str:
        return f"lease::{key.canonical}"

    def _artifact_journal_key(self, key: ClaimKey) -> str:
        return f"artifact::{key.canonical}"

    def _assert_no_clock_rollback(self, rec: LeaseRecord, now_dt: datetime) -> datetime:
        """P1-04: Strictly reject backward clock rollback relative to recorded lease timestamps."""
        cur = _normalize_dt(now_dt)
        issued_dt = _parse_utc(rec.issued_at)
        prev_hb_dt = _parse_utc(rec.last_heartbeat_at)
        if cur < issued_dt or cur < prev_hb_dt:
            raise ClockRollbackError(
                f"Local clock rollback detected for '{rec.claim_key}': "
                f"now={_format_utc(cur)} precedes last_heartbeat_at={rec.last_heartbeat_at} "
                f"or issued_at={rec.issued_at}; failing closed."
            )
        return cur

    def evaluate_expiry(
        self, lease: LeaseRecord, *, now: datetime | None = None
    ) -> LeaseExpiryState:
        """Conservatively evaluate lease expiration with clock-skew safety margin."""
        cur = _normalize_dt(now if now is not None else self._clock())
        exp_dt = _parse_utc(lease.expires_at)
        skew_deadline = exp_dt + timedelta(seconds=self._clock_skew_margin)
        if cur < exp_dt:
            return LeaseExpiryState.VALID
        if cur < skew_deadline:
            return LeaseExpiryState.EXPIRED_WITHIN_SKEW_MARGIN
        return LeaseExpiryState.EXPIRED_PAST_SKEW_MARGIN

    def _verify_task_and_claim_binding_at_head(
        self,
        rec: LeaseRecord,
        head_sha: str,
        *,
        allow_obsolete_revision: bool = False,
    ) -> tuple[bool, int]:
        """P1-03: Re-verify immutable claim record AND authoritative task version at exact CAS HEAD.

        Returns `(is_latest_revision, latest_published_revision)`.
        Raises `TaskVersionConflictError` on claim mutation, task content drift, missing task,
        or (when `allow_obsolete_revision=False`) higher published revision.
        """
        claim_now = self._claim_manager.get_existing_claim(
            rec.task_id, rec.revision, ref=head_sha
        )
        if claim_now is None:
            raise TaskVersionConflictError(
                f"Original claim record for '{rec.claim_key}' is missing at commit {head_sha[:8]}."
            )
        if (
            claim_now.blob_sha != rec.claim_blob_sha
            or claim_now.record.task_commit_sha != rec.task_commit_sha
            or claim_now.record.task_blob_sha != rec.task_blob_sha
            or claim_now.record.task_content_sha256 != rec.task_content_sha256
            or claim_now.record.task_path != rec.task_path
        ):
            raise TaskVersionConflictError(
                f"Original claim record binding changed for '{rec.claim_key}' at {head_sha[:8]}."
            )

        reverified_task = self._task_manager.load_and_bind_task(
            rec.task_path,
            commit_sha=rec.task_commit_sha,
            namespace=TaskNamespace.SIMULATED,
            expected_repo=self.repo_full_name,
            expected_blob_sha=rec.task_blob_sha,
            expected_content_sha256=rec.task_content_sha256,
            expected_task_id=rec.task_id,
            expected_revision=rec.revision,
            strict_schema=True,
        )
        auth_ver = self._task_manager.verify_authoritative_task_version(
            task_directory=self._task_directory,
            authority_commit_sha=head_sha,
            candidate=reverified_task,
        )
        if not auth_ver.is_latest and not allow_obsolete_revision:
            raise TaskVersionConflictError(
                f"Task '{rec.claim_key}' is superseded by newer published revision "
                f"{auth_ver.latest_published_revision} at {head_sha[:8]}; rejecting renew/takeover/write."
            )
        return auth_ver.is_latest, auth_ver.latest_published_revision

    def get_lease(
        self, task_id: str, revision: int, *, ref: str | None = None
    ) -> RecoveredLease | None:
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
        # Unified per-task check across claim, lease, AND artifact scopes!
        frozen = self._journal.has_frozen_attempt(key.canonical)
        if frozen is not None:
            raise ClaimFrozenError(
                f"Task '{key.canonical}' is frozen by unresolved {frozen.op_scope} intent "
                f"(operation_id='{frozen.operation_id}', state='{frozen.state}'); "
                "reconcile before any claim/lease/artifact mutation."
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
        consume_evidence_id: str | None = None,
    ) -> LeaseOperationResult:
        lease_path = self.lease_path_for(key)
        payload_bytes = new_record.to_json_bytes()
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
            op_scope="lease",
            epoch=new_record.epoch,
            fencing_token=new_record.fencing_token,
            task_commit_sha=new_record.task_commit_sha,
            evidence_id=consume_evidence_id,
        )
        # Single-lock atomic check across ALL task scopes + one-time evidence consumption!
        self._journal.check_and_record_pending(
            pending,
            enforce_unfrozen_key=True,
            consume_evidence_id=consume_evidence_id,
        )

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
        """Create initial Epoch-1 persistent lease strictly bound to an existing verified claim."""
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

        claim_at_head = self._claim_manager.get_existing_claim(
            task_id, revision, ref=expected_branch_sha
        )
        if claim_at_head is None or claim_at_head.blob_sha != claim.blob_sha:
            raise TaskVersionConflictError(
                f"Claim history integrity mismatch for '{key.canonical}' between {claim_commit_sha[:8]} and {expected_branch_sha[:8]}."
            )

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

        now_dt = _normalize_dt(self._clock())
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
        """Renew heartbeat verifying unified unresolved scope, task/claim binding, clock, owner, epoch, HEAD."""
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

        # P1-03: Re-verify authoritative task version & claim record binding at exact CAS HEAD!
        self._verify_task_and_claim_binding_at_head(
            rec, expected_branch_sha, allow_obsolete_revision=False
        )

        # P1-04: Reject backward clock rollback fail-closed!
        now_dt = self._assert_no_clock_rollback(rec, self._clock())
        expiry_state = self.evaluate_expiry(rec, now=now_dt)
        if expiry_state is not LeaseExpiryState.VALID:
            raise LeaseStateTransitionError(
                f"Cannot renew expired lease (state={expiry_state.value}, expires_at={rec.expires_at})."
            )

        hb_iso = _format_utc(now_dt)
        new_exp_dt = now_dt + timedelta(seconds=self._lease_ttl)
        prev_exp_dt = _parse_utc(rec.expires_at)
        if new_exp_dt <= prev_exp_dt:
            new_exp_dt = prev_exp_dt + timedelta(seconds=1)
        exp_iso = _format_utc(new_exp_dt)

        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise LeaseError(f"Invalid operation_id '{op_id}'.")

        audit_entry = LeaseAuditEntry(
            seq=len(rec.audit_trail) + 1,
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
        """Safely release an ACTIVE lease (permits controlled halt/release of obsolete revisions)."""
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

        # P1-03: Verify claim integrity, while ALLOWING controlled release of superseded revisions!
        is_latest, latest_rev = self._verify_task_and_claim_binding_at_head(
            rec, expected_branch_sha, allow_obsolete_revision=True
        )

        # P1-04: Reject backward clock rollback fail-closed!
        now_dt = self._assert_no_clock_rollback(rec, self._clock())
        rel_iso = _format_utc(now_dt)
        exp_dt = _parse_utc(rec.expires_at)
        if exp_dt <= now_dt:
            exp_dt = now_dt + timedelta(seconds=1)
        exp_iso = _format_utc(exp_dt)

        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise LeaseError(f"Invalid operation_id '{op_id}'.")

        base_reason = reason.strip() or "released"
        if not is_latest:
            audit_detail = (
                f"Controlled halt & release [obsolete_revision_superseded_by_r{latest_rev}]: {base_reason}"
            )
        else:
            audit_detail = f"Safe release: {base_reason}"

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
            detail=audit_detail,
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
            detail=audit_detail,
        )

    def _validate_simulated_takeover_evidence(
        self,
        evidence: Any,
        *,
        rec: LeaseRecord,
        expected_branch_sha: str,
        now_dt: datetime,
    ) -> tuple[bool, str]:
        """P0-02: Strictly validate simulated takeover evidence binding, expiry, and replay status."""
        if evidence is None:
            return (
                False,
                "Takeover denied: missing simulated takeover evidence; real cross-machine execution "
                "halt & zero-unresolved-ops are unproven (default-denied).",
            )
        if isinstance(evidence, PriorHolderStatusCheck) or not isinstance(
            evidence, SimulatedTakeoverEvidence
        ):
            return (
                False,
                "Takeover denied: raw caller booleans/strings (PriorHolderStatusCheck) are rejected; "
                "real execution takeover is hard-denied in Stage 5 and isolated simulated takeover "
                "requires bound one-time SimulatedTakeoverEvidence.",
            )
        if evidence.evidence_mode != SIMULATED_EVIDENCE_MODE:
            return (
                False,
                f"Takeover denied: invalid evidence_mode '{evidence.evidence_mode}'; "
                f"only '{SIMULATED_EVIDENCE_MODE}' is permitted in Stage 5.",
            )
        if not isinstance(evidence.evidence_id, str) or not EVIDENCE_ID_PATTERN.fullmatch(
            evidence.evidence_id
        ):
            return (
                False,
                f"Takeover denied: invalid one-time evidence_id '{evidence.evidence_id}'.",
            )
        if (
            evidence.task_id != rec.task_id
            or evidence.revision != rec.revision
            or evidence.prior_lease_id != rec.lease_id
            or evidence.prior_owner_id != rec.owner_id
            or evidence.prior_epoch != rec.epoch
            or evidence.fixed_head_oid != expected_branch_sha
        ):
            return (
                False,
                "Takeover denied: simulated evidence binding mismatch "
                "(task_id/revision/prior_lease_id/prior_owner_id/prior_epoch/fixed_head_oid).",
            )
        if (
            evidence.simulated_prior_halt_confirmed is not True
            or evidence.simulated_no_unresolved_ops_confirmed is not True
            or not isinstance(evidence.evidence_source, str)
            or not evidence.evidence_source.strip()
        ):
            return (
                False,
                "Takeover denied: simulated evidence did not confirm halt, zero unresolved ops, and source.",
            )
        try:
            ev_issued = _parse_utc(evidence.issued_at)
            ev_expires = _parse_utc(evidence.expires_at)
        except Exception as err:
            return False, f"Takeover denied: malformed evidence timestamp ({err})."
        if ev_expires <= ev_issued:
            return False, "Takeover denied: evidence expires_at must be strictly after issued_at."
        if now_dt >= ev_expires:
            return (
                False,
                f"Takeover denied: simulated evidence '{evidence.evidence_id}' expired at {evidence.expires_at}.",
            )
        if now_dt < ev_issued:
            return (
                False,
                f"Takeover denied: simulated evidence '{evidence.evidence_id}' issued_at {evidence.issued_at} is in the future.",
            )
        if self._journal.is_evidence_consumed(evidence.evidence_id):
            return (
                False,
                f"Takeover denied: simulated evidence '{evidence.evidence_id}' was already consumed (replay rejected).",
            )
        return True, "OK"

    def takeover_lease_simulated(
        self,
        task_id: str,
        revision: int,
        *,
        expected_prior_owner: str,
        expected_prior_epoch: int,
        simulated_evidence: SimulatedTakeoverEvidence | Any,
        operation_id: str | None = None,
        observed_branch_sha: str | None = None,
    ) -> LeaseOperationResult:
        """Isolated simulated takeover entry (P0-02): strictly requires bound one-time SimulatedTakeoverEvidence.

        Real cross-machine execution takeover remains hard-denied in Stage 5.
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

        # P1-03: Re-verify authoritative task version & claim record binding at exact CAS HEAD!
        self._verify_task_and_claim_binding_at_head(
            rec, expected_branch_sha, allow_obsolete_revision=False
        )

        # P1-04: Reject backward clock rollback fail-closed!
        now_dt = self._assert_no_clock_rollback(rec, self._clock())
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
                    f"(expires_at={rec.expires_at}, skew_margin={self._clock_skew_margin}s)."
                ),
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        # P0-02: Strict simulated evidence binding, expiry, and one-time replay check
        ev_ok, ev_msg = self._validate_simulated_takeover_evidence(
            simulated_evidence,
            rec=rec,
            expected_branch_sha=expected_branch_sha,
            now_dt=now_dt,
        )
        if not ev_ok:
            return LeaseOperationResult(
                outcome=LeaseOutcome.TAKEOVER_DENIED_UNSAFE,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                operation_id=None,
                lease_branch=self._coordination_branch,
                lease_path=lease_path,
                existing_lease=rec,
                detail=ev_msg,
                frozen=True,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )
        assert isinstance(simulated_evidence, SimulatedTakeoverEvidence)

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
                f"Isolated simulated takeover from {rec.owner_id} (epoch={rec.epoch}) -> "
                f"{self._executor_id} (epoch={new_epoch}); evidence_id={simulated_evidence.evidence_id}; "
                f"source={simulated_evidence.evidence_source}"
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

        try:
            return self._execute_cas_lease_write(
                key=key,
                new_record=taken_over,
                expected_branch_sha=expected_branch_sha,
                expected_file_sha=current.blob_sha,
                commit_headline=(
                    f"lease(takeover): {key.canonical} epoch={rec.epoch}->{new_epoch} by {self._executor_id}"
                ),
                success_outcome=LeaseOutcome.TAKEN_OVER,
                detail=(
                    f"Isolated simulated takeover succeeded: monotonic fencing_token={new_epoch} "
                    f"issued to {self._executor_id} (evidence_id={simulated_evidence.evidence_id})."
                ),
                consume_evidence_id=simulated_evidence.evidence_id,
            )
        except DuplicateOperationIdError as dup_err:
            if simulated_evidence.evidence_id in str(dup_err):
                return LeaseOperationResult(
                    outcome=LeaseOutcome.TAKEOVER_DENIED_UNSAFE,
                    claim_key=key.canonical,
                    owner_id=self._executor_id,
                    operation_id=None,
                    lease_branch=self._coordination_branch,
                    lease_path=lease_path,
                    existing_lease=rec,
                    detail=str(dup_err),
                    frozen=True,
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )
            raise

    def takeover_lease(
        self,
        task_id: str,
        revision: int,
        *,
        expected_prior_owner: str,
        expected_prior_epoch: int,
        prior_status_evidence: SimulatedTakeoverEvidence | PriorHolderStatusCheck | None,
        operation_id: str | None = None,
        observed_branch_sha: str | None = None,
    ) -> LeaseOperationResult:
        """Wrapper delegating strictly to `takeover_lease_simulated` (raw booleans always rejected)."""
        return self.takeover_lease_simulated(
            task_id,
            revision,
            expected_prior_owner=expected_prior_owner,
            expected_prior_epoch=expected_prior_epoch,
            simulated_evidence=prior_status_evidence,
            operation_id=operation_id,
            observed_branch_sha=observed_branch_sha,
        )

    def verify_fenced_write_authority(
        self,
        task_id: str,
        revision: int,
        *,
        fencing_token: int,
        ref: str | None = None,
    ) -> RecoveredLease:
        """Verify holder owns unexpired ACTIVE lease matching highest fencing_token & valid clock."""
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
        now_dt = self._assert_no_clock_rollback(rec, self._clock())
        if self.evaluate_expiry(rec, now=now_dt) is not LeaseExpiryState.VALID:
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
        observed_branch_sha: str | None = None,
    ) -> FencedWriteResult:
        """P0-01 & P1-03 Protected isolated artifact write with durable pre-send journal & freeze.

        Guarantees:
        - Enforces artifact path strictly inside `<artifact_directory>/<task_id>__rev<revision>/`
          (blocking cross-task overwrite and out-of-bounds directory writes).
        - Atomically checks unified per-task unresolved intents (claim/lease/artifact) AND
          persists `PENDING_BEFORE_SEND` in durable journal BEFORE remote send.
        - Re-verifies authoritative task version & claim record binding at exact CAS HEAD.
        - Enforces fencing token, owner, ACTIVE status, clock monotonicity, and GraphQL CAS.
        - Freezes ALL uncertain outcomes (timeout, network, 5xx, readback mismatch, post-conflict
          query failure, unproven same-op-id) as `UNKNOWN_FROZEN` with `auto_retry_allowed=False`.
        """
        key = ClaimKey(task_id, revision)
        norm_artifact = normalize_repo_path(artifact_path)
        expected_prefix = self.artifact_prefix_for(key)
        if not norm_artifact.startswith(expected_prefix):
            raise TaskNamespaceViolationError(
                f"Cross-task or out-of-bounds artifact write rejected: '{norm_artifact}' "
                f"must reside strictly under task-bound directory '{expected_prefix}'."
            )
        for protected_dir in (self._task_directory, self._claim_directory, self._lease_directory):
            if norm_artifact.startswith(protected_dir + "/"):
                raise TaskNamespaceViolationError(
                    f"Fenced artifact write cannot target coordination directory '{protected_dir}/'."
                )
        self._adapter.policy.assert_write_target(self._coordination_branch, norm_artifact)

        # Unified pre-flight unresolved freeze check across claim/lease/artifact
        self._assert_no_unresolved_journal_intents(key)

        head_sha = (
            observed_branch_sha
            if observed_branch_sha is not None
            else self._adapter.get_ref(self._coordination_branch).commit_sha
        )
        if not SHA40_PATTERN.fullmatch(head_sha):
            raise TaskVersionConflictError("observed_branch_sha must be a 40-hex commit SHA.")

        # Verify fencing token, owner, ACTIVE status, clock, and unexpired lease at head_sha
        current_lease = self.verify_fenced_write_authority(
            task_id, revision, fencing_token=fencing_token, ref=head_sha
        )
        rec = current_lease.record

        # P1-03: Re-verify authoritative task version & original claim record at exact CAS HEAD
        self._verify_task_and_claim_binding_at_head(
            rec, head_sha, allow_obsolete_revision=False
        )

        existing_sha: str | None = None
        try:
            existing_sha = self._adapter.get_file(norm_artifact, ref=head_sha).blob_sha
        except GitHubNotFoundError:
            existing_sha = None

        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise LeaseError(f"Invalid operation_id '{op_id}'.")

        content_sha256 = compute_sha256(content_bytes)
        now_iso = _format_utc(self._clock())
        pending = PendingClaimAttempt(
            operation_id=op_id,
            claim_key=self._artifact_journal_key(key),
            task_id=key.task_id,
            revision=key.revision,
            executor_id=self._executor_id,
            claim_branch=self._coordination_branch,
            claim_path=norm_artifact,
            expected_branch_sha=head_sha,
            payload_sha256=content_sha256,
            created_at=now_iso,
            state="PENDING_BEFORE_SEND",
            op_scope="artifact",
            epoch=rec.epoch,
            fencing_token=fencing_token,
            task_commit_sha=rec.task_commit_sha,
        )
        # P0-01: Atomic single-lock check across claim/lease/artifact + durable pre-send record!
        self._journal.check_and_record_pending(pending, enforce_unfrozen_key=True)

        def _verify_saved(_intent: PendingWriteIntent) -> None:
            if self._journal.get(op_id) is None:
                raise ClaimJournalError(
                    f"Pre-send invariant violated: artifact op '{op_id}' missing from journal."
                )

        try:
            res = self._adapter.controlled_write_file(
                branch=self._coordination_branch,
                path=norm_artifact,
                content_bytes=content_bytes,
                commit_message=f"fenced(isolated): {key.canonical} token={fencing_token} by {self._executor_id}",
                expected_branch_sha=head_sha,
                expected_file_sha=existing_sha,
                operation_id=op_id,
                on_before_send=_verify_saved,
            )
            self._journal.update_state(op_id, "CLAIMED")
            return FencedWriteResult(
                outcome=LeaseOutcome.WRITTEN,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                fencing_token=fencing_token,
                artifact_path=norm_artifact,
                operation_id=op_id,
                commit_sha=res.commit_sha,
                blob_sha=res.blob_sha,
                content_sha256=content_sha256,
                detail="Protected isolated artifact write succeeded and read-back verified.",
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )
        except GitHubConflictError as err:
            try:
                recon = self._adapter.reconcile_unknown_write(
                    branch=self._coordination_branch,
                    path=norm_artifact,
                    expected_branch_sha=head_sha,
                    expected_content_sha256=content_sha256,
                    operation_id=op_id,
                )
            except Exception as q_err:
                self._journal.update_state(op_id, "UNKNOWN_FROZEN", last_error=str(q_err))
                return FencedWriteResult(
                    outcome=LeaseOutcome.UNKNOWN_FROZEN,
                    claim_key=key.canonical,
                    owner_id=self._executor_id,
                    fencing_token=fencing_token,
                    artifact_path=norm_artifact,
                    operation_id=op_id,
                    detail=f"Post-conflict artifact query failed ({q_err}); frozen.",
                    frozen=True,
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )

            if recon.outcome == "APPLIED_VERIFIED_BY_OP_ID":
                self._journal.update_state(op_id, "CLAIMED")
                return FencedWriteResult(
                    outcome=LeaseOutcome.VERIFIED_BY_OP_ID,
                    claim_key=key.canonical,
                    owner_id=self._executor_id,
                    fencing_token=fencing_token,
                    artifact_path=norm_artifact,
                    operation_id=op_id,
                    commit_sha=recon.matched_commit_sha,
                    blob_sha=recon.remote_blob_sha,
                    content_sha256=recon.remote_content_sha256,
                    reconciliation=recon,
                    detail="Verified artifact write via ancestor Operation-Id on conflict reread.",
                    frozen=False,
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )
            if recon.outcome in ("UNKNOWN_AMBIGUOUS_OP_ID", "UNKNOWN_IN_FLIGHT_OR_UNAPPLIED"):
                self._journal.update_state(op_id, "UNKNOWN_FROZEN", last_error=recon.outcome)
                return FencedWriteResult(
                    outcome=LeaseOutcome.UNKNOWN_FROZEN,
                    claim_key=key.canonical,
                    owner_id=self._executor_id,
                    fencing_token=fencing_token,
                    artifact_path=norm_artifact,
                    operation_id=op_id,
                    reconciliation=recon,
                    detail=f"Artifact conflict attribution unproven ({recon.outcome}); frozen.",
                    frozen=True,
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )

            self._journal.update_state(op_id, "CONFLICT", last_error=str(err))
            return FencedWriteResult(
                outcome=LeaseOutcome.CONFLICT_CAS,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                fencing_token=fencing_token,
                artifact_path=norm_artifact,
                operation_id=op_id,
                commit_sha=recon.remote_branch_sha,
                reconciliation=recon,
                detail=f"Atomic CAS conflict on artifact write ({err}); no blind retry.",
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
            return FencedWriteResult(
                outcome=LeaseOutcome.UNKNOWN_FROZEN,
                claim_key=key.canonical,
                owner_id=self._executor_id,
                fencing_token=fencing_token,
                artifact_path=norm_artifact,
                operation_id=op_id,
                detail=(
                    f"Uncertain artifact write outcome ({type(err).__name__}: {err}); "
                    f"frozen with operation_id='{op_id}'."
                ),
                frozen=True,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

    def reconcile_frozen_artifact_write(self, operation_id: str) -> FencedWriteResult:
        """P0-01 & P1-04: Reconcile a frozen artifact write across bounded commit ancestry."""
        attempt = self._journal.get(operation_id)
        if attempt is None:
            raise LeaseError(
                f"No artifact write attempt found in journal for operation_id '{operation_id}'."
            )
        if attempt.op_scope != "artifact":
            raise LeaseError(
                f"Journal operation '{operation_id}' has scope '{attempt.op_scope}', not 'artifact'."
            )
        key = ClaimKey(attempt.task_id, attempt.revision)
        rec = self._adapter.reconcile_unknown_write(
            branch=attempt.claim_branch,
            path=attempt.claim_path,
            expected_branch_sha=attempt.expected_branch_sha,
            expected_content_sha256=attempt.payload_sha256,
            operation_id=attempt.operation_id,
        )
        token = attempt.fencing_token or attempt.epoch or 1

        if rec.outcome == "APPLIED_VERIFIED_BY_OP_ID":
            self._journal.update_state(operation_id, "CLAIMED")
            return FencedWriteResult(
                outcome=LeaseOutcome.VERIFIED_BY_OP_ID,
                claim_key=key.canonical,
                owner_id=attempt.executor_id,
                fencing_token=token,
                artifact_path=attempt.claim_path,
                operation_id=attempt.operation_id,
                commit_sha=rec.matched_commit_sha,
                blob_sha=rec.remote_blob_sha,
                content_sha256=rec.remote_content_sha256,
                reconciliation=rec,
                detail="Verified artifact write at matched commit via Operation-Id + parent + SHA-256.",
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        if attempt.state == "PENDING_BEFORE_SEND":
            self._journal.update_state(
                operation_id,
                "UNKNOWN_FROZEN",
                last_error=f"Artifact reconciliation inconclusive ({rec.outcome})",
            )
        return FencedWriteResult(
            outcome=LeaseOutcome.UNKNOWN_FROZEN,
            claim_key=key.canonical,
            owner_id=attempt.executor_id,
            fencing_token=token,
            artifact_path=attempt.claim_path,
            operation_id=attempt.operation_id,
            reconciliation=rec,
            detail=f"Artifact write attribution unproven ({rec.outcome}); remains UNKNOWN_FROZEN.",
            frozen=True,
            auto_retry_allowed=False,
            execution_triggered=False,
            formal_execution_authorized=False,
        )

    def reconcile_frozen_lease(self, operation_id: str) -> LeaseOperationResult:
        """P1-04: Reconcile any unresolved lease intent across bounded commit ancestry."""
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

        if rec.outcome == "APPLIED_VERIFIED_BY_OP_ID" and rec.matched_commit_sha is not None:
            # Verify lease record at the EXACT matched commit (works even if a newer legitimate commit followed!)
            loaded_at_matched = self.get_lease(
                attempt.task_id, attempt.revision, ref=rec.matched_commit_sha
            )
            if (
                loaded_at_matched is None
                or loaded_at_matched.record.operation_id != attempt.operation_id
            ):
                raise LeaseRecordCorruptError(
                    f"Reconciled commit {rec.matched_commit_sha[:8]} matched op_id '{attempt.operation_id}' "
                    "but lease record at that commit is missing or mismatched."
                )
            self._journal.update_state(operation_id, "CLAIMED")
            latest_loaded = self.get_lease(
                attempt.task_id, attempt.revision, ref=rec.remote_branch_sha
            )
            return LeaseOperationResult(
                outcome=LeaseOutcome.VERIFIED_BY_OP_ID,
                claim_key=key.canonical,
                owner_id=attempt.executor_id,
                operation_id=attempt.operation_id,
                lease_branch=attempt.claim_branch,
                lease_path=attempt.claim_path,
                lease_record=loaded_at_matched.record,
                existing_lease=latest_loaded.record if latest_loaded else loaded_at_matched.record,
                lease_commit_sha=rec.matched_commit_sha,
                lease_blob_sha=loaded_at_matched.blob_sha,
                reconciliation=rec,
                detail="Verified lease write at exact matched commit via Operation-Id + parent + SHA-256.",
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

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
