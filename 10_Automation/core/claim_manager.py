"""Isolated Unique Task Claim Manager using GraphQL atomic expectedHeadOid CAS (DY-DEV-001-04-R1 V1.0).

R1 Security & Durability Guarantees:
- P0-01 (Mandatory Entry Re-Verification): Removes all optional snapshot bypasses
  (no `verify_task_snapshot=False`). Every `claim_task()` call unconditionally re-loads
  the fixed-commit task via `TaskManager.load_and_bind_task(..., namespace=SIMULATED,
  strict_schema=True)` and bases every eligibility & claim decision solely on the
  re-verified candidate (never trusting caller-constructed `BoundTaskCandidate` fields).
- P0-02 (Durable Atomic Operation Journal & Default Freeze on Unresolved Intents):
  - Real GitHub transports (`GhCliApiTransport`, `UrllibHttpTransport`) MUST supply a
    durable file-backed `ClaimAttemptJournal(journal_path=...)`; in-memory journals are
    rejected for real remote writes.
  - Journal persists atomically (`temp file -> flush -> fsync -> os.replace`) under a
    cross-process advisory lockfile + in-process RLock, protected by a SHA-256 checksum
    envelope; corrupt/truncated journals fail closed with `ClaimJournalCorruptError`.
  - `record_new()` forbids duplicate `operation_id` overwrite (`DuplicateOperationIdError`).
  - ALL unresolved states (`PENDING_BEFORE_SEND` after crash/power-loss AND
    `UNKNOWN_FROZEN` after timeout/network/5xx/readback/post-conflict-query failures)
    default-freeze the claim key across restarts until explicitly reconciled.
  - Scope limitation explicitly bounded: local journal freezing protects single-process
    and same-host processes sharing `journal_path`, NOT cross-machine global freezing.
- P1-03 (Authoritative Task Version Identification):
  - Scans the isolated task directory at the EXACT `expected_branch_sha` CAS precondition
    via `TaskManager.verify_authoritative_task_version(...)`.
  - Rejects obsolete revisions whenever a higher revision is published (even if unclaimed!),
    rejects conflicting content for the same `(task_id, revision)`, and fails closed if
    the authoritative latest revision cannot be verified.
- P1-04 (Strict Claim Record Schema & Binding Verification):
  - Validates every remote claim JSON against Draft 2020-12 `claim_record_schema.json`
    with `FormatChecker` (`additionalProperties: false`, strict types, RFC 3339 timestamps,
    exact SHA formats, `formal_execution_authorized: false`).
  - Verifies repo ownership, isolated simulated `task_path`, `task_kind` <-> `task_id`
    namespace match, and exact filename consistency (`<task_id>__rev<revision>.claim.json`).
  - Batch recovery (`recover_all_claims`) fails closed on ANY corrupt/forged record.

Stage 4 Hard Stop-Gate:
- NO lease renewal, NO lease expiry takeover, NO Python Worker, NO scheduler,
  NO GPT/Antigravity auto-wakeup, NO formal auto-claim/execution, NO Douyin publishing.
- `execution_triggered` is ALWAYS `False` and `formal_execution_authorized` is ALWAYS `False`.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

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

from .safety import RuntimeSafetyConfig
from .schema_validator import (
    ENGINEERING_TASK_ID_PATTERN,
    WORK_ID_PATTERN,
)
from .task_manager import (
    BoundTaskCandidate,
    CandidateTaskType,
    TaskManager,
    TaskNamespace,
    TaskNamespaceViolationError,
    TaskVersionConflictError,
)

STAGE_4_ISOLATED_CLAIM_ONLY: bool = True
DEFAULT_AUTHORITATIVE_SIMULATED_TASK_DIR: str = "11_Tests/sandbox_tasks"
EXECUTOR_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
CLAIM_FILENAME_SUFFIX = ".claim.json"

# Any intent still in either state after crash or uncertain error freezes the key by default
UNRESOLVED_FREEZING_STATES: frozenset[str] = frozenset(
    {"PENDING_BEFORE_SEND", "UNKNOWN_FROZEN"}
)
VALID_JOURNAL_STATES: frozenset[str] = frozenset(
    {"PENDING_BEFORE_SEND", "CLAIMED", "LOST_RACE", "CONFLICT", "UNKNOWN_FROZEN"}
)
TERMINAL_JOURNAL_STATES: frozenset[str] = frozenset({"CLAIMED", "LOST_RACE"})

_CLAIM_SCHEMA_PATH = Path(__file__).resolve().with_name("claim_record_schema.json")
_CLAIM_SCHEMA_RAW: dict[str, Any] = json.loads(
    _CLAIM_SCHEMA_PATH.read_text(encoding="utf-8")
)
Draft202012Validator.check_schema(_CLAIM_SCHEMA_RAW)
_CLAIM_SCHEMA_VALIDATOR = Draft202012Validator(
    _CLAIM_SCHEMA_RAW, format_checker=Draft202012Validator.FORMAT_CHECKER
)


class ClaimError(ValueError):
    """Base error for Stage 4 unique claiming errors."""


class ClaimAuthorizationError(PermissionError):
    """Raised when attempting to claim a formal, invalid, or unauthorized task."""


class ClaimFrozenError(RuntimeError):
    """Raised when attempting to claim a key with an unresolved/frozen operation intent."""


class ClaimRecordCorruptError(ClaimError):
    """Raised when a remote claim JSON fails strict Draft 2020-12 schema or binding checks."""


class ClaimJournalError(RuntimeError):
    """Base error for durable claim attempt journal failures."""


class ClaimJournalLockError(ClaimJournalError):
    """Raised when a journal lockfile is held or abandoned and cannot be safely acquired."""


class ClaimJournalCorruptError(ClaimJournalError):
    """Raised when a persisted journal file is truncated, corrupt, or fails checksum verification."""


class DuplicateOperationIdError(ClaimJournalError):
    """Raised when attempting to reuse or overwrite an existing operation_id in the journal."""


@dataclass(frozen=True)
class StaleLockRecoveryRecord:
    """Auditable record created whenever a confirmed-dead process lockfile is recovered."""

    lock_path: str
    recovered: bool
    dead_pid: int | None
    lock_hostname: str | None
    lock_token: str | None
    force_reason: str
    recovered_at: str
    audit_log_path: str


def _is_local_pid_alive(pid: int) -> bool:
    """Safely check whether a local OS process ID is still alive (Windows & POSIX)."""
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5) means process exists under another privilege
            return err == 5
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class ClaimOutcome(str, Enum):
    CLAIMED = "CLAIMED"
    CLAIMED_VERIFIED_ON_REREAD = "CLAIMED_VERIFIED_ON_REREAD"
    CLAIMED_VERIFIED_BY_OP_ID = "CLAIMED_VERIFIED_BY_OP_ID"
    ALREADY_CLAIMED = "ALREADY_CLAIMED"
    LOST_RACE_ALREADY_CLAIMED = "LOST_RACE_ALREADY_CLAIMED"
    CONFLICT_BRANCH_MOVED = "CONFLICT_BRANCH_MOVED"
    STALE_REVISION_REJECTED = "STALE_REVISION_REJECTED"
    UNKNOWN_FROZEN = "UNKNOWN_FROZEN"


@dataclass(frozen=True)
class ClaimKey:
    """Unique claim identity composed strictly of `(task_id, revision)`."""

    task_id: str
    revision: int

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise ClaimError("ClaimKey.task_id must be a non-empty string.")
        if type(self.revision) is not int or self.revision < 1:
            raise ClaimError("ClaimKey.revision must be a positive integer.")

    @property
    def canonical(self) -> str:
        return f"{self.task_id}@r{self.revision}"

    def filename(self) -> str:
        return f"{self.task_id}__rev{self.revision}{CLAIM_FILENAME_SUFFIX}"


@dataclass(frozen=True)
class ClaimRecord:
    """Immutable isolated claim record strictly validated against Draft 2020-12 schema."""

    schema_version: str
    namespace: str
    claim_key: str
    repo: str
    task_id: str
    task_kind: str
    revision: int
    task_path: str
    task_commit_sha: str
    task_blob_sha: str
    task_content_sha256: str
    executor_id: str
    operation_id: str
    claimed_at: str
    claim_status: str
    formal_execution_authorized: bool = False

    def to_json_bytes(self) -> bytes:
        payload = {
            "schema_version": self.schema_version,
            "namespace": self.namespace,
            "claim_key": self.claim_key,
            "repo": self.repo,
            "task_id": self.task_id,
            "task_kind": self.task_kind,
            "revision": self.revision,
            "task_path": self.task_path,
            "task_commit_sha": self.task_commit_sha,
            "task_blob_sha": self.task_blob_sha,
            "task_content_sha256": self.task_content_sha256,
            "executor_id": self.executor_id,
            "operation_id": self.operation_id,
            "claimed_at": self.claimed_at,
            "claim_status": self.claim_status,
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
        task_manager: TaskManager | None = None,
    ) -> "ClaimRecord":
        """Strictly parse and validate a claim record using Draft 2020-12 + FormatChecker.

        P1-04 guarantees:
        - Rejects unknown properties, type coercion (e.g., bool as int, int as str),
          invalid RFC 3339 date-time, invalid SHA/ID patterns, or wrong status/flags.
        - Enforces `task_kind` <-> `task_id` namespace consistency.
        - Enforces `claim_key`, `repo`, isolated simulated `task_path`, and `expected_filename`
          binding consistency.
        """
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception as err:
            raise ClaimRecordCorruptError(f"Invalid claim JSON syntax: {err}") from err
        if not isinstance(data, dict):
            raise ClaimRecordCorruptError("Claim JSON must be a JSON object.")

        # Strict Draft 2020-12 + FormatChecker validation (rejects unknown fields & bad types)
        schema_errors = sorted(
            _CLAIM_SCHEMA_VALIDATOR.iter_errors(data),
            key=lambda e: (list(e.absolute_path), e.message),
        )
        if schema_errors:
            formatted = "; ".join(
                f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
                for e in schema_errors
            )
            raise ClaimRecordCorruptError(
                f"Claim record schema validation failed: {formatted}"
            )

        # Extra strict Python bool-vs-int guard (in Python isinstance(True, int) is True)
        if type(data["revision"]) is not int or data["revision"] < 1:
            raise ClaimRecordCorruptError("Claim record revision must be a strict positive int.")
        if type(data["formal_execution_authorized"]) is not bool or (
            data["formal_execution_authorized"] is not False
        ):
            raise ClaimRecordCorruptError(
                "Claim record formal_execution_authorized must be strict boolean false."
            )

        task_id = data["task_id"]
        task_kind = data["task_kind"]
        revision = data["revision"]

        # Enforce task_kind <-> task_id namespace alignment
        if task_kind == "engineering" and not ENGINEERING_TASK_ID_PATTERN.fullmatch(task_id):
            raise ClaimRecordCorruptError(
                f"Claim record task_kind='engineering' conflicts with task_id '{task_id}'."
            )
        if task_kind == "work" and not WORK_ID_PATTERN.fullmatch(task_id):
            raise ClaimRecordCorruptError(
                f"Claim record task_kind='work' conflicts with task_id '{task_id}'."
            )

        # Enforce exact claim_key binding
        key = ClaimKey(task_id, revision)
        if data["claim_key"] != key.canonical:
            raise ClaimRecordCorruptError(
                f"Claim record claim_key '{data['claim_key']}' does not match expected '{key.canonical}'."
            )

        # Enforce exact repo binding when provided
        if expected_repo is not None and data["repo"] != expected_repo:
            raise ClaimRecordCorruptError(
                f"Claim record repo '{data['repo']}' does not match expected '{expected_repo}'."
            )

        # Enforce exact filename binding when provided
        if expected_filename is not None and expected_filename != key.filename():
            raise ClaimRecordCorruptError(
                f"Claim filename '{expected_filename}' does not match record key '{key.filename()}'."
            )

        # Enforce normalized isolated simulated task_path (never formal or traversal)
        try:
            norm_task_path = normalize_repo_path(data["task_path"])
        except Exception as err:
            raise ClaimRecordCorruptError(
                f"Claim record contains illegal task_path '{data['task_path']}': {err}"
            ) from err
        if norm_task_path != data["task_path"]:
            raise ClaimRecordCorruptError(
                f"Claim record task_path '{data['task_path']}' is not canonically normalized."
            )
        if task_manager is not None:
            try:
                task_manager.assert_file_namespace(norm_task_path, TaskNamespace.SIMULATED)
            except Exception as err:
                raise ClaimRecordCorruptError(
                    f"Claim record task_path '{norm_task_path}' violates isolated simulated scope: {err}"
                ) from err

        return cls(
            schema_version=data["schema_version"],
            namespace=data["namespace"],
            claim_key=data["claim_key"],
            repo=data["repo"],
            task_id=task_id,
            task_kind=task_kind,
            revision=revision,
            task_path=norm_task_path,
            task_commit_sha=data["task_commit_sha"],
            task_blob_sha=data["task_blob_sha"],
            task_content_sha256=data["task_content_sha256"],
            executor_id=data["executor_id"],
            operation_id=data["operation_id"],
            claimed_at=data["claimed_at"],
            claim_status=data["claim_status"],
            formal_execution_authorized=False,
        )


@dataclass(frozen=True)
class RecoveredClaim:
    """Remote claim record loaded directly from an isolated Git branch snapshot."""

    path: str
    ref_commit_sha: str
    blob_sha: str
    content_sha256: str
    record: ClaimRecord


@dataclass(frozen=True)
class PendingClaimAttempt:
    """Pre-request durable intent persisted BEFORE sending GraphQL createCommitOnBranch."""

    operation_id: str
    claim_key: str
    task_id: str
    revision: int
    executor_id: str
    claim_branch: str
    claim_path: str
    expected_branch_sha: str
    payload_sha256: str
    created_at: str
    state: str  # "PENDING_BEFORE_SEND" | "CLAIMED" | "LOST_RACE" | "CONFLICT" | "UNKNOWN_FROZEN"
    last_error: str = ""
    op_scope: str = "claim"  # "claim" | "lease" | "artifact"
    epoch: int | None = None
    fencing_token: int | None = None
    task_commit_sha: str | None = None
    evidence_id: str | None = None

    @property
    def unified_task_key(self) -> str:
        return f"{self.task_id}@r{self.revision}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "operation_id": self.operation_id,
            "claim_key": self.claim_key,
            "task_id": self.task_id,
            "revision": self.revision,
            "executor_id": self.executor_id,
            "claim_branch": self.claim_branch,
            "claim_path": self.claim_path,
            "expected_branch_sha": self.expected_branch_sha,
            "payload_sha256": self.payload_sha256,
            "created_at": self.created_at,
            "state": self.state,
            "last_error": self.last_error,
            "op_scope": self.op_scope,
        }
        if self.epoch is not None:
            out["epoch"] = self.epoch
        if self.fencing_token is not None:
            out["fencing_token"] = self.fencing_token
        if self.task_commit_sha is not None:
            out["task_commit_sha"] = self.task_commit_sha
        if self.evidence_id is not None:
            out["evidence_id"] = self.evidence_id
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PendingClaimAttempt":
        required = (
            "operation_id",
            "claim_key",
            "task_id",
            "revision",
            "executor_id",
            "claim_branch",
            "claim_path",
            "expected_branch_sha",
            "payload_sha256",
            "created_at",
            "state",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise ClaimJournalCorruptError(
                f"Persisted journal entry missing required field(s): {missing}"
            )
        state = data["state"]
        if not isinstance(state, str) or state not in VALID_JOURNAL_STATES:
            raise ClaimJournalCorruptError(f"Invalid journal attempt state: {state!r}")
        if type(data["revision"]) is not int or data["revision"] < 1:
            raise ClaimJournalCorruptError("Invalid revision in journal entry.")
        if not isinstance(data["operation_id"], str) or not OPERATION_ID_PATTERN.fullmatch(
            data["operation_id"]
        ):
            raise ClaimJournalCorruptError("Invalid operation_id in journal entry.")
        if not isinstance(data["expected_branch_sha"], str) or not SHA40_PATTERN.fullmatch(
            data["expected_branch_sha"]
        ):
            raise ClaimJournalCorruptError("Invalid expected_branch_sha in journal entry.")
        op_scope = str(data.get("op_scope", "claim"))
        if op_scope not in ("claim", "lease", "artifact"):
            raise ClaimJournalCorruptError(f"Invalid op_scope in journal entry: {op_scope!r}")
        epoch = data.get("epoch")
        if epoch is not None and (type(epoch) is not int or epoch < 1):
            raise ClaimJournalCorruptError("Invalid epoch in journal entry.")
        fencing_token = data.get("fencing_token")
        if fencing_token is not None and (type(fencing_token) is not int or fencing_token < 1):
            raise ClaimJournalCorruptError("Invalid fencing_token in journal entry.")
        task_commit_sha = data.get("task_commit_sha")
        if task_commit_sha is not None and (
            not isinstance(task_commit_sha, str) or not SHA40_PATTERN.fullmatch(task_commit_sha)
        ):
            raise ClaimJournalCorruptError("Invalid task_commit_sha in journal entry.")
        evidence_id = data.get("evidence_id")
        if evidence_id is not None and not isinstance(evidence_id, str):
            raise ClaimJournalCorruptError("Invalid evidence_id in journal entry.")
        return cls(
            operation_id=data["operation_id"],
            claim_key=str(data["claim_key"]),
            task_id=str(data["task_id"]),
            revision=data["revision"],
            executor_id=str(data["executor_id"]),
            claim_branch=str(data["claim_branch"]),
            claim_path=str(data["claim_path"]),
            expected_branch_sha=data["expected_branch_sha"],
            payload_sha256=str(data["payload_sha256"]),
            created_at=str(data["created_at"]),
            state=state,
            last_error=str(data.get("last_error", "")),
            op_scope=op_scope,
            epoch=epoch,
            fencing_token=fencing_token,
            task_commit_sha=task_commit_sha,
            evidence_id=evidence_id,
        )


def _normalize_unified_task_key(raw_key: str) -> str:
    """Strip scope prefix (`lease::` / `artifact::`) to unify per-task freeze scope."""
    for pref in ("lease::", "artifact::"):
        if raw_key.startswith(pref):
            return raw_key[len(pref) :]
    return raw_key


def _compute_journal_checksum(
    attempts_map: Mapping[str, Any],
    consumed_evidence: Mapping[str, Any] | None = None,
) -> str:
    if consumed_evidence:
        body: Any = {"attempts": attempts_map, "consumed_evidence": consumed_evidence}
    else:
        body = attempts_map
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class ClaimAttemptJournal:
    """Atomic, checksummed, lock-protected pre-request operation journal (P0-02).

    Recovery scope guarantee & explicit boundary:
    - Single-process & same-host cross-process (sharing the same `journal_path`):
      Protected by advisory lockfile + atomic temp-file/fsync/`os.replace` + SHA-256
      envelope. Any unresolved `PENDING_BEFORE_SEND` or `UNKNOWN_FROZEN` intent
      reloads as frozen across restarts.
    - Separate journals / cross-machine executors:
      Local file journals are NOT a global distributed freeze; cross-machine conflict
      protection relies strictly on GitHub's server-side atomic `expectedHeadOid` and
      committed remote claim records.
    """

    def __init__(
        self,
        journal_path: Path | str | None = None,
        *,
        lock_timeout_seconds: float = 5.0,
    ) -> None:
        self._journal_path = Path(journal_path) if journal_path is not None else None
        self._lock_timeout = float(lock_timeout_seconds)
        self._thread_lock = threading.RLock()
        self._attempts: dict[str, PendingClaimAttempt] = {}
        self._consumed_evidence: dict[str, str] = {}
        if self._journal_path is not None and self._journal_path.exists():
            with self._locked():
                self._load_unlocked()

    @property
    def is_durable(self) -> bool:
        return self._journal_path is not None

    @property
    def journal_path(self) -> Path | None:
        return self._journal_path

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._thread_lock:
            if self._journal_path is None:
                yield
                return
            self._journal_path.parent.mkdir(parents=True, exist_ok=True)
            lock_file = Path(f"{self._journal_path}.lock")
            deadline = time.monotonic() + self._lock_timeout
            lock_token = uuid.uuid4().hex
            fd: int | None = None
            while True:
                try:
                    fd = os.open(
                        str(lock_file),
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    )
                    lock_meta = json.dumps(
                        {
                            "pid": os.getpid(),
                            "hostname": socket.gethostname(),
                            "acquired_at": datetime.now(timezone.utc).strftime(
                                "%Y-%m-%dT%H:%M:%SZ"
                            ),
                            "token": lock_token,
                        },
                        sort_keys=True,
                    ).encode("utf-8")
                    os.write(fd, lock_meta)
                    os.fsync(fd)
                    os.close(fd)
                    fd = None
                    break
                except FileExistsError:
                    if time.monotonic() >= deadline:
                        # NEVER blindly delete an existing lockfile! Block safely with diagnostics.
                        raise ClaimJournalLockError(
                            f"Timed out acquiring journal lock '{lock_file.name}' after "
                            f"{self._lock_timeout}s; refusing blind lock deletion. "
                            "Inspect process liveness or run explicit recover_stale_lock()."
                        )
                    time.sleep(0.02)
            try:
                yield
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                # Only remove the lockfile if we still own the exact lock_token
                try:
                    if lock_file.exists():
                        cur_raw = lock_file.read_text(encoding="utf-8")
                        if lock_token in cur_raw:
                            lock_file.unlink(missing_ok=True)
                except OSError:
                    pass

    def recover_stale_lock(
        self,
        *,
        force_reason: str,
        allow_corrupt_lock: bool = False,
        current_hostname: str | None = None,
        pid_checker: Callable[[int], bool] | None = None,
        on_before_rename_hook: Callable[[], None] | None = None,
    ) -> StaleLockRecoveryRecord:
        """Auditably & concurrency-safely recover a crashed-process lockfile (P1-04).

        Safety rules:
        - Serializes concurrent `recover_stale_lock()` callers via a separate `<journal>.recovery.lock`.
        - Never removes a lockfile if holder PID is alive or belongs to a foreign host.
        - Re-verifies the exact `lock_token` immediately before atomically renaming `<journal>.lock`
          to a unique quarantine filename; if the lockfile was already replaced by a new live lock,
          aborts safely without touching the new lock!
        - Writes an auditable recovery entry to `<journal_path>.lock_recovery.log` BEFORE deleting
          the quarantined dead lockfile.
        """
        if self._journal_path is None:
            raise ClaimJournalError("In-memory journal has no lockfile to recover.")
        if not isinstance(force_reason, str) or not force_reason.strip():
            raise ClaimJournalLockError(
                "recover_stale_lock requires a non-empty auditable force_reason."
            )

        lock_file = Path(f"{self._journal_path}.lock")
        recovery_lock = Path(f"{self._journal_path}.recovery.lock")
        audit_log = Path(f"{self._journal_path}.lock_recovery.log")
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Serialize concurrent recovery attempts with a dedicated short-lived recovery lock
        recovery_lock.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._lock_timeout
        rfd: int | None = None
        while True:
            try:
                rfd = os.open(
                    str(recovery_lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY
                )
                os.write(rfd, f"recovery_pid={os.getpid()}\n".encode("ascii"))
                os.close(rfd)
                rfd = None
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise ClaimJournalLockError(
                        f"Timed out acquiring recovery mutex '{recovery_lock.name}'."
                    )
                time.sleep(0.02)

        try:
            if not lock_file.exists():
                return StaleLockRecoveryRecord(
                    lock_path=lock_file.name,
                    recovered=False,
                    dead_pid=None,
                    lock_hostname=None,
                    lock_token=None,
                    force_reason=force_reason.strip(),
                    recovered_at=now_iso,
                    audit_log_path=audit_log.name,
                )

            local_host = current_hostname or socket.gethostname()
            check_alive = pid_checker or _is_local_pid_alive
            raw_content = lock_file.read_text(encoding="utf-8", errors="replace")

            dead_pid: int | None = None
            lock_host: str | None = None
            lock_token: str | None = None

            try:
                meta = json.loads(raw_content)
                if not isinstance(meta, dict) or "pid" not in meta or "hostname" not in meta:
                    raise ValueError("Missing pid/hostname in lockfile metadata")
                dead_pid = meta["pid"]
                lock_host = str(meta["hostname"])
                lock_token = str(meta.get("token", ""))
                if type(dead_pid) is not int or dead_pid <= 0:
                    raise ValueError("Invalid PID in lockfile metadata")
            except Exception as err:
                if not allow_corrupt_lock:
                    raise ClaimJournalLockError(
                        f"Lockfile '{lock_file.name}' metadata is corrupt ({err}); "
                        "refusing blind deletion without explicit allow_corrupt_lock=True."
                    ) from err
            else:
                if lock_host != local_host:
                    raise ClaimJournalLockError(
                        f"Lockfile '{lock_file.name}' belongs to foreign host '{lock_host}' "
                        f"(local='{local_host}'); cannot verify liveness — refusing removal."
                    )
                if check_alive(dead_pid):
                    raise ClaimJournalLockError(
                        f"Lockfile '{lock_file.name}' holder PID {dead_pid} is still alive; "
                        "refusing unsafe lock removal."
                    )

            # Optional fault-injection hook to simulate a new live lock replacing the dead lock right before quarantine
            if on_before_rename_hook is not None:
                on_before_rename_hook()

            # Re-verify lockfile still exists with the EXACT same content/token before quarantining!
            if not lock_file.exists():
                return StaleLockRecoveryRecord(
                    lock_path=lock_file.name,
                    recovered=False,
                    dead_pid=dead_pid,
                    lock_hostname=lock_host,
                    lock_token=lock_token,
                    force_reason=force_reason.strip(),
                    recovered_at=now_iso,
                    audit_log_path=audit_log.name,
                )
            current_raw = lock_file.read_text(encoding="utf-8", errors="replace")
            if current_raw != raw_content:
                # Lockfile changed concurrently (e.g., new live lock acquired) -> NEVER delete it!
                raise ClaimJournalLockError(
                    f"Lockfile '{lock_file.name}' changed concurrently during recovery; "
                    "aborting to avoid deleting a newly acquired live lock."
                )

            # Atomically quarantine the confirmed-dead lockfile before unlinking
            quarantine = Path(f"{self._journal_path}.lock.dead.{uuid.uuid4().hex[:8]}")
            try:
                os.rename(lock_file, quarantine)
            except FileNotFoundError:
                return StaleLockRecoveryRecord(
                    lock_path=lock_file.name,
                    recovered=False,
                    dead_pid=dead_pid,
                    lock_hostname=lock_host,
                    lock_token=lock_token,
                    force_reason=force_reason.strip(),
                    recovered_at=now_iso,
                    audit_log_path=audit_log.name,
                )

            record = StaleLockRecoveryRecord(
                lock_path=lock_file.name,
                recovered=True,
                dead_pid=dead_pid,
                lock_hostname=lock_host,
                lock_token=lock_token,
                force_reason=force_reason.strip(),
                recovered_at=now_iso,
                audit_log_path=audit_log.name,
            )
            audit_log.parent.mkdir(parents=True, exist_ok=True)
            with open(audit_log, "a", encoding="utf-8") as af:
                af.write(
                    json.dumps(
                        {
                            "lock_path": record.lock_path,
                            "dead_pid": record.dead_pid,
                            "lock_hostname": record.lock_hostname,
                            "lock_token": record.lock_token,
                            "force_reason": record.force_reason,
                            "recovered_at": record.recovered_at,
                        },
                        sort_keys=True,
                    )
                    + "\n"
                )
                af.flush()
                os.fsync(af.fileno())
            quarantine.unlink(missing_ok=True)
            return record
        finally:
            if rfd is not None:
                try:
                    os.close(rfd)
                except OSError:
                    pass
            try:
                recovery_lock.unlink(missing_ok=True)
            except OSError:
                pass

    def _load_unlocked(self) -> None:
        assert self._journal_path is not None
        if not self._journal_path.exists():
            self._attempts = {}
            return
        try:
            raw_text = self._journal_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except Exception as err:
            raise ClaimJournalCorruptError(
                f"Corrupt or truncated claim journal '{self._journal_path.name}': {err}"
            ) from err

        if not isinstance(parsed, dict):
            raise ClaimJournalCorruptError("Claim journal root must be a JSON object.")

        if "schema_version" not in parsed or "attempts" not in parsed or "journal_sha256" not in parsed:
            raise ClaimJournalCorruptError(
                "Claim journal missing required envelope fields (schema_version, attempts, journal_sha256)."
            )
        if parsed["schema_version"] != "1.0" or not isinstance(parsed["attempts"], dict):
            raise ClaimJournalCorruptError("Unsupported claim journal envelope format.")

        consumed_raw = parsed.get("consumed_evidence")
        if consumed_raw is not None and not isinstance(consumed_raw, dict):
            raise ClaimJournalCorruptError("consumed_evidence in journal must be an object.")
        expected_sum = _compute_journal_checksum(parsed["attempts"], consumed_raw)
        if parsed["journal_sha256"] != expected_sum:
            raise ClaimJournalCorruptError(
                "Claim journal SHA-256 integrity checksum mismatch (file truncated or tampered)."
            )

        loaded: dict[str, PendingClaimAttempt] = {}
        for op_id, item in parsed["attempts"].items():
            if not isinstance(item, Mapping):
                raise ClaimJournalCorruptError(f"Malformed journal entry for '{op_id}'.")
            entry = PendingClaimAttempt.from_dict(item)
            if entry.operation_id != op_id:
                raise ClaimJournalCorruptError(
                    f"Journal key '{op_id}' does not match entry operation_id '{entry.operation_id}'."
                )
            loaded[op_id] = entry
        self._attempts = loaded
        self._consumed_evidence = (
            {str(k): str(v) for k, v in consumed_raw.items()}
            if consumed_raw is not None
            else {}
        )

    def _atomic_flush_unlocked(self) -> None:
        if self._journal_path is None:
            return
        self._journal_path.parent.mkdir(parents=True, exist_ok=True)
        attempts_map = {
            op_id: a.to_dict() for op_id, a in sorted(self._attempts.items())
        }
        consumed_map = dict(sorted(self._consumed_evidence.items()))
        envelope: dict[str, Any] = {
            "schema_version": "1.0",
            "journal_sha256": _compute_journal_checksum(
                attempts_map, consumed_map if consumed_map else None
            ),
            "attempts": attempts_map,
        }
        if consumed_map:
            envelope["consumed_evidence"] = consumed_map
        serialized = (
            json.dumps(envelope, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

        tmp_path = self._journal_path.with_name(
            f"{self._journal_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        )
        try:
            with open(tmp_path, "wb") as f:
                f.write(serialized)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self._journal_path)
        except Exception as err:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise ClaimJournalError(
                f"Atomic journal persistence failed; aborting before remote write: {err}"
            ) from err

    def record_new(self, attempt: PendingClaimAttempt) -> None:
        """Persist a brand-new pre-request intent; strictly forbids overwriting existing operation_id."""
        self.check_and_record_pending(attempt, enforce_unfrozen_key=False)

    def check_and_record_pending(
        self,
        attempt: PendingClaimAttempt,
        *,
        enforce_unfrozen_key: bool = True,
        consume_evidence_id: str | None = None,
    ) -> None:
        """Atomically check unified per-task unresolved intents AND register `attempt` under ONE lock.

        DY-DEV-001-05-R1 P0-01 & P0-02 guarantees:
        - Checks ALL unresolved (`PENDING_BEFORE_SEND` / `UNKNOWN_FROZEN`) intents across
          claim, lease, AND artifact scopes sharing the same unified `(task_id, revision)` key.
        - Atomically checks & records one-time `consume_evidence_id` to block evidence replay
          across processes and restarts.
        """
        with self._locked():
            if self._journal_path is not None and self._journal_path.exists():
                self._load_unlocked()
            if attempt.operation_id in self._attempts:
                raise DuplicateOperationIdError(
                    f"Duplicate operation_id '{attempt.operation_id}' cannot overwrite existing journal history."
                )
            if consume_evidence_id is not None and consume_evidence_id in self._consumed_evidence:
                raise DuplicateOperationIdError(
                    f"Takeover evidence_id '{consume_evidence_id}' has already been consumed "
                    f"by operation '{self._consumed_evidence[consume_evidence_id]}'; replay rejected."
                )
            if enforce_unfrozen_key:
                target_task_key = attempt.unified_task_key
                for existing in self._attempts.values():
                    if (
                        existing.unified_task_key == target_task_key
                        and existing.state in UNRESOLVED_FREEZING_STATES
                    ):
                        raise ClaimFrozenError(
                            f"Task '{target_task_key}' is atomically blocked by unresolved "
                            f"{existing.op_scope} intent (operation_id='{existing.operation_id}', "
                            f"state='{existing.state}'); cannot start concurrent operation."
                        )
            self._attempts[attempt.operation_id] = attempt
            if consume_evidence_id is not None:
                self._consumed_evidence[consume_evidence_id] = attempt.operation_id
            try:
                self._atomic_flush_unlocked()
            except Exception:
                self._attempts.pop(attempt.operation_id, None)
                if consume_evidence_id is not None:
                    self._consumed_evidence.pop(consume_evidence_id, None)
                raise

    def is_evidence_consumed(self, evidence_id: str) -> bool:
        with self._locked():
            if self._journal_path is not None and self._journal_path.exists():
                self._load_unlocked()
            return evidence_id in self._consumed_evidence

    def update_state(
        self, operation_id: str, new_state: str, *, last_error: str = ""
    ) -> PendingClaimAttempt:
        """Transition an existing intent's state atomically without erasing operation history."""
        if new_state not in VALID_JOURNAL_STATES:
            raise ClaimJournalError(f"Invalid journal state '{new_state}'.")
        with self._locked():
            if self._journal_path is not None and self._journal_path.exists():
                self._load_unlocked()
            if operation_id not in self._attempts:
                raise ClaimJournalError(
                    f"Cannot update unknown operation_id '{operation_id}'."
                )
            cur = self._attempts[operation_id]
            if cur.state in TERMINAL_JOURNAL_STATES and cur.state != new_state:
                raise ClaimJournalError(
                    f"Cannot mutate terminal journal state '{cur.state}' for '{operation_id}' to '{new_state}'."
                )
            updated = PendingClaimAttempt(
                operation_id=cur.operation_id,
                claim_key=cur.claim_key,
                task_id=cur.task_id,
                revision=cur.revision,
                executor_id=cur.executor_id,
                claim_branch=cur.claim_branch,
                claim_path=cur.claim_path,
                expected_branch_sha=cur.expected_branch_sha,
                payload_sha256=cur.payload_sha256,
                created_at=cur.created_at,
                state=new_state,
                last_error=last_error,
                op_scope=cur.op_scope,
                epoch=cur.epoch,
                fencing_token=cur.fencing_token,
                task_commit_sha=cur.task_commit_sha,
                evidence_id=cur.evidence_id,
            )
            prev = cur
            self._attempts[operation_id] = updated
            try:
                self._atomic_flush_unlocked()
            except Exception:
                self._attempts[operation_id] = prev
                raise
            return updated

    def get(self, operation_id: str) -> PendingClaimAttempt | None:
        with self._locked():
            if self._journal_path is not None and self._journal_path.exists():
                self._load_unlocked()
            return self._attempts.get(operation_id)

    def has_frozen_attempt(self, claim_key: str) -> PendingClaimAttempt | None:
        """Return any unresolved attempt across claim/lease/artifact scopes for the same task key."""
        target_task_key = _normalize_unified_task_key(claim_key)
        with self._locked():
            if self._journal_path is not None and self._journal_path.exists():
                self._load_unlocked()
            for attempt in self._attempts.values():
                if (
                    attempt.unified_task_key == target_task_key
                    and attempt.state in UNRESOLVED_FREEZING_STATES
                ):
                    return attempt
            return None

    def list_unresolved_attempts(self) -> tuple[PendingClaimAttempt, ...]:
        """List all unresolved (`PENDING_BEFORE_SEND` / `UNKNOWN_FROZEN`) intents requiring reconciliation."""
        with self._locked():
            if self._journal_path is not None and self._journal_path.exists():
                self._load_unlocked()
            return tuple(
                a for a in self._attempts.values() if a.state in UNRESOLVED_FREEZING_STATES
            )

    def all_attempts(self) -> tuple[PendingClaimAttempt, ...]:
        with self._locked():
            if self._journal_path is not None and self._journal_path.exists():
                self._load_unlocked()
            return tuple(self._attempts.values())


