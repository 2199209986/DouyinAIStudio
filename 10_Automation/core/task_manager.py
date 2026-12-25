"""Isolated Task Manager: fixed-commit candidate discovery, schema validation, and version binding.

Implements DY-DEV-001-04 V1.0 Stage 4 task management layer:
- Candidate discovery EXCLUSIVELY uses fixed-commit Git Trees API (`list_directory_complete`),
  failing closed whenever `truncated=True` or `truncated` is missing.
- Strict namespace isolation between `FORMAL` (read-only `04_Production_Tasks/`) and
  `SIMULATED` (isolated sandbox prefixes under `11_Tests/`).
- Markdown dispatch files (`.md`) are discovered read-only and NEVER auto-authorized by
  filename, `PENDING` wording, or status text.
- Engineering JSON (`engineering-task.schema.json`) and Work JSON (`task.schema.json`)
  undergo strict Draft 2020-12 + FormatChecker validation and full binding of repository,
  task/work ID, revision, fixed commit SHA, Git blob SHA, content SHA-256, and scope.
- Stage 4 hard locks: `formal_authorized` is ALWAYS `False`; formal tasks are strictly
  read-only; claiming NEVER triggers execution; local roles, signatures, or provenance
  evidence NEVER grant formal execution authority.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence

from adapters.github_adapter import (
    PROTECTED_WRITE_PREFIXES,
    SHA40_PATTERN,
    GitHubAdapter,
    PathOutOfScopeError,
    ProvenanceVerificationResult,
    ScopeViolationError,
    normalize_repo_path,
)

from .safety import RuntimeSafetyConfig
from .schema_validator import (
    ProtocolSchemaValidator,
    ValidationResult,
    validate_engineering_task_id,
    validate_work_id,
)

STAGE_4_FORMAL_AUTO_CLAIM_HARD_DENY: bool = True
STAGE_4_FORMAL_EXECUTION_HARD_DENY: bool = True

FORMAL_TASK_DIR_PREFIX: str = "04_Production_Tasks"
DEFAULT_SIMULATED_TASK_PREFIXES: tuple[str, ...] = (
    "11_Tests/sandbox_tasks/",
    "11_Tests/sandbox_probes/",
)

CLAIMABLE_ENGINEERING_STATUSES: frozenset[str] = frozenset({"PENDING"})
CLAIMABLE_WORK_STATUSES: frozenset[str] = frozenset({"READY"})


class TaskManagerError(ValueError):
    """Base error for Stage 4 task manager violations."""


class TaskNamespaceViolationError(PermissionError):
    """Raised when formal and simulated task namespaces or directories are crossed."""


class TaskValidationError(TaskManagerError):
    """Raised when a task JSON fails syntax, Draft 2020-12 schema, or ID isolation checks."""


class TaskVersionConflictError(TaskManagerError):
    """Raised when task repo, commit SHA, blob SHA, SHA-256, task_id, or revision mismatches."""


class TaskAuthorizationError(PermissionError):
    """Raised when attempting to bypass formal authorization boundaries or use local trust flags."""


class TaskNamespace(str, Enum):
    FORMAL = "formal"
    SIMULATED = "simulated"


class CandidateTaskType(str, Enum):
    ENGINEERING_JSON = "engineering_json"
    WORK_JSON = "work_json"
    MARKDOWN_DISPATCH = "markdown_dispatch"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class TaskVersionBinding:
    """Immutable cryptographic & Git version anchor for a single discovered task file."""

    repo: str
    task_path: str
    task_commit_sha: str
    blob_sha: str
    content_sha256: str


@dataclass(frozen=True)
class BoundTaskCandidate:
    """Validated and version-bound task candidate record.

    Stage 4 invariants:
    - `formal_authorized` is ALWAYS False (remote execution hard-denied).
    - `isolated_claim_eligible` is True ONLY for schema-valid SIMULATED JSON tasks
      in claimable status; FORMAL tasks and Markdown dispatches are ALWAYS False.
    """

    namespace: TaskNamespace
    task_type: CandidateTaskType
    task_kind: str  # "engineering" | "work" | "markdown" | "unsupported"
    task_id: str | None
    revision: int | None
    status: str | None
    binding: TaskVersionBinding
    schema_valid: bool
    schema_errors: tuple[str, ...] = field(default_factory=tuple)
    provenance_evidence: ProvenanceVerificationResult | None = None
    formal_authorized: bool = False
    isolated_claim_eligible: bool = False
    denial_reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def claim_key(self) -> str | None:
        if self.task_id is None or self.revision is None:
            return None
        return f"{self.task_id}@r{self.revision}"


@dataclass(frozen=True)
class AuthoritativeVersionCheck:
    """Authoritative latest-revision check bound to a fixed commit SHA."""

    task_directory: str
    authority_commit_sha: str
    task_id: str
    candidate_revision: int
    latest_published_revision: int
    is_latest: bool
    matching_paths: tuple[str, ...]
    higher_revision_paths: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CandidateDiscoveryResult:
    """Complete fixed-commit discovery snapshot from Git Trees API."""

    repo: str
    namespace: TaskNamespace
    directory: str
    commit_sha: str
    tree_sha: str
    completeness_verified: bool
    candidates: tuple[BoundTaskCandidate, ...]
    rejected_files: tuple[tuple[str, str], ...] = field(default_factory=tuple)


class TaskManager:
    """Fixed-commit candidate discovery, schema validation, and authorization boundary manager."""

    def __init__(
        self,
        adapter: GitHubAdapter,
        validator: ProtocolSchemaValidator | None = None,
        *,
        safety_config: RuntimeSafetyConfig | None = None,
        simulated_task_prefixes: Sequence[str] = DEFAULT_SIMULATED_TASK_PREFIXES,
        trusted_provenance_logins: Sequence[str] = (),
    ) -> None:
        self._adapter = adapter
        self._validator = validator or ProtocolSchemaValidator()
        self._safety = safety_config or RuntimeSafetyConfig()
        self._trusted_logins = tuple(trusted_provenance_logins)

        # Ensure simulated prefixes NEVER overlap protected formal directories
        normalized_sim: list[str] = []
        for pref in simulated_task_prefixes:
            norm = normalize_repo_path(pref.rstrip("/")) + "/"
            if any(
                norm.startswith(p) or p.startswith(norm)
                for p in PROTECTED_WRITE_PREFIXES
            ):
                raise TaskNamespaceViolationError(
                    f"Simulated task prefix '{pref}' cannot overlap formal directory."
                )
            normalized_sim.append(norm)
        if not normalized_sim:
            raise TaskNamespaceViolationError(
                "At least one isolated simulated_task_prefixes entry is required."
            )
        self._simulated_prefixes = tuple(normalized_sim)

    @property
    def repo_full_name(self) -> str:
        return f"{self._adapter.policy.owner}/{self._adapter.policy.repo}"

    @staticmethod
    def reject_local_authorization_bypass(
        *,
        trusted: Any = None,
        actor_role: Any = None,
        signature_verified: Any = None,
        filename_hint: Any = None,
    ) -> None:
        """Explicitly refuse granting formal task authorization via local flags, roles, or filenames."""
        if any(v is not None for v in (trusted, actor_role, signature_verified, filename_hint)):
            raise TaskAuthorizationError(
                "Formal task authorization CANNOT be granted via local trusted flags, "
                "ActorRole enums, commit signature flags, filenames, or PENDING status."
            )

    def _assert_fixed_commit(self, commit_sha: str) -> str:
        if not isinstance(commit_sha, str) or not SHA40_PATTERN.fullmatch(commit_sha):
            raise TaskVersionConflictError(
                f"Candidate task operations require a fixed 40-hex commit SHA; got '{commit_sha}'."
            )
        return commit_sha

    def _assert_directory_namespace(
        self, directory: str, namespace: TaskNamespace
    ) -> str:
        if not isinstance(namespace, TaskNamespace):
            raise TaskNamespaceViolationError(
                f"Expected TaskNamespace enum, got {namespace!r}."
            )
        norm_dir = normalize_repo_path(directory.rstrip("/"))
        # Enforce adapter read-scope boundary first
        self._adapter.policy.assert_read_path(norm_dir)

        if namespace is TaskNamespace.FORMAL:
            if not (
                norm_dir == FORMAL_TASK_DIR_PREFIX
                or norm_dir.startswith(FORMAL_TASK_DIR_PREFIX + "/")
            ):
                raise TaskNamespaceViolationError(
                    f"FORMAL namespace may only scan '{FORMAL_TASK_DIR_PREFIX}', got '{norm_dir}'."
                )
        else:
            if norm_dir == FORMAL_TASK_DIR_PREFIX or norm_dir.startswith(
                FORMAL_TASK_DIR_PREFIX + "/"
            ):
                raise TaskNamespaceViolationError(
                    f"SIMULATED namespace is strictly forbidden from accessing formal path '{norm_dir}'."
                )
            dir_with_slash = norm_dir + "/"
            if not any(
                dir_with_slash.startswith(pref) or pref.startswith(dir_with_slash)
                for pref in self._simulated_prefixes
            ):
                raise TaskNamespaceViolationError(
                    f"SIMULATED directory '{norm_dir}' is outside isolated simulated_task_prefixes."
                )
        return norm_dir

    def assert_file_namespace(self, path: str, namespace: TaskNamespace) -> str:
        """Public namespace & path scope assertion for task files."""
        return self._assert_file_namespace(path, namespace)

    def _assert_file_namespace(self, path: str, namespace: TaskNamespace) -> str:
        if not isinstance(namespace, TaskNamespace):
            raise TaskNamespaceViolationError(
                f"Expected TaskNamespace enum, got {namespace!r}."
            )
        norm_path = normalize_repo_path(path)
        self._adapter.policy.assert_read_path(norm_path)

        if namespace is TaskNamespace.FORMAL:
            if not norm_path.startswith(FORMAL_TASK_DIR_PREFIX + "/"):
                raise TaskNamespaceViolationError(
                    f"FORMAL task file '{norm_path}' must reside under '{FORMAL_TASK_DIR_PREFIX}/'."
                )
        else:
            if norm_path.startswith(FORMAL_TASK_DIR_PREFIX + "/") or any(
                norm_path.startswith(p) for p in PROTECTED_WRITE_PREFIXES
            ):
                raise TaskNamespaceViolationError(
                    f"SIMULATED namespace cannot load formal file '{norm_path}'."
                )
            if not any(norm_path.startswith(pref) for pref in self._simulated_prefixes):
                raise TaskNamespaceViolationError(
                    f"SIMULATED task file '{norm_path}' is outside allowed isolated prefixes."
                )
        return norm_path

    def _collect_provenance_evidence(
        self, commit_sha: str
    ) -> ProvenanceVerificationResult | None:
        if not self._trusted_logins:
            return None
        # Always require_signature=True; Stage 3 guarantees remote_authorized=False
        return self._adapter.verify_commit_provenance(
            commit_sha=commit_sha,
            trusted_logins=self._trusted_logins,
            require_signature=True,
        )

    def _classify_and_validate_json(
        self, payload: Mapping[str, Any]
    ) -> tuple[CandidateTaskType, str, str | None, int | None, str | None, ValidationResult]:
        has_task_id = "task_id" in payload
        has_work_id = "work_id" in payload

        if has_task_id and has_work_id:
            return (
                CandidateTaskType.UNSUPPORTED,
                "unsupported",
                None,
                None,
                None,
                ValidationResult(
                    valid=False,
                    schema_name="namespace-conflict",
                    schema_version=None,
                    errors=(
                        "Payload contains both 'task_id' and 'work_id'; namespace conflation rejected.",
                    ),
                    business_authorized=False,
                ),
            )

        if has_task_id or payload.get("task_kind") == "engineering":
            res = self._validator.validate("engineering-task", payload)
            tid = payload.get("task_id") if isinstance(payload.get("task_id"), str) else None
            rev = payload.get("revision") if type(payload.get("revision")) is int else None
            st = payload.get("status") if isinstance(payload.get("status"), str) else None
            if res.valid and tid is not None:
                validate_engineering_task_id(tid)
            return CandidateTaskType.ENGINEERING_JSON, "engineering", tid, rev, st, res

        if has_work_id:
            res = self._validator.validate("task", payload)
            wid = payload.get("work_id") if isinstance(payload.get("work_id"), str) else None
            rev = payload.get("revision") if type(payload.get("revision")) is int else None
            st = payload.get("status") if isinstance(payload.get("status"), str) else None
            if res.valid and wid is not None:
                validate_work_id(wid)
            return CandidateTaskType.WORK_JSON, "work", wid, rev, st, res

        return (
            CandidateTaskType.UNSUPPORTED,
            "unsupported",
            None,
            None,
            None,
            ValidationResult(
                valid=False,
                schema_name="unknown-task-type",
                schema_version=None,
                errors=("JSON task missing recognizable 'task_id' or 'work_id' identifier.",),
                business_authorized=False,
            ),
        )

    def load_and_bind_task(
        self,
        path: str,
        *,
        commit_sha: str,
        namespace: TaskNamespace,
        expected_repo: str | None = None,
        expected_blob_sha: str | None = None,
        expected_content_sha256: str | None = None,
        expected_task_id: str | None = None,
        expected_revision: int | None = None,
        strict_schema: bool = True,
        provenance_evidence: ProvenanceVerificationResult | None = None,
    ) -> BoundTaskCandidate:
        """Load a single candidate file at a fixed commit SHA, validate schema, and bind versions."""
        fixed_commit = self._assert_fixed_commit(commit_sha)
        checked_path = self._assert_file_namespace(path, namespace)

        if expected_repo is not None and expected_repo != self.repo_full_name:
            raise TaskVersionConflictError(
                f"Repository binding mismatch: expected '{expected_repo}', adapter is bound to '{self.repo_full_name}'."
            )

        file_obj = self._adapter.get_file(checked_path, ref=fixed_commit)
        if expected_blob_sha is not None and file_obj.blob_sha != expected_blob_sha:
            raise TaskVersionConflictError(
                f"Blob SHA mismatch for '{checked_path}'@{fixed_commit[:8]}: "
                f"expected {expected_blob_sha}, got {file_obj.blob_sha}."
            )
        if (
            expected_content_sha256 is not None
            and file_obj.content_sha256 != expected_content_sha256
        ):
            raise TaskVersionConflictError(
                f"Content SHA-256 mismatch for '{checked_path}'@{fixed_commit[:8]}: "
                f"expected {expected_content_sha256}, got {file_obj.content_sha256}."
            )

        binding = TaskVersionBinding(
            repo=self.repo_full_name,
            task_path=checked_path,
            task_commit_sha=fixed_commit,
            blob_sha=file_obj.blob_sha,
            content_sha256=file_obj.content_sha256,
        )
        prov = (
            provenance_evidence
            if provenance_evidence is not None
            else self._collect_provenance_evidence(fixed_commit)
        )

        lower_name = checked_path.lower()
        if lower_name.endswith(".md"):
            denials = [
                "Markdown dispatch files are read-only and CANNOT be auto-authorized by filename or text.",
                "Stage 4 formal execution authorization is hard-denied.",
            ]
            if prov is not None and not prov.signature_verified:
                denials.append(
                    f"Commit {fixed_commit[:8]} signature is not verified ({prov.signature_reason})."
                )
            return BoundTaskCandidate(
                namespace=namespace,
                task_type=CandidateTaskType.MARKDOWN_DISPATCH,
                task_kind="markdown",
                task_id=None,
                revision=None,
                status=None,
                binding=binding,
                schema_valid=False,
                schema_errors=(),
                provenance_evidence=prov,
                formal_authorized=False,
                isolated_claim_eligible=False,
                denial_reasons=tuple(denials),
            )

        if not lower_name.endswith(".json"):
            if strict_schema:
                raise TaskValidationError(
                    f"Unsupported task file extension for '{checked_path}'; expected '.json'."
                )
            return BoundTaskCandidate(
                namespace=namespace,
                task_type=CandidateTaskType.UNSUPPORTED,
                task_kind="unsupported",
                task_id=None,
                revision=None,
                status=None,
                binding=binding,
                schema_valid=False,
                schema_errors=(f"Unsupported file extension: '{checked_path}'.",),
                provenance_evidence=prov,
                formal_authorized=False,
                isolated_claim_eligible=False,
                denial_reasons=("Unsupported candidate file type.",),
            )

        try:
            parsed = json.loads(file_obj.text)
        except Exception as err:
            if strict_schema:
                raise TaskValidationError(
                    f"Malformed JSON in '{checked_path}': {err}"
                ) from err
            return BoundTaskCandidate(
                namespace=namespace,
                task_type=CandidateTaskType.UNSUPPORTED,
                task_kind="unsupported",
                task_id=None,
                revision=None,
                status=None,
                binding=binding,
                schema_valid=False,
                schema_errors=(f"Malformed JSON: {err}",),
                provenance_evidence=prov,
                formal_authorized=False,
                isolated_claim_eligible=False,
                denial_reasons=("Malformed JSON payload rejected.",),
            )

        if not isinstance(parsed, Mapping):
            if strict_schema:
                raise TaskValidationError(
                    f"Task JSON '{checked_path}' must be a JSON object."
                )
            return BoundTaskCandidate(
                namespace=namespace,
                task_type=CandidateTaskType.UNSUPPORTED,
                task_kind="unsupported",
                task_id=None,
                revision=None,
                status=None,
                binding=binding,
                schema_valid=False,
                schema_errors=("Top-level JSON value must be an object.",),
                provenance_evidence=prov,
                formal_authorized=False,
                isolated_claim_eligible=False,
                denial_reasons=("Non-object JSON payload rejected.",),
            )

        task_type, task_kind, task_id, revision, status, val_res = (
            self._classify_and_validate_json(parsed)
        )
        if not val_res.valid:
            if strict_schema:
                raise TaskValidationError(
                    f"Schema validation failed for '{checked_path}': {'; '.join(val_res.errors)}"
                )
            return BoundTaskCandidate(
                namespace=namespace,
                task_type=task_type,
                task_kind=task_kind,
                task_id=task_id,
                revision=revision,
                status=status,
                binding=binding,
                schema_valid=False,
                schema_errors=val_res.errors,
                provenance_evidence=prov,
                formal_authorized=False,
                isolated_claim_eligible=False,
                denial_reasons=("Schema validation failed.",),
            )

        if expected_task_id is not None and task_id != expected_task_id:
            raise TaskVersionConflictError(
                f"Task ID mismatch for '{checked_path}': expected '{expected_task_id}', got '{task_id}'."
            )
        if expected_revision is not None and revision != expected_revision:
            raise TaskVersionConflictError(
                f"Task revision mismatch for '{checked_path}': expected {expected_revision}, got {revision}."
            )

        denials: list[str] = []
        if STAGE_4_FORMAL_EXECUTION_HARD_DENY:
            denials.append(
                "Formal execution authorization is hard-denied in Stage 4 (read-only/isolated prototype)."
            )
        if prov is not None and not prov.signature_verified:
            denials.append(
                f"Commit {fixed_commit[:8]} is not cryptographically verified by GitHub ({prov.signature_reason})."
            )

        status_claimable = (
            (task_type is CandidateTaskType.ENGINEERING_JSON and status in CLAIMABLE_ENGINEERING_STATUSES)
            or (task_type is CandidateTaskType.WORK_JSON and status in CLAIMABLE_WORK_STATUSES)
        )
        if not status_claimable:
            denials.append(f"Task status '{status}' is not in claimable initial status.")

        if namespace is TaskNamespace.FORMAL:
            denials.append(
                "FORMAL namespace tasks are strictly read-only in Stage 4; formal auto-claim is forbidden."
            )
            isolated_eligible = False
        else:
            isolated_eligible = bool(val_res.valid and status_claimable)

        return BoundTaskCandidate(
            namespace=namespace,
            task_type=task_type,
            task_kind=task_kind,
            task_id=task_id,
            revision=revision,
            status=status,
            binding=binding,
            schema_valid=True,
            schema_errors=(),
            provenance_evidence=prov,
            formal_authorized=False,
            isolated_claim_eligible=isolated_eligible,
            denial_reasons=tuple(denials),
        )

    def discover_candidates(
        self,
        directory: str,
        *,
        commit_sha: str,
        namespace: TaskNamespace,
    ) -> CandidateDiscoveryResult:
        """Scan a task directory at a fixed commit SHA using Git Trees complete listing ONLY.

        Guarantees:
        - Uses `adapter.list_directory_complete(directory, ref=commit_sha)` exclusively.
        - Fails closed (`GitHubIncompleteListingError`) if tree is truncated or missing flag.
        - Never grants formal execution authorization; invalid JSON files are recorded under
          `rejected_files` and excluded from `isolated_claim_eligible`.
        """
        fixed_commit = self._assert_fixed_commit(commit_sha)
        checked_dir = self._assert_directory_namespace(directory, namespace)

        tree_listing = self._adapter.list_directory_complete(
            checked_dir, ref=fixed_commit
        )
        # Share a single commit provenance evidence lookup across the fixed commit snapshot
        prov_evidence = self._collect_provenance_evidence(fixed_commit)

        candidates: list[BoundTaskCandidate] = []
        rejected: list[tuple[str, str]] = []

        for entry in tree_listing.entries:
            if entry.entry_type != "file":
                continue
            # Ensure every tree entry stays strictly inside the target directory
            if not entry.path.startswith(checked_dir + "/"):
                rejected.append((entry.path, "Cross-directory entry rejected."))
                continue
            try:
                bound = self.load_and_bind_task(
                    entry.path,
                    commit_sha=fixed_commit,
                    namespace=namespace,
                    expected_blob_sha=entry.blob_sha,
                    strict_schema=False,
                    provenance_evidence=prov_evidence,
                )
            except (
                TaskManagerError,
                TaskNamespaceViolationError,
                PathOutOfScopeError,
                ScopeViolationError,
            ) as err:
                rejected.append((entry.path, str(err)))
                continue

            if not bound.schema_valid and bound.task_type is not CandidateTaskType.MARKDOWN_DISPATCH:
                rejected.append(
                    (
                        entry.path,
                        "; ".join(bound.schema_errors) or "Candidate rejected.",
                    )
                )
            candidates.append(bound)

        return CandidateDiscoveryResult(
            repo=self.repo_full_name,
            namespace=namespace,
            directory=checked_dir,
            commit_sha=fixed_commit,
            tree_sha=tree_listing.tree_sha,
            completeness_verified=tree_listing.completeness_verified,
            candidates=tuple(candidates),
            rejected_files=tuple(rejected),
        )

    def verify_authoritative_task_version(
        self,
        *,
        task_directory: str,
        authority_commit_sha: str,
        candidate: BoundTaskCandidate,
    ) -> AuthoritativeVersionCheck:
        """P1-03: Authoritatively determine latest published revision at a fixed CAS commit.

        Fail-closed guarantees:
        - Scans `task_directory` exclusively via fixed-commit Git Trees (`discover_candidates`)
          at `authority_commit_sha` (which is bound to the exact GraphQL `expectedHeadOid`).
        - If ANY `.json` file in `task_directory` is corrupt/invalid (so a newer revision
          cannot be ruled out), fails closed with `TaskVersionConflictError`.
        - If multiple files declare the same `(task_id, revision)` with differing content
          (`content_sha256` or `blob_sha`), fails closed with `TaskVersionConflictError`.
        - If the candidate's file at `authority_commit_sha` is missing or drifted from the
          re-verified candidate content, fails closed with `TaskVersionConflictError`.
        - Detects published-but-unclaimed higher revisions (`rev > candidate.revision`).
        """
        if candidate.namespace is not TaskNamespace.SIMULATED:
            raise TaskNamespaceViolationError(
                "Authoritative isolated claim version checks apply only to SIMULATED namespace."
            )
        if candidate.task_id is None or candidate.revision is None:
            raise TaskVersionConflictError("Candidate missing task_id or revision.")

        fixed_authority = self._assert_fixed_commit(authority_commit_sha)
        checked_dir = self._assert_directory_namespace(
            task_directory, TaskNamespace.SIMULATED
        )
        if not candidate.binding.task_path.startswith(checked_dir + "/"):
            raise TaskNamespaceViolationError(
                f"Candidate path '{candidate.binding.task_path}' is outside authoritative "
                f"task directory '{checked_dir}/'."
            )

        try:
            disc = self.discover_candidates(
                checked_dir,
                commit_sha=fixed_authority,
                namespace=TaskNamespace.SIMULATED,
            )
        except Exception as err:
            raise TaskVersionConflictError(
                f"Unable to verify authoritative latest revision in '{checked_dir}'@"
                f"{fixed_authority[:8]}: {err}"
            ) from err

        # Fail closed if any JSON task file in the authoritative directory failed validation
        rejected_json = [
            (p, reason)
            for p, reason in disc.rejected_files
            if p.lower().endswith(".json")
        ]
        if rejected_json:
            detail = "; ".join(f"{p}: {r}" for p, r in rejected_json)
            raise TaskVersionConflictError(
                f"Cannot confirm authoritative latest revision in '{checked_dir}'@"
                f"{fixed_authority[:8]} due to invalid/unverifiable JSON task file(s): {detail}"
            )

        same_id_candidates = [
            c
            for c in disc.candidates
            if c.schema_valid
            and c.task_id == candidate.task_id
            and c.revision is not None
        ]
        if not same_id_candidates:
            raise TaskVersionConflictError(
                f"Task '{candidate.task_id}' not found in authoritative directory "
                f"'{checked_dir}'@{fixed_authority[:8]}."
            )

        # Check duplicate (task_id, revision) with differing content across the directory
        same_key_candidates = [
            c for c in same_id_candidates if c.revision == candidate.revision
        ]
        if not same_key_candidates:
            raise TaskVersionConflictError(
                f"Candidate '{candidate.task_id}@r{candidate.revision}' is absent from "
                f"authoritative snapshot '{checked_dir}'@{fixed_authority[:8]}."
            )

        distinct_hashes = {
            (c.binding.blob_sha, c.binding.content_sha256) for c in same_key_candidates
        }
        if len(distinct_hashes) > 1:
            paths = ", ".join(c.binding.task_path for c in same_key_candidates)
            raise TaskVersionConflictError(
                f"Conflicting content detected for identical key '{candidate.task_id}@r{candidate.revision}' "
                f"in authoritative directory ({paths})."
            )

        # Ensure candidate's exact bound path and content match the authoritative snapshot
        matched_exact_path = [
            c
            for c in same_key_candidates
            if c.binding.task_path == candidate.binding.task_path
        ]
        if not matched_exact_path:
            raise TaskVersionConflictError(
                f"Candidate file '{candidate.binding.task_path}' not present at authoritative "
                f"commit {fixed_authority[:8]}."
            )
        auth_cand = matched_exact_path[0]
        if (
            auth_cand.binding.blob_sha != candidate.binding.blob_sha
            or auth_cand.binding.content_sha256 != candidate.binding.content_sha256
        ):
            raise TaskVersionConflictError(
                f"Task content drifted for '{candidate.binding.task_path}' between candidate commit "
                f"{candidate.binding.task_commit_sha[:8]} and authoritative commit {fixed_authority[:8]}."
            )

        # Check all revisions for this task_id (even unclaimed higher revisions!)
        latest_rev = max(int(c.revision) for c in same_id_candidates if c.revision is not None)
        higher_paths = tuple(
            c.binding.task_path
            for c in same_id_candidates
            if c.revision is not None and c.revision > candidate.revision
        )

        return AuthoritativeVersionCheck(
            task_directory=checked_dir,
            authority_commit_sha=fixed_authority,
            task_id=candidate.task_id,
            candidate_revision=candidate.revision,
            latest_published_revision=latest_rev,
            is_latest=(candidate.revision >= latest_rev),
            matching_paths=tuple(c.binding.task_path for c in same_key_candidates),
            higher_revision_paths=higher_paths,
        )
