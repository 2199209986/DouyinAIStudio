"""Isolated Unique Task Claim Manager using GraphQL atomic expectedHeadOid CAS.

Implements DY-DEV-001-04 V1.0 Stage 4 isolated claiming prototype:
- Unique claim key: `(task_id, revision)` stored deterministically under an isolated
  test directory on an isolated test branch (NEVER `main` or formal directories).
- Strictly refuses claiming `TaskNamespace.FORMAL` tasks, Markdown dispatches,
  invalid-schema tasks, or tasks with stale/obsolete revisions.
- Persists `PendingClaimIntent` with pre-generated `operation_id` BEFORE dispatching
  any GraphQL `createCommitOnBranch` mutation.
- Enforces create-only atomic CAS (`expectedHeadOid` + `expected_file_sha=None`):
  - Never overwrites an existing claim.
  - On concurrent race (`GitHubConflictError`), re-reads remote branch HEAD and existing
    claim record to report exact winner without blind retry.
  - On timeout/network failure (`GitHubTimeoutError`/`GitHubNetworkError`), FREEZES the
    claim key in `UNKNOWN_FROZEN` state (`auto_retry_allowed=False`) until explicitly
    reconciled via exact standalone-line `Operation-Id` + parent commit + content SHA-256.
- Supports restart recovery: a freshly initialized `IsolatedClaimManager` reads existing
  claim records from the isolated test branch via fixed-commit Git Trees API.

Stage 4 hard stop-gate:
- NO lease renewal, NO lease expiry takeover, NO Python Worker, NO scheduler,
  NO GPT/Antigravity auto-wakeup, NO formal auto-claim/execution, NO Douyin publishing.
- `execution_triggered` is ALWAYS `False` and `formal_execution_authorized` is ALWAYS `False`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from adapters.github_adapter import (
    OPERATION_ID_PATTERN,
    SHA40_PATTERN,
    GitHubAdapter,
    GitHubConflictError,
    GitHubNetworkError,
    GitHubNotFoundError,
    GitHubTimeoutError,
    PendingWriteIntent,
    UnknownWriteReconciliation,
    compute_sha256,
    generate_operation_id,
    normalize_repo_path,
)

from .safety import RuntimeSafetyConfig
from .task_manager import (
    BoundTaskCandidate,
    CandidateTaskType,
    TaskManager,
    TaskNamespace,
    TaskVersionConflictError,
)

STAGE_4_ISOLATED_CLAIM_ONLY: bool = True
EXECUTOR_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
CLAIM_FILENAME_SUFFIX = ".claim.json"


class ClaimError(ValueError):
    """Base error for Stage 4 unique claiming errors."""


class ClaimAuthorizationError(PermissionError):
    """Raised when attempting to claim a formal, invalid, or unauthorized task."""


class ClaimFrozenError(RuntimeError):
    """Raised when attempting to re-claim a key currently frozen in UNKNOWN state."""


class ClaimRecordCorruptError(ClaimError):
    """Raised when a remote claim JSON fails strict structural validation."""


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
    """Immutable isolated claim record persisted to the isolated test branch."""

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
    def from_json_bytes(cls, raw_bytes: bytes) -> "ClaimRecord":
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception as err:
            raise ClaimRecordCorruptError(f"Invalid claim JSON: {err}") from err
        if not isinstance(data, Mapping):
            raise ClaimRecordCorruptError("Claim JSON must be an object.")

        required_fields = (
            "schema_version",
            "namespace",
            "claim_key",
            "repo",
            "task_id",
            "task_kind",
            "revision",
            "task_path",
            "task_commit_sha",
            "task_blob_sha",
            "task_content_sha256",
            "executor_id",
            "operation_id",
            "claimed_at",
            "claim_status",
            "formal_execution_authorized",
        )
        missing = [k for k in required_fields if k not in data]
        if missing:
            raise ClaimRecordCorruptError(f"Claim record missing field(s): {missing}")
        if data["schema_version"] != "1.0":
            raise ClaimRecordCorruptError(
                f"Unsupported claim schema_version: {data['schema_version']!r}"
            )
        if data["namespace"] != TaskNamespace.SIMULATED.value:
            raise ClaimRecordCorruptError(
                f"Claim record namespace must be 'simulated', got {data['namespace']!r}"
            )
        if type(data["revision"]) is not int or data["revision"] < 1:
            raise ClaimRecordCorruptError("Claim record revision must be a positive int.")
        if data["formal_execution_authorized"] is not False:
            raise ClaimRecordCorruptError(
                "Claim record formal_execution_authorized MUST be false in Stage 4."
            )
        if not SHA40_PATTERN.fullmatch(str(data["task_commit_sha"])):
            raise ClaimRecordCorruptError("Invalid task_commit_sha in claim record.")
        if not SHA40_PATTERN.fullmatch(str(data["task_blob_sha"])):
            raise ClaimRecordCorruptError("Invalid task_blob_sha in claim record.")
        if not OPERATION_ID_PATTERN.fullmatch(str(data["operation_id"])):
            raise ClaimRecordCorruptError("Invalid operation_id in claim record.")
        expected_key = ClaimKey(str(data["task_id"]), int(data["revision"])).canonical
        if data["claim_key"] != expected_key:
            raise ClaimRecordCorruptError(
                f"claim_key mismatch: expected '{expected_key}', got '{data['claim_key']}'."
            )

        return cls(
            schema_version=str(data["schema_version"]),
            namespace=str(data["namespace"]),
            claim_key=str(data["claim_key"]),
            repo=str(data["repo"]),
            task_id=str(data["task_id"]),
            task_kind=str(data["task_kind"]),
            revision=int(data["revision"]),
            task_path=str(data["task_path"]),
            task_commit_sha=str(data["task_commit_sha"]),
            task_blob_sha=str(data["task_blob_sha"]),
            task_content_sha256=str(data["task_content_sha256"]),
            executor_id=str(data["executor_id"]),
            operation_id=str(data["operation_id"]),
            claimed_at=str(data["claimed_at"]),
            claim_status=str(data["claim_status"]),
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


class ClaimAttemptJournal:
    """Pre-request operation journal (in-memory, with optional isolated JSON file backing)."""

    def __init__(self, journal_path: Path | str | None = None) -> None:
        self._journal_path = Path(journal_path) if journal_path is not None else None
        self._attempts: dict[str, PendingClaimAttempt] = {}
        if self._journal_path is not None and self._journal_path.is_file():
            self._load()

    def _load(self) -> None:
        assert self._journal_path is not None
        raw = json.loads(self._journal_path.read_text(encoding="utf-8"))
        for op_id, item in raw.items():
            self._attempts[op_id] = PendingClaimAttempt(**item)

    def _flush(self) -> None:
        if self._journal_path is None:
            return
        self._journal_path.parent.mkdir(parents=True, exist_ok=True)
        serializable = {
            op_id: {
                "operation_id": a.operation_id,
                "claim_key": a.claim_key,
                "task_id": a.task_id,
                "revision": a.revision,
                "executor_id": a.executor_id,
                "claim_branch": a.claim_branch,
                "claim_path": a.claim_path,
                "expected_branch_sha": a.expected_branch_sha,
                "payload_sha256": a.payload_sha256,
                "created_at": a.created_at,
                "state": a.state,
            }
            for op_id, a in self._attempts.items()
        }
        self._journal_path.write_text(
            json.dumps(serializable, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def record(self, attempt: PendingClaimAttempt) -> None:
        self._attempts[attempt.operation_id] = attempt
        self._flush()

    def update_state(self, operation_id: str, new_state: str) -> PendingClaimAttempt:
        cur = self._attempts[operation_id]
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
        )
        self._attempts[operation_id] = updated
        self._flush()
        return updated

    def get(self, operation_id: str) -> PendingClaimAttempt | None:
        return self._attempts.get(operation_id)

    def has_frozen_attempt(self, claim_key: str) -> PendingClaimAttempt | None:
        for attempt in self._attempts.values():
            if attempt.claim_key == claim_key and attempt.state == "UNKNOWN_FROZEN":
                return attempt
        return None

    def all_attempts(self) -> tuple[PendingClaimAttempt, ...]:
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
        safety_config: RuntimeSafetyConfig | None = None,
        journal: ClaimAttemptJournal | None = None,
    ) -> None:
        if not isinstance(executor_id, str) or not EXECUTOR_ID_PATTERN.fullmatch(
            executor_id
        ):
            raise ClaimError(
                f"Invalid executor_id '{executor_id}'; must match {EXECUTOR_ID_PATTERN.pattern}."
            )
        norm_dir = normalize_repo_path(claim_directory.rstrip("/"))
        # Validate target branch and directory against adapter hard write scope immediately
        adapter.policy.assert_write_target(
            claim_branch, f"{norm_dir}/__scope_probe__{CLAIM_FILENAME_SUFFIX}"
        )

        self._adapter = adapter
        self._claim_branch = claim_branch
        self._claim_directory = norm_dir
        self._executor_id = executor_id
        self._safety = safety_config or RuntimeSafetyConfig()
        self._journal = journal if journal is not None else ClaimAttemptJournal()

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

    def _validate_candidate_claimable(self, candidate: BoundTaskCandidate) -> ClaimKey:
        if candidate.namespace is not TaskNamespace.SIMULATED:
            raise ClaimAuthorizationError(
                "Formal tasks are strictly read-only in Stage 4; formal claiming is forbidden."
            )
        if candidate.formal_authorized:
            raise ClaimAuthorizationError(
                "Invalid candidate: formal_authorized cannot be True in Stage 4."
            )
        if candidate.task_type not in (
            CandidateTaskType.ENGINEERING_JSON,
            CandidateTaskType.WORK_JSON,
        ):
            raise ClaimAuthorizationError(
                f"Candidate type '{candidate.task_type.value}' is not eligible for isolated claiming."
            )
        if not candidate.schema_valid or not candidate.isolated_claim_eligible:
            raise ClaimAuthorizationError(
                f"Candidate '{candidate.binding.task_path}' failed schema or eligibility checks: "
                f"{'; '.join(candidate.denial_reasons or candidate.schema_errors)}"
            )
        expected_repo = f"{self._adapter.policy.owner}/{self._adapter.policy.repo}"
        if candidate.binding.repo != expected_repo:
            raise TaskVersionConflictError(
                f"Candidate repo '{candidate.binding.repo}' does not match adapter repo '{expected_repo}'."
            )
        if candidate.task_id is None or candidate.revision is None:
            raise ClaimError("Claimable candidate missing task_id or revision.")
        return ClaimKey(candidate.task_id, candidate.revision)

    def get_existing_claim(
        self,
        task_id: str,
        revision: int,
        *,
        ref: str | None = None,
    ) -> RecoveredClaim | None:
        """Read a single persisted claim record from the isolated claim branch (restart-safe)."""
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
        record = ClaimRecord.from_json_bytes(file_obj.content_bytes)
        if record.task_id != task_id or record.revision != revision:
            raise ClaimRecordCorruptError(
                f"Claim file '{path}' contains mismatched key ({record.task_id}, rev {record.revision})."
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
        """Recover all existing claim records in `claim_directory` using fixed-commit Git Trees API.

        Safe to call on a freshly instantiated manager after process restart.
        Returns empty tuple if `claim_directory` has not been created on the isolated branch yet.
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
        for entry in tree_listing.entries:
            if entry.entry_type != "file" or not entry.name.endswith(
                CLAIM_FILENAME_SUFFIX
            ):
                continue
            file_obj = self._adapter.get_file(entry.path, ref=resolved_commit)
            if file_obj.blob_sha != entry.blob_sha:
                raise TaskVersionConflictError(
                    f"Blob SHA drift on claim file '{entry.path}'@{resolved_commit[:8]}."
                )
            record = ClaimRecord.from_json_bytes(file_obj.content_bytes)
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
        verify_task_snapshot: bool = True,
        task_manager: TaskManager | None = None,
    ) -> ClaimAttemptResult:
        """Atomically claim a unique `(task_id, revision)` on the isolated test branch.

        Guarantees:
        - Strictly rejects formal tasks, invalid schemas, frozen keys, stale revisions,
          and task version drift.
        - Persists `operation_id` into `ClaimAttemptJournal` BEFORE sending GraphQL CAS.
        - Never overwrites an existing claim (`expected_file_sha=None`).
        - Re-reads remote state on `GitHubConflictError`; freezes on timeout/network errors.
        - Never triggers execution (`execution_triggered=False`).
        """
        key = self._validate_candidate_claimable(candidate)
        claim_path = self.claim_path_for(key)

        frozen_attempt = self._journal.has_frozen_attempt(key.canonical)
        if frozen_attempt is not None:
            raise ClaimFrozenError(
                f"Claim key '{key.canonical}' is frozen in UNKNOWN state "
                f"(operation_id='{frozen_attempt.operation_id}'); reconcile before any new action."
            )

        if known_latest_revision is not None and candidate.revision < known_latest_revision:
            return ClaimAttemptResult(
                outcome=ClaimOutcome.STALE_REVISION_REJECTED,
                claim_key=key.canonical,
                executor_id=self._executor_id,
                operation_id=None,
                claim_branch=self._claim_branch,
                claim_path=claim_path,
                detail=(
                    f"Refusing obsolete revision {candidate.revision}; "
                    f"known latest revision is {known_latest_revision}."
                ),
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        # Re-verify bound task snapshot (blob SHA + content SHA-256 at fixed task commit)
        if verify_task_snapshot:
            if task_manager is not None:
                task_manager.load_and_bind_task(
                    candidate.binding.task_path,
                    commit_sha=candidate.binding.task_commit_sha,
                    namespace=candidate.namespace,
                    expected_repo=candidate.binding.repo,
                    expected_blob_sha=candidate.binding.blob_sha,
                    expected_content_sha256=candidate.binding.content_sha256,
                    expected_task_id=candidate.task_id,
                    expected_revision=candidate.revision,
                    strict_schema=True,
                )
            else:
                snap = self._adapter.get_file(
                    candidate.binding.task_path, ref=candidate.binding.task_commit_sha
                )
                if (
                    snap.blob_sha != candidate.binding.blob_sha
                    or snap.content_sha256 != candidate.binding.content_sha256
                ):
                    raise TaskVersionConflictError(
                        f"Task snapshot mismatch for '{candidate.binding.task_path}'@"
                        f"{candidate.binding.task_commit_sha[:8]}."
                    )

        # Resolve expected_branch_sha (caller snapshot or live branch HEAD)
        if observed_branch_sha is not None:
            if not SHA40_PATTERN.fullmatch(observed_branch_sha):
                raise TaskVersionConflictError(
                    f"observed_branch_sha must be a 40-hex commit SHA; got '{observed_branch_sha}'."
                )
            expected_branch_sha = observed_branch_sha
        else:
            expected_branch_sha = self._adapter.get_ref(self._claim_branch).commit_sha

        # Inspect existing claims at `expected_branch_sha` (duplicate & higher-revision checks)
        existing_claims = self.recover_all_claims(ref=expected_branch_sha)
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
                return ClaimAttemptResult(
                    outcome=ClaimOutcome.STALE_REVISION_REJECTED,
                    claim_key=key.canonical,
                    executor_id=self._executor_id,
                    operation_id=None,
                    claim_branch=self._claim_branch,
                    claim_path=claim_path,
                    existing_claim=rec.record,
                    detail=(
                        f"Refusing obsolete revision {key.revision}; higher revision "
                        f"{rec.record.revision} is already claimed by '{rec.record.executor_id}'."
                    ),
                    auto_retry_allowed=False,
                    execution_triggered=False,
                    formal_execution_authorized=False,
                )

        # Generate and persist operation_id BEFORE sending any network mutation
        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise ClaimError(f"Invalid operation_id format: '{op_id}'.")

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        claim_record = ClaimRecord(
            schema_version="1.0",
            namespace=TaskNamespace.SIMULATED.value,
            claim_key=key.canonical,
            repo=candidate.binding.repo,
            task_id=key.task_id,
            task_kind=candidate.task_kind,
            revision=key.revision,
            task_path=candidate.binding.task_path,
            task_commit_sha=candidate.binding.task_commit_sha,
            task_blob_sha=candidate.binding.blob_sha,
            task_content_sha256=candidate.binding.content_sha256,
            executor_id=self._executor_id,
            operation_id=op_id,
            claimed_at=now_iso,
            claim_status="CLAIMED_ISOLATED_PROTOTYPE",
            formal_execution_authorized=False,
        )
        payload_bytes = claim_record.to_json_bytes()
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
        self._journal.record(pending)

        def _persist_before_send(_intent: PendingWriteIntent) -> None:
            # Already durably recorded before calling adapter; keep hook explicit
            self._journal.record(pending)

        try:
            write_res = self._adapter.controlled_write_file(
                branch=self._claim_branch,
                path=claim_path,
                content_bytes=payload_bytes,
                commit_message=f"claim(isolated): {key.canonical} by {self._executor_id}",
                expected_branch_sha=expected_branch_sha,
                expected_file_sha=None,  # Create-only: NEVER overwrite existing claim
                operation_id=op_id,
                on_before_send=_persist_before_send,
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
            # Concurrent race or branch moved -> re-read remote state, NEVER overwrite
            latest_head = self._adapter.get_ref(self._claim_branch).commit_sha
            reread = self.get_existing_claim(
                key.task_id, key.revision, ref=latest_head
            )
            if reread is not None:
                if reread.record.operation_id == op_id:
                    rec = self._adapter.reconcile_unknown_write(
                        branch=self._claim_branch,
                        path=claim_path,
                        expected_branch_sha=expected_branch_sha,
                        expected_content_sha256=payload_sha256,
                        operation_id=op_id,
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
        except (GitHubTimeoutError, GitHubNetworkError) as err:
            # Unknown remote outcome -> FREEZE immediately, NEVER blindly retry
            self._journal.update_state(op_id, "UNKNOWN_FROZEN")
            return ClaimAttemptResult(
                outcome=ClaimOutcome.UNKNOWN_FROZEN,
                claim_key=key.canonical,
                executor_id=self._executor_id,
                operation_id=op_id,
                claim_branch=self._claim_branch,
                claim_path=claim_path,
                detail=(
                    f"Network/timeout error ({err}); claim frozen in UNKNOWN state with "
                    f"persisted operation_id='{op_id}'. Manual/explicit reconciliation required."
                ),
                frozen=True,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

    def reconcile_frozen_claim(self, operation_id: str) -> ClaimAttemptResult:
        """Observe remote state for a previously frozen claim attempt without blind retries."""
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
            self._journal.update_state(operation_id, "CLAIMED")
            return ClaimAttemptResult(
                outcome=ClaimOutcome.CLAIMED_VERIFIED_BY_OP_ID,
                claim_key=attempt.claim_key,
                executor_id=attempt.executor_id,
                operation_id=attempt.operation_id,
                claim_branch=attempt.claim_branch,
                claim_path=attempt.claim_path,
                claim_record=loaded.record if loaded else None,
                existing_claim=loaded.record if loaded else None,
                claim_commit_sha=rec.matched_commit_sha,
                claim_blob_sha=rec.remote_blob_sha,
                reconciliation=rec,
                detail="Verified own claim via exact standalone Operation-Id + parent + SHA-256.",
                frozen=False,
                auto_retry_allowed=False,
                execution_triggered=False,
                formal_execution_authorized=False,
            )

        # If remote claim exists and clearly belongs to another executor, report lost race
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

        # Attribution cannot be proven -> remain UNKNOWN_FROZEN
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