@dataclass(frozen=True)
class ClaimAttemptResult:
    """Result of an isolated unique claim attempt or reconciliation."""

    outcome: ClaimOutcome
    claim_key: str
    executor_id: str
    operation_id: str | None
    claim_branch: str
    claim_path: str
    claim_record: ClaimRecord | None = None
    existing_claim: ClaimRecord | None = None
    claim_commit_sha: str | None = None
    claim_blob_sha: str | None = None
    reconciliation: UnknownWriteReconciliation | None = None
    detail: str = ""
    frozen: bool = False
    auto_retry_allowed: bool = False
    execution_triggered: bool = False
    formal_execution_authorized: bool = False


class IsolatedClaimManager:
    """Isolated unique `(task_id, revision)` claim manager backed by GraphQL atomic CAS."""

    def __init__(
        self,
        adapter: GitHubAdapter,
        *,
        claim_branch: str,
        claim_directory: str,
        executor_id: str,
        task_manager: TaskManager | None = None,
        task_directory: str | None = None,
        safety_config: RuntimeSafetyConfig | None = None,
        journal: ClaimAttemptJournal | None = None,
        require_durable_journal: bool | None = None,
    ) -> None:
        if not isinstance(executor_id, str) or not EXECUTOR_ID_PATTERN.fullmatch(
            executor_id
        ):
            raise ClaimError(
                f"Invalid executor_id '{executor_id}'; must match {EXECUTOR_ID_PATTERN.pattern}."
            )
        norm_dir = normalize_repo_path(claim_directory.rstrip("/"))
        adapter.policy.assert_write_target(
            claim_branch, f"{norm_dir}/__scope_probe__{CLAIM_FILENAME_SUFFIX}"
        )

        resolved_safety = safety_config or RuntimeSafetyConfig()
        resolved_tm = task_manager or TaskManager(adapter, safety_config=resolved_safety)
        expected_repo = f"{adapter.policy.owner}/{adapter.policy.repo}"
        if resolved_tm.repo_full_name != expected_repo:
            raise TaskVersionConflictError(
                f"TaskManager repo '{resolved_tm.repo_full_name}' mismatches adapter repo '{expected_repo}'."
            )

        # Stage 5 Pre-Hardening Item 9: Default-require durable journal for ALL non-mock transports
        # (does NOT depend on recognizing only two concrete transport classes!).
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
                "Real or non-mock GitHub transports require a durable file-backed "
                "ClaimAttemptJournal(journal_path=...); in-memory journals are forbidden."
            )

        # Stage 5 Pre-Hardening Items 7 & 8: Fixed authoritative task_directory, claim_directory,
        # and coordination branch — NEVER derived dynamically from candidate paths!
        fixed_task_dir = normalize_repo_path(
            (
                task_directory
                if task_directory is not None
                else DEFAULT_AUTHORITATIVE_SIMULATED_TASK_DIR
            ).rstrip("/")
        )
        resolved_tm.assert_file_namespace(
            f"{fixed_task_dir}/__scope_probe__.task.json", TaskNamespace.SIMULATED
        )
        if norm_dir == fixed_task_dir or norm_dir.startswith(fixed_task_dir + "/") or fixed_task_dir.startswith(norm_dir + "/"):
            raise TaskNamespaceViolationError(
                f"claim_directory '{norm_dir}' and authoritative task_directory '{fixed_task_dir}' must be disjoint."
            )

        self._adapter = adapter
        self._task_manager = resolved_tm
        self._claim_branch = claim_branch
        self._claim_directory = norm_dir
        self._task_directory = fixed_task_dir
        self._executor_id = executor_id
        self._safety = resolved_safety
        self._journal = resolved_journal

    @property
    def task_directory(self) -> str:
        return self._task_directory

    @property
    def repo_full_name(self) -> str:
        return f"{self._adapter.policy.owner}/{self._adapter.policy.repo}"

    @property
    def claim_branch(self) -> str:
        return self._claim_branch

    @property
    def claim_directory(self) -> str:
        return self._claim_directory

    @property
    def executor_id(self) -> str:
        return self._executor_id

    @property
    def journal(self) -> ClaimAttemptJournal:
        return self._journal

    def claim_path_for(self, key: ClaimKey) -> str:
        return f"{self._claim_directory}/{key.filename()}"

    def _reverify_candidate_authoritatively(
        self, candidate: BoundTaskCandidate
    ) -> tuple[BoundTaskCandidate, ClaimKey]:
        """P0-01: Mandatory entry re-verification from fixed remote commit (zero bypass)."""
        if not isinstance(candidate, BoundTaskCandidate):
            raise ClaimAuthorizationError(
                f"Expected BoundTaskCandidate, got {type(candidate).__name__}."
            )
        if candidate.namespace is not TaskNamespace.SIMULATED:
            raise ClaimAuthorizationError(
                "Formal tasks are strictly read-only in Stage 4; formal claiming is forbidden."
            )
        if candidate.formal_authorized is not False:
            raise ClaimAuthorizationError(
                "Invalid candidate: formal_authorized MUST be False in Stage 4."
            )
        if candidate.binding.repo != self.repo_full_name:
            raise TaskVersionConflictError(
                f"Candidate repo '{candidate.binding.repo}' mismatches adapter repo '{self.repo_full_name}'."
            )
        if candidate.task_id is None or candidate.revision is None:
            raise ClaimAuthorizationError("Candidate missing task_id or revision.")

        # Unconditionally re-load & re-validate from fixed remote commit under SIMULATED namespace
        reverified = self._task_manager.load_and_bind_task(
            candidate.binding.task_path,
            commit_sha=candidate.binding.task_commit_sha,
            namespace=TaskNamespace.SIMULATED,
            expected_repo=self.repo_full_name,
            expected_blob_sha=candidate.binding.blob_sha,
            expected_content_sha256=candidate.binding.content_sha256,
            expected_task_id=candidate.task_id,
            expected_revision=candidate.revision,
            strict_schema=True,
        )

        # Every authorization & eligibility check operates STRICTLY on `reverified`!
        if reverified.namespace is not TaskNamespace.SIMULATED:
            raise ClaimAuthorizationError(
                "Re-verified candidate is not in SIMULATED namespace."
            )
        if reverified.formal_authorized is not False:
            raise ClaimAuthorizationError(
                "Re-verified candidate cannot carry formal_authorized=True in Stage 4."
            )
        if reverified.task_type not in (
            CandidateTaskType.ENGINEERING_JSON,
            CandidateTaskType.WORK_JSON,
        ):
            raise ClaimAuthorizationError(
                f"Re-verified candidate type '{reverified.task_type.value}' is not claimable."
            )
        if not reverified.schema_valid or not reverified.isolated_claim_eligible:
            raise ClaimAuthorizationError(
                f"Re-verified candidate '{reverified.binding.task_path}' is NOT eligible for claiming: "
                f"{'; '.join(reverified.denial_reasons or reverified.schema_errors)}"
            )
        if reverified.task_id is None or reverified.revision is None:
            raise ClaimAuthorizationError("Re-verified candidate missing task_id or revision.")

        # Stage 5 Pre-Hardening Items 7 & 8: Enforce candidate belongs strictly to FIXED authoritative task_directory
        if not reverified.binding.task_path.startswith(self._task_directory + "/"):
            raise TaskNamespaceViolationError(
                f"Cross-directory bypass rejected: task '{reverified.binding.task_path}' "
                f"is outside fixed authoritative task_directory '{self._task_directory}/'."
            )

        return reverified, ClaimKey(reverified.task_id, reverified.revision)

    def get_existing_claim(
        self,
        task_id: str,
        revision: int,
        *,
        ref: str | None = None,
    ) -> RecoveredClaim | None:
        """Read and strictly validate a single persisted claim record (fail-closed on corruption)."""
        key = ClaimKey(task_id, revision)
        path = self.claim_path_for(key)
        resolved_ref = (
            ref
            if (ref is not None and SHA40_PATTERN.fullmatch(ref))
            else self._adapter.get_ref(self._claim_branch).commit_sha
        )
        try:
            file_obj = self._adapter.get_file(path, ref=resolved_ref)
        except GitHubNotFoundError:
            return None
        record = ClaimRecord.from_json_bytes(
            file_obj.content_bytes,
            expected_repo=self.repo_full_name,
            expected_filename=key.filename(),
            task_manager=self._task_manager,
        )
        if record.task_id != task_id or record.revision != revision:
            raise ClaimRecordCorruptError(
                f"Claim file '{path}' contains mismatched key ({record.task_id}, rev {record.revision})."
            )
        if not record.task_path.startswith(self._task_directory + "/"):
            raise ClaimRecordCorruptError(
                f"Claim file '{path}' references task_path '{record.task_path}' outside "
                f"fixed authoritative task_directory '{self._task_directory}/'."
            )
        return RecoveredClaim(
            path=path,
            ref_commit_sha=resolved_ref,
            blob_sha=file_obj.blob_sha,
            content_sha256=file_obj.content_sha256,
            record=record,
        )

    def recover_all_claims(
        self, *, ref: str | None = None
    ) -> tuple[RecoveredClaim, ...]:
        """P1-04: Recover and strictly validate ALL claim records in `claim_directory`.

        Fail-closed guarantees:
        - Uses fixed-commit Git Trees API (`list_directory_complete`).
        - Validates EVERY `.claim.json` file against Draft 2020-12 schema + FormatChecker,
          `repo` ownership, isolated simulated `task_path`, exact filename consistency,
          and uniqueness of `claim_key`.
        - NEVER ignores or skips a corrupt, forged, or unverifiable record; raises
          `ClaimRecordCorruptError` immediately to stop claiming.
        """
        resolved_commit = (
            ref
            if (ref is not None and SHA40_PATTERN.fullmatch(ref))
            else self._adapter.get_ref(self._claim_branch).commit_sha
        )
        try:
            tree_listing = self._adapter.list_directory_complete(
                self._claim_directory, ref=resolved_commit
            )
        except GitHubNotFoundError:
            return ()

        recovered: list[RecoveredClaim] = []
        seen_keys: set[str] = set()
        for entry in tree_listing.entries:
            if entry.entry_type != "file":
                continue
            if not entry.name.endswith(CLAIM_FILENAME_SUFFIX):
                continue
            file_obj = self._adapter.get_file(entry.path, ref=resolved_commit)
            if file_obj.blob_sha != entry.blob_sha:
                raise ClaimRecordCorruptError(
                    f"Blob SHA drift on claim file '{entry.path}'@{resolved_commit[:8]}."
                )
            record = ClaimRecord.from_json_bytes(
                file_obj.content_bytes,
                expected_repo=self.repo_full_name,
                expected_filename=entry.name,
                task_manager=self._task_manager,
            )
            if not record.task_path.startswith(self._task_directory + "/"):
                raise ClaimRecordCorruptError(
                    f"Claim file '{entry.path}' references task_path '{record.task_path}' "
                    f"outside fixed authoritative task_directory '{self._task_directory}/'."
                )
            if record.claim_key in seen_keys:
                raise ClaimRecordCorruptError(
                    f"Duplicate claim_key '{record.claim_key}' encountered during batch recovery."
                )
            seen_keys.add(record.claim_key)
            recovered.append(
                RecoveredClaim(
                    path=entry.path,
                    ref_commit_sha=resolved_commit,
                    blob_sha=file_obj.blob_sha,
                    content_sha256=file_obj.content_sha256,
                    record=record,
                )
            )
        return tuple(recovered)

    def claim_task(
        self,
        candidate: BoundTaskCandidate,
        *,
        operation_id: str | None = None,
        observed_branch_sha: str | None = None,
        known_latest_revision: int | None = None,
    ) -> ClaimAttemptResult:
        """Atomically claim a unique `(task_id, revision)` on the isolated test branch.

        R1 Mandatory Security Pipeline:
        1. Unconditionally re-loads & re-validates candidate from fixed remote commit (P0-01).
        2. Checks local durable journal for ANY unresolved intent (`PENDING_BEFORE_SEND` or
           `UNKNOWN_FROZEN`) on this key and raises `ClaimFrozenError` (P0-02).
        3. Resolves `expected_branch_sha` and performs authoritative task-directory latest
           revision check bound to that exact CAS commit (P1-03).
        4. Recovers & strictly validates ALL existing claim records at `expected_branch_sha`
           (P1-04: any corrupt/forged claim stops the flow).
        5. Persists `PENDING_BEFORE_SEND` atomically in journal BEFORE sending GraphQL CAS
           (forbidding duplicate `operation_id` reuse) (P0-02).
        6. Executes create-only GraphQL `createCommitOnBranch(expectedHeadOid=...)`; freezes
           on ANY uncertain exception (timeout, network, 5xx, readback mismatch, post-conflict
           query failure) with `auto_retry_allowed=False` and `execution_triggered=False`.
        """
        # 1. P0-01 Mandatory authoritative entry re-verification (never trust caller object)
        reverified, key = self._reverify_candidate_authoritatively(candidate)
        claim_path = self.claim_path_for(key)

        # 2. P0-02 Unresolved intent freeze check (blocks PENDING_BEFORE_SEND AND UNKNOWN_FROZEN)
        frozen_attempt = self._journal.has_frozen_attempt(key.canonical)
        if frozen_attempt is not None:
            raise ClaimFrozenError(
                f"Claim key '{key.canonical}' is frozen by unresolved intent "
                f"(operation_id='{frozen_attempt.operation_id}', state='{frozen_attempt.state}'); "
                "reconcile before any new claim attempt."
            )

        if known_latest_revision is not None and reverified.revision < known_latest_revision:
            return ClaimAttemptResult(
                outcome=ClaimOutcome.STALE_REVISION_REJECTED,
                claim_key=key.canonical,
                executor_id=self._executor_id,
                operation_id=None,
                claim_branch=self._claim_branch,
                claim_path=claim_path,
                detail=(
                    f"Refusing obsolete revision {reverified.revision}; "
                    f"known latest revision is {known_latest_revision}."
                ),
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        # 3. Resolve exact CAS precondition (`expected_branch_sha`)
        if observed_branch_sha is not None:
            if not SHA40_PATTERN.fullmatch(observed_branch_sha):
                raise TaskVersionConflictError(
                    f"observed_branch_sha must be a 40-hex commit SHA; got '{observed_branch_sha}'."
                )
            expected_branch_sha = observed_branch_sha
        else:
            expected_branch_sha = self._adapter.get_ref(self._claim_branch).commit_sha

        # 3b. P1-03 + Stage 5 Pre-Hardening Item 7: Authoritative task directory is FIXED (never derived!)
        auth_ver = self._task_manager.verify_authoritative_task_version(
            task_directory=self._task_directory,
            authority_commit_sha=expected_branch_sha,
            candidate=reverified,
        )

        # 4. P1-04 Strict existing claim recovery & duplicate/higher-revision check (fail-closed)
        existing_claims = self.recover_all_claims(ref=expected_branch_sha)
        higher_existing_claim: ClaimRecord | None = None
        for rec in existing_claims:
            if rec.record.task_id != key.task_id:
                continue
            if rec.record.revision == key.revision:
                return ClaimAttemptResult(
                    outcome=ClaimOutcome.ALREADY_CLAIMED,
                    claim_key=key.canonical,
                    executor_id=self._executor_id,
                    operation_id=None,
                    claim_branch=self._claim_branch,
                    claim_path=claim_path,
                    existing_claim=rec.record,
                    claim_commit_sha=expected_branch_sha,
                    claim_blob_sha=rec.blob_sha,
                    detail=f"Task '{key.canonical}' already claimed by '{rec.record.executor_id}'.",
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )
            if rec.record.revision > key.revision:
                if (
                    higher_existing_claim is None
                    or rec.record.revision > higher_existing_claim.revision
                ):
                    higher_existing_claim = rec.record

        if higher_existing_claim is not None:
            return ClaimAttemptResult(
                outcome=ClaimOutcome.STALE_REVISION_REJECTED,
                claim_key=key.canonical,
                executor_id=self._executor_id,
                operation_id=None,
                claim_branch=self._claim_branch,
                claim_path=claim_path,
                existing_claim=higher_existing_claim,
                detail=(
                    f"Refusing obsolete revision {key.revision}; higher revision "
                    f"{higher_existing_claim.revision} is already claimed by "
                    f"'{higher_existing_claim.executor_id}'."
                ),
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        if not auth_ver.is_latest:
            return ClaimAttemptResult(
                outcome=ClaimOutcome.STALE_REVISION_REJECTED,
                claim_key=key.canonical,
                executor_id=self._executor_id,
                operation_id=None,
                claim_branch=self._claim_branch,
                claim_path=claim_path,
                existing_claim=None,
                detail=(
                    f"Refusing obsolete revision {key.revision}; authoritative task directory "
                    f"'{auth_ver.task_directory}'@{expected_branch_sha[:8]} already has higher "
                    f"published (unclaimed) revision {auth_ver.latest_published_revision} "
                    f"({', '.join(auth_ver.higher_revision_paths)})."
                ),
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        # 5. P0-02 Generate & atomically persist operation_id BEFORE sending any network mutation
        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise ClaimError(f"Invalid operation_id format: '{op_id}'.")

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        claim_record = ClaimRecord(
            schema_version="1.0",
            namespace=TaskNamespace.SIMULATED.value,
            claim_key=key.canonical,
            repo=reverified.binding.repo,
            task_id=key.task_id,
            task_kind=reverified.task_kind,
            revision=key.revision,
            task_path=reverified.binding.task_path,
            task_commit_sha=reverified.binding.task_commit_sha,
            task_blob_sha=reverified.binding.blob_sha,
            task_content_sha256=reverified.binding.content_sha256,
            executor_id=self._executor_id,
            operation_id=op_id,
            claimed_at=now_iso,
            claim_status="CLAIMED_ISOLATED_PROTOTYPE",
            formal_execution_authorized=False,
        )
        payload_bytes = claim_record.to_json_bytes()
        # Self-check serialized bytes against strict Draft 2020-12 schema before writing
        ClaimRecord.from_json_bytes(
            payload_bytes,
            expected_repo=self.repo_full_name,
            expected_filename=key.filename(),
            task_manager=self._task_manager,
        )
        payload_sha256 = compute_sha256(payload_bytes)

        pending = PendingClaimAttempt(
            operation_id=op_id,
            claim_key=key.canonical,
            task_id=key.task_id,
            revision=key.revision,
            executor_id=self._executor_id,
            claim_branch=self._claim_branch,
            claim_path=claim_path,
            expected_branch_sha=expected_branch_sha,
            payload_sha256=payload_sha256,
            created_at=now_iso,
            state="PENDING_BEFORE_SEND",
        )
        # Stage 5 Pre-Hardening Items 1 & 2: Atomic single-lock check-and-register BEFORE send!
        self._journal.check_and_record_pending(pending, enforce_unfrozen_key=True)

        def _verify_persisted_before_send(_intent: PendingWriteIntent) -> None:
            if self._journal.get(op_id) is None:
                raise ClaimJournalError(
                    f"Pre-send invariant violated: operation_id '{op_id}' missing from journal."
                )

        # 6. Execute atomic create-only GraphQL CAS write; freeze ALL uncertain outcomes
        try:
            write_res = self._adapter.controlled_write_file(
                branch=self._claim_branch,
                path=claim_path,
                content_bytes=payload_bytes,
                commit_message=f"claim(isolated): {key.canonical} by {self._executor_id}",
                expected_branch_sha=expected_branch_sha,
                expected_file_sha=None,
                operation_id=op_id,
                on_before_send=_verify_persisted_before_send,
            )
            self._journal.update_state(op_id, "CLAIMED")
            return ClaimAttemptResult(
                outcome=ClaimOutcome.CLAIMED,
                claim_key=key.canonical,
                executor_id=self._executor_id,
                operation_id=op_id,
                claim_branch=self._claim_branch,
                claim_path=claim_path,
                claim_record=claim_record,
                claim_commit_sha=write_res.commit_sha,
                claim_blob_sha=write_res.blob_sha,
                detail="Atomic GraphQL expectedHeadOid claim succeeded and read-back verified.",
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )
        except GitHubConflictError as err:
            # Concurrent race or branch moved -> re-read remote state; freeze if re-read fails!
            try:
                latest_head = self._adapter.get_ref(self._claim_branch).commit_sha
                reread = self.get_existing_claim(
                    key.task_id, key.revision, ref=latest_head
                )
            except ClaimRecordCorruptError as corrupt_err:
                self._journal.update_state(
                    op_id, "UNKNOWN_FROZEN", last_error=str(corrupt_err)
                )
                raise
            except Exception as query_err:
                self._journal.update_state(
                    op_id, "UNKNOWN_FROZEN", last_error=str(query_err)
                )
                return ClaimAttemptResult(
                    outcome=ClaimOutcome.UNKNOWN_FROZEN,
                    claim_key=key.canonical,
                    executor_id=self._executor_id,
                    operation_id=op_id,
                    claim_branch=self._claim_branch,
                    claim_path=claim_path,
                    detail=(
                        f"Post-conflict remote query failed ({query_err}); claim frozen in "
                        f"UNKNOWN_FROZEN state (operation_id='{op_id}')."
                    ),
                    frozen=True,
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )

            if reread is not None:
                if reread.record.operation_id == op_id:
                    try:
                        rec = self._adapter.reconcile_unknown_write(
                            branch=self._claim_branch,
                            path=claim_path,
                            expected_branch_sha=expected_branch_sha,
                            expected_content_sha256=payload_sha256,
                            operation_id=op_id,
                        )
                    except Exception as rec_err:
                        self._journal.update_state(
                            op_id, "UNKNOWN_FROZEN", last_error=str(rec_err)
                        )
                        return ClaimAttemptResult(
                            outcome=ClaimOutcome.UNKNOWN_FROZEN,
                            claim_key=key.canonical,
                            executor_id=self._executor_id,
                            operation_id=op_id,
                            claim_branch=self._claim_branch,
                            claim_path=claim_path,
                            detail=f"Post-conflict reconciliation query failed ({rec_err}); frozen.",
                            frozen=True,
                            auto_retry_allowed=False,
                            execution_triggered=False,
                            formal_execution_authorized=False,
                        )
                    if rec.outcome == "APPLIED_VERIFIED_BY_OP_ID":
                        self._journal.update_state(op_id, "CLAIMED")
                        return ClaimAttemptResult(
                            outcome=ClaimOutcome.CLAIMED_VERIFIED_ON_REREAD,
                            claim_key=key.canonical,
                            executor_id=self._executor_id,
                            operation_id=op_id,
                            claim_branch=self._claim_branch,
                            claim_path=claim_path,
                            claim_record=reread.record,
                            existing_claim=reread.record,
                            claim_commit_sha=rec.matched_commit_sha,
                            claim_blob_sha=reread.blob_sha,
                            reconciliation=rec,
                            detail="Verified own claim on post-conflict re-read.",
                            frozen=False,
                            auto_retry_allowed=False,
                            execution_triggered=False,
                            formal_execution_authorized=False,
                        )
                    # Stage 5 Pre-Hardening Item 6: Same operation_id with insufficient attribution
                    # evidence MUST remain UNKNOWN_FROZEN (NEVER mark LOST_RACE!).
                    self._journal.update_state(
                        op_id,
                        "UNKNOWN_FROZEN",
                        last_error=f"Same operation_id unproven on post-conflict reread ({rec.outcome})",
                    )
                    return ClaimAttemptResult(
                        outcome=ClaimOutcome.UNKNOWN_FROZEN,
                        claim_key=key.canonical,
                        executor_id=self._executor_id,
                        operation_id=op_id,
                        claim_branch=self._claim_branch,
                        claim_path=claim_path,
                        existing_claim=reread.record,
                        claim_commit_sha=latest_head,
                        claim_blob_sha=reread.blob_sha,
                        reconciliation=rec,
                        detail=(
                            f"Remote claim carries same operation_id='{op_id}' but attribution "
                            f"is unproven ({rec.outcome}); keeping UNKNOWN_FROZEN (not LOST_RACE)."
                        ),
                        frozen=True,
                        auto_retry_allowed=False,
                        execution_triggered=False,
                        formal_execution_authorized=False,
                    )
                self._journal.update_state(op_id, "LOST_RACE")
                return ClaimAttemptResult(
                    outcome=ClaimOutcome.LOST_RACE_ALREADY_CLAIMED,
                    claim_key=key.canonical,
                    executor_id=self._executor_id,
                    operation_id=op_id,
                    claim_branch=self._claim_branch,
                    claim_path=claim_path,
                    existing_claim=reread.record,
                    claim_commit_sha=latest_head,
                    claim_blob_sha=reread.blob_sha,
                    detail=(
                        f"Lost atomic CAS race ({err}); task already claimed by "
                        f"'{reread.record.executor_id}' (op={reread.record.operation_id})."
                    ),
                    frozen=False,
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )

            self._journal.update_state(op_id, "CONFLICT")
            return ClaimAttemptResult(
                outcome=ClaimOutcome.CONFLICT_BRANCH_MOVED,
                claim_key=key.canonical,
                executor_id=self._executor_id,
                operation_id=op_id,
                claim_branch=self._claim_branch,
                claim_path=claim_path,
                existing_claim=None,
                claim_commit_sha=latest_head,
                detail=(
                    f"Atomic CAS conflict ({err}); branch moved to {latest_head} without "
                    "claiming this key; no automatic retry performed."
                ),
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
            # P0-02: ALL uncertain write/5xx/readback outcomes FREEZE immediately!
            self._journal.update_state(op_id, "UNKNOWN_FROZEN", last_error=str(err))
            return ClaimAttemptResult(
                outcome=ClaimOutcome.UNKNOWN_FROZEN,
                claim_key=key.canonical,
                executor_id=self._executor_id,
                operation_id=op_id,
                claim_branch=self._claim_branch,
                claim_path=claim_path,
                detail=(
                    f"Uncertain write outcome ({type(err).__name__}: {err}); claim frozen in "
                    f"UNKNOWN_FROZEN state with persisted operation_id='{op_id}'. "
                    "Explicit reconciliation required; auto_retry_allowed=False."
                ),
                frozen=True,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

    def reconcile_frozen_claim(self, operation_id: str) -> ClaimAttemptResult:
        """Observe remote state for any unresolved (`PENDING_BEFORE_SEND` / `UNKNOWN_FROZEN`) intent."""
        attempt = self._journal.get(operation_id)
        if attempt is None:
            raise ClaimError(
                f"No pre-request claim attempt found in journal for operation_id '{operation_id}'."
            )

        rec = self._adapter.reconcile_unknown_write(
            branch=attempt.claim_branch,
            path=attempt.claim_path,
            expected_branch_sha=attempt.expected_branch_sha,
            expected_content_sha256=attempt.payload_sha256,
            operation_id=attempt.operation_id,
        )

        if rec.outcome == "APPLIED_VERIFIED_BY_OP_ID":
            loaded = self.get_existing_claim(
                attempt.task_id, attempt.revision, ref=rec.remote_branch_sha
            )
            if loaded is None or loaded.record.operation_id != attempt.operation_id:
                raise ClaimRecordCorruptError(
                    f"Reconciled commit matched op_id '{attempt.operation_id}' but claim record is missing or mismatched."
                )
            self._journal.update_state(operation_id, "CLAIMED")
            return ClaimAttemptResult(
                outcome=ClaimOutcome.CLAIMED_VERIFIED_BY_OP_ID,
                claim_key=attempt.claim_key,
                executor_id=attempt.executor_id,
                operation_id=attempt.operation_id,
                claim_branch=attempt.claim_branch,
                claim_path=attempt.claim_path,
                claim_record=loaded.record,
                existing_claim=loaded.record,
                claim_commit_sha=rec.matched_commit_sha,
                claim_blob_sha=rec.remote_blob_sha,
                reconciliation=rec,
                detail="Verified own claim via exact standalone Operation-Id + parent + SHA-256.",
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        loaded = self.get_existing_claim(
            attempt.task_id, attempt.revision, ref=rec.remote_branch_sha
        )
        if (
            loaded is not None
            and loaded.record.operation_id != attempt.operation_id
            and rec.outcome != "UNKNOWN_AMBIGUOUS_OP_ID"
        ):
            self._journal.update_state(operation_id, "LOST_RACE")
            return ClaimAttemptResult(
                outcome=ClaimOutcome.LOST_RACE_ALREADY_CLAIMED,
                claim_key=attempt.claim_key,
                executor_id=attempt.executor_id,
                operation_id=attempt.operation_id,
                claim_branch=attempt.claim_branch,
                claim_path=attempt.claim_path,
                existing_claim=loaded.record,
                claim_commit_sha=rec.remote_branch_sha,
                claim_blob_sha=loaded.blob_sha,
                reconciliation=rec,
                detail=(
                    f"Remote claim belongs to executor '{loaded.record.executor_id}' "
                    f"(op={loaded.record.operation_id}); own claim not applied."
                ),
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        # Attribution cannot be proven -> explicitly transition/keep UNKNOWN_FROZEN
        if attempt.state == "PENDING_BEFORE_SEND":
            self._journal.update_state(
                operation_id,
                "UNKNOWN_FROZEN",
                last_error=f"Reconciliation inconclusive ({rec.outcome})",
            )
        return ClaimAttemptResult(
            outcome=ClaimOutcome.UNKNOWN_FROZEN,
            claim_key=attempt.claim_key,
            executor_id=attempt.executor_id,
            operation_id=attempt.operation_id,
            claim_branch=attempt.claim_branch,
            claim_path=attempt.claim_path,
            existing_claim=loaded.record if loaded else None,
            claim_commit_sha=rec.remote_branch_sha,
            claim_blob_sha=rec.remote_blob_sha,
            reconciliation=rec,
            detail=(
                f"Write attribution unproven (reconciliation={rec.outcome}); "
                "claim remains UNKNOWN_FROZEN with auto_retry_allowed=False."
            ),
            frozen=True,
            auto_retry_allowed=False,
            execution_triggered=False,
            formal_execution_authorized=False,
        )
