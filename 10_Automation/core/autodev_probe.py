"""Stage 7 Isolated Antigravity Auto-Dev Minimum Feasibility Probe (DY-DEV-001-07 V1.0).

STRICT SCOPE & STOP-GATE BOUNDARIES:
- This module is ONLY a minimal isolated feasibility probe harness for Stage 7
  (`DY-DEV-001-07 V1.0`) operating exclusively on the isolated branch
  `test/dy-auto-001-03-probe` and isolated prefix
  `11_Tests/sandbox_probes/dy_dev_001_07_autodev/`.
- It is NOT a full Python Worker, NOT a formal task scheduler, NOT a formal remote
  execution engine, NOT wired to Stage 6's unhardened `review_bridge.py`, and NEVER
  merges PRs, writes `main`, touches official game/video assets, or publishes to Douyin.
- All four `RuntimeSafetyConfig` switches remain strictly `False`, formal remote
  authorization remains hard-denied, and manual/simulated invocations are explicitly
  tagged and NEVER allowed to masquerade as unattended native Automation runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Protocol

from adapters.github_adapter import (
    OPERATION_ID_PATTERN,
    SHA40_PATTERN,
    GhCliApiTransport,
    GitHubAdapter,
    GitHubAuthenticationError,
    GitHubConflictError,
    GitHubNetworkError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubReadbackMismatchError,
    GitHubServerError,
    GitHubTimeoutError,
    UrllibHttpTransport,
    compute_sha256,
    generate_operation_id,
    normalize_repo_path,
    sanitize_secrets,
)

from .safety import RuntimeSafetyConfig
from .task_manager import (
    BoundTaskCandidate,
    TaskManager,
    TaskNamespace,
    TaskNamespaceViolationError,
    TaskVersionConflictError,
)

STAGE_7_ISOLATED_PROBE_ONLY: bool = True
STAGE_7_FORMAL_EXECUTION_HARD_DENY: bool = True
STAGE_7_FORMAL_PUBLISH_HARD_DENY: bool = True
STAGE_7_PR_AUTO_MERGE_HARD_DENY: bool = True

ALLOWED_ISOLATED_BRANCH: str = "test/dy-auto-001-03-probe"
ALLOWED_ISOLATED_ROOT_PREFIX: str = "11_Tests/sandbox_probes/dy_dev_001_07_autodev"
ALLOWED_ISOLATED_TASK_DIR: str = f"{ALLOWED_ISOLATED_ROOT_PREFIX}/tasks"
ALLOWED_ISOLATED_DELIVERABLE_DIR: str = f"{ALLOWED_ISOLATED_ROOT_PREFIX}/deliverables"

TRIGGER_EVENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,95}$")
UNRESOLVED_INTENT_STATES: frozenset[str] = frozenset(
    {"PENDING_BEFORE_SEND", "UNKNOWN_FROZEN"}
)
VALID_JOURNAL_STATES: frozenset[str] = frozenset(
    {
        "PENDING_BEFORE_SEND",
        "DELIVERED",
        "UNKNOWN_FROZEN",
        "RECONCILED_DELIVERED",
        "CONFLICT_HEAD_MOVED",
        "BLOCKED_PERMISSION",
        "BLOCKED_QUOTA",
    }
)


class AutoDevProbeError(RuntimeError):
    """Base error for Stage 7 isolated auto-dev probe failures."""


class AutoDevScopeError(PermissionError):
    """Raised when an operation attempts to escape isolated Stage 7 boundaries."""


class QuotaExhaustedError(AutoDevProbeError):
    """Raised when the local/remote model or account quota is exhausted."""


class AutoDevJournalError(AutoDevProbeError):
    """Raised on corrupt, locked, or invalid durable probe journal operations."""


class AutoDevJournalLockError(AutoDevJournalError):
    """Raised when another process/thread currently holds the probe journal lock."""


class TriggerMode(str, Enum):
    """Explicit execution provenance label — manual/simulated NEVER masquerades as unattended."""

    MANUAL_TURN_TRIGGERED = "MANUAL_TURN_TRIGGERED"
    SIMULATED_OFFLINE_TEST = "SIMULATED_OFFLINE_TEST"
    NATIVE_AUTOMATION_SCHEDULED = "NATIVE_AUTOMATION_SCHEDULED"


class ProbeOutcome(str, Enum):
    DELIVERED_READY_FOR_REVIEW = "DELIVERED_READY_FOR_REVIEW"
    DELIVERED_NO_PR = "DELIVERED_NO_PR"
    SKIPPED_DUPLICATE_TRIGGER = "SKIPPED_DUPLICATE_TRIGGER"
    SKIPPED_ALREADY_DELIVERED = "SKIPPED_ALREADY_DELIVERED"
    BLOCKED_CONCURRENT_LOCK = "BLOCKED_CONCURRENT_LOCK"
    BLOCKED_SUPERSEDED_REVISION = "BLOCKED_SUPERSEDED_REVISION"
    BLOCKED_QUOTA = "BLOCKED_QUOTA"
    BLOCKED_PERMISSION = "BLOCKED_PERMISSION"
    BLOCKED_UNSAFE_SCOPE = "BLOCKED_UNSAFE_SCOPE"
    CONFLICT_HEAD_MOVED = "CONFLICT_HEAD_MOVED"
    FROZEN_UNRESOLVED_INTENT = "FROZEN_UNRESOLVED_INTENT"
    UNKNOWN_FROZEN = "UNKNOWN_FROZEN"
    RECONCILED_DELIVERED = "RECONCILED_DELIVERED"
    RECONCILED_STILL_FROZEN = "RECONCILED_STILL_FROZEN"


@dataclass(frozen=True)
class HarmlessDeliverable:
    """Deterministic harmless text deliverable produced for an isolated synthetic task."""

    deliverable_path: str
    content_bytes: bytes
    content_sha256: str
    summary: str


@dataclass(frozen=True)
class PullRequestSnapshot:
    """Sanitized Pull Request state snapshot (Draft -> Ready for Review only; NEVER merged)."""

    pr_number: int
    pr_url: str
    head_branch: str
    base_branch: str
    is_draft: bool
    state: str
    draft_created_at_utc: str
    ready_for_review_at_utc: str | None = None
    merged: bool = False


@dataclass(frozen=True)
class ProbeJournalEntry:
    """Durable operation intent record for atomic crash/restart/unknown-outcome protection."""

    task_key: str
    task_id: str
    revision: int
    trigger_event_id: str
    trigger_mode: str
    operation_id: str
    branch: str
    deliverable_path: str
    expected_branch_sha: str
    content_sha256: str
    state: str
    created_at_utc: str
    updated_at_utc: str
    commit_sha: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_key": self.task_key,
            "task_id": self.task_id,
            "revision": self.revision,
            "trigger_event_id": self.trigger_event_id,
            "trigger_mode": self.trigger_mode,
            "operation_id": self.operation_id,
            "branch": self.branch,
            "deliverable_path": self.deliverable_path,
            "expected_branch_sha": self.expected_branch_sha,
            "content_sha256": self.content_sha256,
            "state": self.state,
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "commit_sha": self.commit_sha,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ProbeJournalEntry:
        state = str(raw.get("state", ""))
        if state not in VALID_JOURNAL_STATES:
            raise AutoDevJournalError(f"Corrupt journal state: '{state}'.")
        op_id = str(raw.get("operation_id", ""))
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise AutoDevJournalError(f"Corrupt journal operation_id: '{op_id}'.")
        return cls(
            task_key=str(raw["task_key"]),
            task_id=str(raw["task_id"]),
            revision=int(raw["revision"]),
            trigger_event_id=str(raw["trigger_event_id"]),
            trigger_mode=str(raw["trigger_mode"]),
            operation_id=op_id,
            branch=str(raw["branch"]),
            deliverable_path=str(raw["deliverable_path"]),
            expected_branch_sha=str(raw["expected_branch_sha"]),
            content_sha256=str(raw["content_sha256"]),
            state=state,
            created_at_utc=str(raw["created_at_utc"]),
            updated_at_utc=str(raw["updated_at_utc"]),
            commit_sha=str(raw["commit_sha"]) if raw.get("commit_sha") else None,
            detail=str(raw.get("detail", "")),
        )


@dataclass(frozen=True)
class ProbeRunResult:
    """Structured result of one isolated Stage 7 probe execution."""

    outcome: ProbeOutcome
    trigger_mode: TriggerMode
    trigger_event_id: str
    task_id: str | None
    revision: int | None
    task_commit_sha: str | None
    deliverable_path: str | None = None
    delivery_commit_sha: str | None = None
    operation_id: str | None = None
    pr_snapshot: PullRequestSnapshot | None = None
    started_at_utc: str = ""
    completed_at_utc: str = ""
    detail: str = ""
    auto_retry_allowed: bool = False
    formal_execution_authorized: bool = False
    formal_publish_authorized: bool = False
    unattended_native_verified: bool = False


class HarmlessGenerator(Protocol):
    """Protocol for producing deterministic harmless text deliverables for synthetic tasks."""

    def generate(
        self,
        *,
        candidate: BoundTaskCandidate,
        trigger_mode: TriggerMode,
        trigger_event_id: str,
        generated_at_utc: str,
    ) -> HarmlessDeliverable: ...


class PullRequestBridge(Protocol):
    """Minimal isolated PR lifecycle bridge: Draft PR -> Ready for Review ONLY (NO merge)."""

    def create_draft_and_mark_ready(
        self,
        *,
        owner: str,
        repo: str,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> PullRequestSnapshot: ...


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def make_task_key(task_id: str, revision: int) -> str:
    return f"{task_id}__rev{revision}"


def _default_deliverable_path(task_id: str, revision: int) -> str:
    return normalize_repo_path(
        f"{ALLOWED_ISOLATED_DELIVERABLE_DIR}/{task_id}__rev{revision}.delivery.md"
    )


class DefaultHarmlessGenerator:
    """Produces strictly harmless Markdown delivery notes bound to fixed task SHA & hashes."""

    def generate(
        self,
        *,
        candidate: BoundTaskCandidate,
        trigger_mode: TriggerMode,
        trigger_event_id: str,
        generated_at_utc: str,
    ) -> HarmlessDeliverable:
        if candidate.task_id is None or candidate.revision is None:
            raise AutoDevProbeError("Bound candidate missing task_id or revision.")
        path = _default_deliverable_path(candidate.task_id, candidate.revision)
        body = (
            f"# DY-DEV-001-07 Isolated Probe Deliverable\n\n"
            f"- task_id: `{candidate.task_id}`\n"
            f"- revision: `{candidate.revision}`\n"
            f"- namespace: `{candidate.namespace.value}`\n"
            f"- trigger_mode: `{trigger_mode.value}`\n"
            f"- trigger_event_id: `{trigger_event_id}`\n"
            f"- task_commit_sha: `{candidate.binding.task_commit_sha}`\n"
            f"- task_blob_sha: `{candidate.binding.blob_sha}`\n"
            f"- task_content_sha256: `{candidate.binding.content_sha256}`\n"
            f"- generated_at_utc: `{generated_at_utc}`\n"
            f"- formal_execution_authorized: `false`\n"
            f"- formal_publish_authorized: `false`\n"
            f"- auto_merge_allowed: `false`\n"
            f"\nThis file is a harmless Stage 7 isolated feasibility probe artifact.\n"
        )
        raw = body.encode("utf-8")
        return HarmlessDeliverable(
            deliverable_path=path,
            content_bytes=raw,
            content_sha256=compute_sha256(raw),
            summary=f"Harmless isolated delivery for {candidate.task_id} rev{candidate.revision}",
        )


class GhCliPullRequestBridge:
    """Official `gh` CLI Draft PR -> Ready for Review bridge (NO merge capability)."""

    def __init__(self, *, gh_executable: str | None = None, timeout_seconds: float = 30.0) -> None:
        self._gh = gh_executable or shutil.which("gh") or "gh"
        self._timeout = timeout_seconds

    def _run_gh(self, args: list[str]) -> str:
        proc = subprocess.run(
            [self._gh, *args],
            capture_output=True,
            text=True,
            timeout=self._timeout,
            check=False,
        )
        if proc.returncode != 0:
            err = sanitize_secrets((proc.stderr or proc.stdout or "").strip())
            low = err.lower()
            if "403" in low or "permission" in low or "forbidden" in low:
                raise GitHubPermissionError(f"gh pr permission denied: {err}", status_code=403)
            if "429" in low or "rate limit" in low:
                raise GitHubRateLimitError(f"gh pr rate limit: {err}", status_code=429)
            raise AutoDevProbeError(f"gh command failed (rc={proc.returncode}): {err}")
        return proc.stdout.strip()

    def create_draft_and_mark_ready(
        self,
        *,
        owner: str,
        repo: str,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> PullRequestSnapshot:
        if head_branch != ALLOWED_ISOLATED_BRANCH:
            raise AutoDevScopeError(
                f"PR head branch '{head_branch}' must equal '{ALLOWED_ISOLATED_BRANCH}'."
            )
        if base_branch != "main":
            raise AutoDevScopeError(f"PR base branch must be 'main', got '{base_branch}'.")

        full_repo = f"{owner}/{repo}"
        # Check if an open PR for this isolated head branch already exists (avoid duplicate PRs)
        existing_raw = self._run_gh(
            [
                "pr",
                "list",
                "--repo",
                full_repo,
                "--head",
                head_branch,
                "--base",
                base_branch,
                "--state",
                "open",
                "--json",
                "number,url,isDraft,state,createdAt",
            ]
        )
        existing_list = json.loads(existing_raw) if existing_raw else []
        if existing_list:
            pr_info = existing_list[0]
            pr_number = int(pr_info["number"])
            pr_url = str(pr_info["url"])
            draft_created_at = str(pr_info.get("createdAt") or _utc_now_iso())
            if pr_info.get("isDraft"):
                self._run_gh(["pr", "ready", str(pr_number), "--repo", full_repo])
            ready_at = _utc_now_iso()
        else:
            pr_url = self._run_gh(
                [
                    "pr",
                    "create",
                    "--repo",
                    full_repo,
                    "--base",
                    base_branch,
                    "--head",
                    head_branch,
                    "--draft",
                    "--title",
                    title,
                    "--body",
                    body,
                ]
            )
            draft_created_at = _utc_now_iso()
            view_draft = json.loads(
                self._run_gh(
                    [
                        "pr",
                        "view",
                        pr_url,
                        "--repo",
                        full_repo,
                        "--json",
                        "number,url,isDraft,state,createdAt",
                    ]
                )
            )
            if not view_draft.get("isDraft"):
                raise AutoDevProbeError("Expected newly created probe PR to start in Draft state.")
            pr_number = int(view_draft["number"])
            self._run_gh(["pr", "ready", str(pr_number), "--repo", full_repo])
            ready_at = _utc_now_iso()

        final_view = json.loads(
            self._run_gh(
                [
                    "pr",
                    "view",
                    str(pr_number),
                    "--repo",
                    full_repo,
                    "--json",
                    "number,url,isDraft,state,mergedAt",
                ]
            )
        )
        if final_view.get("isDraft") is not False:
            raise AutoDevProbeError("Failed to verify Ready-for-Review transition on probe PR.")
        if final_view.get("mergedAt") is not None:
            raise AutoDevScopeError("Probe PR must NEVER be merged automatically.")

        return PullRequestSnapshot(
            pr_number=int(final_view["number"]),
            pr_url=str(final_view["url"]),
            head_branch=head_branch,
            base_branch=base_branch,
            is_draft=False,
            state=str(final_view["state"]),
            draft_created_at_utc=draft_created_at,
            ready_for_review_at_utc=ready_at,
            merged=False,
        )


class AutoDevProbeJournal:
    """Durable atomic journal with SHA-256 envelope & cross-process advisory lockfile.

    Scope limitation explicitly bounded: protects single-process and same-host
    processes sharing `journal_path`; does NOT provide cross-machine global locking.
    """

    SCHEMA_VERSION = 1

    def __init__(
        self,
        journal_path: Path | str | None = None,
        *,
        lock_timeout_seconds: float = 0.25,
    ) -> None:
        self._path: Path | None = Path(journal_path) if journal_path is not None else None
        self._lock_timeout = lock_timeout_seconds
        self._rlock = threading.RLock()
        self._mem_entries: list[ProbeJournalEntry] = []
        if self._path is not None and self._path.exists():
            # Validate integrity immediately on startup / restart
            self._read_entries_unlocked()

    @property
    def is_durable(self) -> bool:
        return self._path is not None

    @property
    def journal_path(self) -> Path | None:
        return self._path

    def _lock_path(self) -> Path:
        assert self._path is not None
        return self._path.with_name(self._path.name + ".lock")

    @contextmanager
    def exclusive_lock(self) -> Iterator[None]:
        with self._rlock:
            if self._path is None:
                yield
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            lock_file = self._lock_path()
            deadline = time.monotonic() + self._lock_timeout
            fd: int | None = None
            while True:
                try:
                    fd = os.open(
                        str(lock_file),
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    )
                    os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
                    os.close(fd)
                    fd = None
                    break
                except FileExistsError:
                    if time.monotonic() >= deadline:
                        raise AutoDevJournalLockError(
                            "Probe journal lockfile is held by another active or crashed run; "
                            "refusing concurrent execution or blind lock deletion."
                        )
                    time.sleep(0.01)
            try:
                yield
            finally:
                try:
                    lock_file.unlink()
                except FileNotFoundError:
                    pass

    def _read_entries_unlocked(self) -> list[ProbeJournalEntry]:
        if self._path is None:
            return list(self._mem_entries)
        if not self._path.exists():
            return []
        try:
            raw_text = self._path.read_text(encoding="utf-8")
            envelope = json.loads(raw_text)
        except Exception as exc:
            raise AutoDevJournalError(f"Failed to parse probe journal: {exc}") from exc
        if not isinstance(envelope, Mapping):
            raise AutoDevJournalError("Probe journal envelope must be a JSON object.")
        if envelope.get("schema_version") != self.SCHEMA_VERSION:
            raise AutoDevJournalError("Unsupported probe journal schema_version.")
        entries_raw = envelope.get("entries")
        if not isinstance(entries_raw, list):
            raise AutoDevJournalError("Probe journal entries must be a list.")
        canonical = json.dumps(
            entries_raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        expected_sha = hashlib.sha256(canonical).hexdigest()
        if envelope.get("entries_sha256") != expected_sha:
            raise AutoDevJournalError("Probe journal checksum mismatch (corrupted or truncated).")
        return [ProbeJournalEntry.from_dict(item) for item in entries_raw]

    def _write_entries_unlocked(self, entries: list[ProbeJournalEntry]) -> None:
        if self._path is None:
            self._mem_entries = list(entries)
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        serialized = [e.to_dict() for e in entries]
        canonical = json.dumps(
            serialized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        envelope = {
            "schema_version": self.SCHEMA_VERSION,
            "entries_sha256": hashlib.sha256(canonical).hexdigest(),
            "entries": serialized,
        }
        tmp_path = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        with open(tmp_path, "wb") as fh:
            fh.write(json.dumps(envelope, indent=2, ensure_ascii=False).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, self._path)

    def list_entries(self) -> list[ProbeJournalEntry]:
        with self.exclusive_lock():
            return self._read_entries_unlocked()

    def find_by_operation_id(self, operation_id: str) -> ProbeJournalEntry | None:
        for entry in self.list_entries():
            if entry.operation_id == operation_id:
                return entry
        return None

    def check_and_register_intent(
        self,
        *,
        task_id: str,
        revision: int,
        trigger_event_id: str,
        trigger_mode: TriggerMode,
        operation_id: str,
        branch: str,
        deliverable_path: str,
        expected_branch_sha: str,
        content_sha256: str,
        now_utc: str,
    ) -> tuple[str, ProbeJournalEntry]:
        """Atomically check duplicates/freezes and register PENDING_BEFORE_SEND under one lock."""
        task_key = make_task_key(task_id, revision)
        with self.exclusive_lock():
            entries = self._read_entries_unlocked()

            # 1. Exact duplicate trigger event check
            for item in entries:
                if item.trigger_event_id == trigger_event_id:
                    return "DUPLICATE_TRIGGER", item

            # 2. Unresolved/frozen intent check across ANY prior operation on this task key
            for item in entries:
                if item.task_key == task_key and item.state in UNRESOLVED_INTENT_STATES:
                    return "FROZEN_INTENT", item

            # 3. Already delivered check for this (task_id, revision)
            for item in entries:
                if item.task_key == task_key and item.state in {"DELIVERED", "RECONCILED_DELIVERED"}:
                    return "ALREADY_DELIVERED", item

            # 4. Duplicate Operation-Id guard
            for item in entries:
                if item.operation_id == operation_id:
                    raise AutoDevJournalError(f"Duplicate operation_id '{operation_id}' refused.")

            new_entry = ProbeJournalEntry(
                task_key=task_key,
                task_id=task_id,
                revision=revision,
                trigger_event_id=trigger_event_id,
                trigger_mode=trigger_mode.value,
                operation_id=operation_id,
                branch=branch,
                deliverable_path=deliverable_path,
                expected_branch_sha=expected_branch_sha,
                content_sha256=content_sha256,
                state="PENDING_BEFORE_SEND",
                created_at_utc=now_utc,
                updated_at_utc=now_utc,
                commit_sha=None,
                detail="Intent persisted before remote GraphQL CAS commit.",
            )
            entries.append(new_entry)
            self._write_entries_unlocked(entries)
            return "REGISTERED", new_entry

    def update_state(
        self,
        *,
        operation_id: str,
        new_state: str,
        now_utc: str,
        commit_sha: str | None = None,
        detail: str = "",
    ) -> ProbeJournalEntry:
        if new_state not in VALID_JOURNAL_STATES:
            raise AutoDevJournalError(f"Invalid target journal state: '{new_state}'.")
        with self.exclusive_lock():
            entries = self._read_entries_unlocked()
            updated: ProbeJournalEntry | None = None
            out: list[ProbeJournalEntry] = []
            for item in entries:
                if item.operation_id == operation_id:
                    updated = ProbeJournalEntry(
                        task_key=item.task_key,
                        task_id=item.task_id,
                        revision=item.revision,
                        trigger_event_id=item.trigger_event_id,
                        trigger_mode=item.trigger_mode,
                        operation_id=item.operation_id,
                        branch=item.branch,
                        deliverable_path=item.deliverable_path,
                        expected_branch_sha=item.expected_branch_sha,
                        content_sha256=item.content_sha256,
                        state=new_state,
                        created_at_utc=item.created_at_utc,
                        updated_at_utc=now_utc,
                        commit_sha=commit_sha if commit_sha is not None else item.commit_sha,
                        detail=sanitize_secrets(detail),
                    )
                    out.append(updated)
                else:
                    out.append(item)
            if updated is None:
                raise AutoDevJournalError(f"Operation '{operation_id}' not found in journal.")
            self._write_entries_unlocked(out)
            return updated


class IsolatedAutoDevProbe:
    """Minimal isolated Stage 7 feasibility probe for discovery -> delivery -> Draft->Ready PR."""

    def __init__(
        self,
        *,
        adapter: GitHubAdapter,
        task_manager: TaskManager,
        safety_config: RuntimeSafetyConfig,
        journal: AutoDevProbeJournal,
        generator: HarmlessGenerator | None = None,
        pr_bridge: PullRequestBridge | None = None,
        isolated_branch: str = ALLOWED_ISOLATED_BRANCH,
        isolated_task_dir: str = ALLOWED_ISOLATED_TASK_DIR,
        isolated_deliverable_dir: str = ALLOWED_ISOLATED_DELIVERABLE_DIR,
        now_fn: Callable[[], str] = _utc_now_iso,
    ) -> None:
        self._assert_safety_and_scope(
            adapter=adapter,
            safety_config=safety_config,
            journal=journal,
            isolated_branch=isolated_branch,
            isolated_task_dir=isolated_task_dir,
            isolated_deliverable_dir=isolated_deliverable_dir,
        )
        self.adapter = adapter
        self.task_manager = task_manager
        self.safety_config = safety_config
        self.journal = journal
        self.generator: HarmlessGenerator = generator or DefaultHarmlessGenerator()
        self.pr_bridge = pr_bridge
        self.isolated_branch = isolated_branch
        self.isolated_task_dir = normalize_repo_path(isolated_task_dir).rstrip("/")
        self.isolated_deliverable_dir = normalize_repo_path(isolated_deliverable_dir).rstrip("/")
        self._now_fn = now_fn

    @staticmethod
    def _assert_safety_and_scope(
        *,
        adapter: GitHubAdapter,
        safety_config: RuntimeSafetyConfig,
        journal: AutoDevProbeJournal,
        isolated_branch: str,
        isolated_task_dir: str,
        isolated_deliverable_dir: str,
    ) -> None:
        if (
            safety_config.production_enabled
            or safety_config.review_enabled
            or safety_config.publishing_enabled
            or safety_config.analytics_enabled
        ):
            raise AutoDevScopeError(
                "Stage 7 stop-gate violation: all 4 RuntimeSafetyConfig switches MUST remain False."
            )
        if isolated_branch != ALLOWED_ISOLATED_BRANCH:
            raise AutoDevScopeError(
                f"Stage 7 probe is locked strictly to '{ALLOWED_ISOLATED_BRANCH}', "
                f"got '{isolated_branch}'."
            )
        norm_task_dir = normalize_repo_path(isolated_task_dir).rstrip("/")
        norm_deliv_dir = normalize_repo_path(isolated_deliverable_dir).rstrip("/")
        if not norm_task_dir.startswith(ALLOWED_ISOLATED_ROOT_PREFIX):
            raise AutoDevScopeError(
                f"Isolated task dir '{norm_task_dir}' escapes '{ALLOWED_ISOLATED_ROOT_PREFIX}'."
            )
        if not norm_deliv_dir.startswith(ALLOWED_ISOLATED_ROOT_PREFIX):
            raise AutoDevScopeError(
                f"Isolated deliverable dir '{norm_deliv_dir}' escapes '{ALLOWED_ISOLATED_ROOT_PREFIX}'."
            )
        # Real network transports MUST use a durable file-backed journal (never in-memory)
        transport = getattr(adapter, "_transport", None)
        if isinstance(transport, (GhCliApiTransport, UrllibHttpTransport)) and not journal.is_durable:
            raise AutoDevScopeError(
                "Real GitHub transports require a durable file-backed AutoDevProbeJournal."
            )

    def discover_isolated_tasks(self, *, ref: str | None = None) -> tuple[str, list[BoundTaskCandidate]]:
        """Read-only fixed-commit Git Trees discovery under the isolated synthetic task directory."""
        target_ref = ref or self.isolated_branch
        commit_sha = (
            target_ref
            if SHA40_PATTERN.fullmatch(target_ref)
            else self.adapter.get_ref(target_ref).commit_sha
        )
        discovery = self.task_manager.discover_candidates(
            self.isolated_task_dir,
            commit_sha=commit_sha,
            namespace=TaskNamespace.SIMULATED,
        )
        eligible = [c for c in discovery.candidates if c.isolated_claim_eligible and c.schema_valid]
        return commit_sha, eligible

    def run_single_task_probe(
        self,
        *,
        task_path: str,
        trigger_event_id: str,
        trigger_mode: TriggerMode,
        create_and_ready_pr: bool = False,
        native_automation_run_proof: Mapping[str, Any] | None = None,
        on_after_intent_persisted: Callable[[ProbeJournalEntry], None] | None = None,
    ) -> ProbeRunResult:
        """Execute one isolated Stage 7 probe run with strict fail-closed guards."""
        started_at = self._now_fn()
        if not TRIGGER_EVENT_ID_PATTERN.fullmatch(trigger_event_id):
            raise AutoDevProbeError(f"Invalid trigger_event_id: '{trigger_event_id}'.")

        # Never allow fake unattended tagging without real verifiable native Automation metadata
        unattended_verified = False
        if trigger_mode == TriggerMode.NATIVE_AUTOMATION_SCHEDULED:
            if not (
                isinstance(native_automation_run_proof, Mapping)
                and bool(native_automation_run_proof.get("sidecar_id"))
                and bool(native_automation_run_proof.get("sidecar_enabled_verified") is True)
                and bool(native_automation_run_proof.get("independent_conversation_id"))
            ):
                raise AutoDevScopeError(
                    "NATIVE_AUTOMATION_SCHEDULED requires verified enabled sidecar proof; "
                    "manual or simulated runs MUST NOT masquerade as unattended auto-start."
                )
            unattended_verified = True

        norm_path = normalize_repo_path(task_path)
        if not norm_path.startswith(f"{self.isolated_task_dir}/"):
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_UNSAFE_SCOPE,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=None,
                revision=None,
                task_commit_sha=None,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=f"Refused task_path outside isolated probe task dir: '{norm_path}'.",
                unattended_native_verified=unattended_verified,
            )

        # 1. Pin exact branch HEAD and re-verify fixed-commit task + authoritative revision
        try:
            head_sha = self.adapter.get_ref(self.isolated_branch).commit_sha
            candidate = self.task_manager.load_and_bind_task(
                norm_path,
                commit_sha=head_sha,
                namespace=TaskNamespace.SIMULATED,
                strict_schema=True,
            )
            if not candidate.isolated_claim_eligible or candidate.task_id is None or candidate.revision is None:
                return ProbeRunResult(
                    outcome=ProbeOutcome.BLOCKED_UNSAFE_SCOPE,
                    trigger_mode=trigger_mode,
                    trigger_event_id=trigger_event_id,
                    task_id=candidate.task_id,
                    revision=candidate.revision,
                    task_commit_sha=head_sha,
                    started_at_utc=started_at,
                    completed_at_utc=self._now_fn(),
                    detail="Candidate task is not eligible for isolated simulated probe.",
                    unattended_native_verified=unattended_verified,
                )
            # Authoritative latest-revision check at the exact same CAS HEAD
            auth_check = self.task_manager.verify_authoritative_task_version(
                candidate=candidate,
                task_directory=self.isolated_task_dir,
                authority_commit_sha=head_sha,
            )
            if not auth_check.is_latest:
                return ProbeRunResult(
                    outcome=ProbeOutcome.BLOCKED_SUPERSEDED_REVISION,
                    trigger_mode=trigger_mode,
                    trigger_event_id=trigger_event_id,
                    task_id=candidate.task_id,
                    revision=candidate.revision,
                    task_commit_sha=head_sha,
                    started_at_utc=started_at,
                    completed_at_utc=self._now_fn(),
                    detail=(
                        f"Superseded revision: candidate rev {candidate.revision} < "
                        f"authoritative latest rev {auth_check.latest_published_revision}."
                    ),
                    unattended_native_verified=unattended_verified,
                )
        except TaskVersionConflictError as err:
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_SUPERSEDED_REVISION,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=None,
                revision=None,
                task_commit_sha=None,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )
        except TaskNamespaceViolationError as err:
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_UNSAFE_SCOPE,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=None,
                revision=None,
                task_commit_sha=None,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )
        except (GitHubPermissionError, GitHubAuthenticationError) as err:
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_PERMISSION,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=None,
                revision=None,
                task_commit_sha=None,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )
        except GitHubRateLimitError as err:
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_QUOTA,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=None,
                revision=None,
                task_commit_sha=None,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )
        except (GitHubTimeoutError, GitHubNetworkError, GitHubServerError) as err:
            return ProbeRunResult(
                outcome=ProbeOutcome.UNKNOWN_FROZEN,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=None,
                revision=None,
                task_commit_sha=None,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=f"Network/server error during fixed-SHA read: {sanitize_secrets(str(err))}",
                unattended_native_verified=unattended_verified,
            )

        # 2. Generate harmless deliverable (catch quota exhaustion before touching remote state)
        try:
            deliverable = self.generator.generate(
                candidate=candidate,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                generated_at_utc=self._now_fn(),
            )
        except QuotaExhaustedError as err:
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_QUOTA,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )

        deliv_path = normalize_repo_path(deliverable.deliverable_path)
        if not deliv_path.startswith(f"{self.isolated_deliverable_dir}/"):
            raise AutoDevScopeError(
                f"Deliverable path '{deliv_path}' escapes '{self.isolated_deliverable_dir}/'."
            )

        # 3. Check if remote deliverable already exists at CAS HEAD (prevent duplicate commit!)
        try:
            self.adapter.get_file(deliv_path, ref=head_sha)
            return ProbeRunResult(
                outcome=ProbeOutcome.SKIPPED_ALREADY_DELIVERED,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail="Remote isolated deliverable already exists at pinned CAS HEAD; refusing duplicate commit.",
                unattended_native_verified=unattended_verified,
            )
        except GitHubNotFoundError:
            pass
        except (GitHubPermissionError, GitHubAuthenticationError) as err:
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_PERMISSION,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )

        # 4. Atomic single-lock duplicate/freeze check & PENDING_BEFORE_SEND registration
        op_id = generate_operation_id()
        try:
            reg_status, entry = self.journal.check_and_register_intent(
                task_id=candidate.task_id,
                revision=candidate.revision,
                trigger_event_id=trigger_event_id,
                trigger_mode=trigger_mode,
                operation_id=op_id,
                branch=self.isolated_branch,
                deliverable_path=deliv_path,
                expected_branch_sha=head_sha,
                content_sha256=deliverable.content_sha256,
                now_utc=self._now_fn(),
            )
        except AutoDevJournalLockError as err:
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_CONCURRENT_LOCK,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )

        if reg_status == "DUPLICATE_TRIGGER":
            return ProbeRunResult(
                outcome=ProbeOutcome.SKIPPED_DUPLICATE_TRIGGER,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                operation_id=entry.operation_id,
                delivery_commit_sha=entry.commit_sha,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=f"Duplicate trigger_event_id '{trigger_event_id}' rejected.",
                unattended_native_verified=unattended_verified,
            )
        if reg_status == "FROZEN_INTENT":
            return ProbeRunResult(
                outcome=ProbeOutcome.FROZEN_UNRESOLVED_INTENT,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                operation_id=entry.operation_id,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=(
                    f"Task {entry.task_key} is frozen by unresolved intent '{entry.operation_id}' "
                    f"(state={entry.state}); explicit reconciliation required before any retry."
                ),
                unattended_native_verified=unattended_verified,
            )
        if reg_status == "ALREADY_DELIVERED":
            return ProbeRunResult(
                outcome=ProbeOutcome.SKIPPED_ALREADY_DELIVERED,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                operation_id=entry.operation_id,
                delivery_commit_sha=entry.commit_sha,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=f"Task {entry.task_key} already delivered in commit {entry.commit_sha}.",
                unattended_native_verified=unattended_verified,
            )

        if on_after_intent_persisted is not None:
            on_after_intent_persisted(entry)

        # 5. Atomic GraphQL createCommitOnBranch write with expectedHeadOid + Operation-Id
        commit_headline = (
            f"test(dy-dev-001-07): isolated probe delivery for "
            f"{candidate.task_id} rev{candidate.revision} [{trigger_mode.value}]"
        )
        try:
            write_res = self.adapter.controlled_write_file(
                branch=self.isolated_branch,
                path=deliv_path,
                content_bytes=deliverable.content_bytes,
                commit_message=commit_headline,
                expected_branch_sha=head_sha,
                expected_file_sha=None,
                operation_id=op_id,
            )
        except (GitHubTimeoutError, GitHubNetworkError, GitHubServerError, GitHubReadbackMismatchError) as err:
            self.journal.update_state(
                operation_id=op_id,
                new_state="UNKNOWN_FROZEN",
                now_utc=self._now_fn(),
                detail=f"Uncertain remote write outcome (frozen, no blind retry): {err}",
            )
            return ProbeRunResult(
                outcome=ProbeOutcome.UNKNOWN_FROZEN,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                operation_id=op_id,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                auto_retry_allowed=False,
                unattended_native_verified=unattended_verified,
            )
        except GitHubConflictError as err:
            self.journal.update_state(
                operation_id=op_id,
                new_state="CONFLICT_HEAD_MOVED",
                now_utc=self._now_fn(),
                detail=f"Atomic expectedHeadOid conflict: {err}",
            )
            return ProbeRunResult(
                outcome=ProbeOutcome.CONFLICT_HEAD_MOVED,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                operation_id=op_id,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )
        except (GitHubPermissionError, GitHubAuthenticationError) as err:
            self.journal.update_state(
                operation_id=op_id,
                new_state="BLOCKED_PERMISSION",
                now_utc=self._now_fn(),
                detail=f"Permission denied during isolated write: {err}",
            )
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_PERMISSION,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                operation_id=op_id,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )
        except GitHubRateLimitError as err:
            self.journal.update_state(
                operation_id=op_id,
                new_state="BLOCKED_QUOTA",
                now_utc=self._now_fn(),
                detail=f"Rate limit/quota exhausted during isolated write: {err}",
            )
            return ProbeRunResult(
                outcome=ProbeOutcome.BLOCKED_QUOTA,
                trigger_mode=trigger_mode,
                trigger_event_id=trigger_event_id,
                task_id=candidate.task_id,
                revision=candidate.revision,
                task_commit_sha=head_sha,
                deliverable_path=deliv_path,
                operation_id=op_id,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=sanitize_secrets(str(err)),
                unattended_native_verified=unattended_verified,
            )

        self.journal.update_state(
            operation_id=op_id,
            new_state="DELIVERED",
            now_utc=self._now_fn(),
            commit_sha=write_res.commit_sha,
            detail="Atomic GraphQL commit and post-write readback verified.",
        )

        # 6. Optional Draft PR -> Ready for Review transition (strictly isolated, NEVER merges)
        pr_snapshot: PullRequestSnapshot | None = None
        if create_and_ready_pr:
            if self.pr_bridge is None:
                raise AutoDevProbeError("create_and_ready_pr=True requires a configured pr_bridge.")
            try:
                pr_title = (
                    f"[ISOLATED PROBE - DO NOT MERGE] DY-DEV-001-07 "
                    f"({candidate.task_id} rev{candidate.revision})"
                )
                pr_body = (
                    "## DY-DEV-001-07 Isolated Feasibility Probe (DO NOT MERGE)\n\n"
                    f"- **Task**: `{candidate.task_id}` (rev `{candidate.revision}`, namespace `simulated`)\n"
                    f"- **Trigger Mode**: `{trigger_mode.value}` (explicitly labeled; NOT claiming unattended cron unless verified)\n"
                    f"- **Task Fixed Commit SHA**: `{head_sha}`\n"
                    f"- **Deliverable Commit SHA**: `{write_res.commit_sha}`\n"
                    f"- **Operation-Id**: `{op_id}`\n"
                    "- **Safety Gate**: `formal_execution_authorized=false`, `formal_publish_authorized=false`, `auto_merge=false`\n"
                    "\nReady for isolated hourly `DY-AUTO-REVIEW-001` observation. Do NOT merge into `main`.\n"
                )
                pr_snapshot = self.pr_bridge.create_draft_and_mark_ready(
                    owner=self.adapter.policy.owner,
                    repo=self.adapter.policy.repo,
                    head_branch=self.isolated_branch,
                    base_branch="main",
                    title=pr_title,
                    body=pr_body,
                )
            except GitHubPermissionError as err:
                return ProbeRunResult(
                    outcome=ProbeOutcome.BLOCKED_PERMISSION,
                    trigger_mode=trigger_mode,
                    trigger_event_id=trigger_event_id,
                    task_id=candidate.task_id,
                    revision=candidate.revision,
                    task_commit_sha=head_sha,
                    deliverable_path=deliv_path,
                    delivery_commit_sha=write_res.commit_sha,
                    operation_id=op_id,
                    started_at_utc=started_at,
                    completed_at_utc=self._now_fn(),
                    detail=f"Commit succeeded, but PR creation/ready permission denied: {err}",
                    unattended_native_verified=unattended_verified,
                )
            except GitHubRateLimitError as err:
                return ProbeRunResult(
                    outcome=ProbeOutcome.BLOCKED_QUOTA,
                    trigger_mode=trigger_mode,
                    trigger_event_id=trigger_event_id,
                    task_id=candidate.task_id,
                    revision=candidate.revision,
                    task_commit_sha=head_sha,
                    deliverable_path=deliv_path,
                    delivery_commit_sha=write_res.commit_sha,
                    operation_id=op_id,
                    started_at_utc=started_at,
                    completed_at_utc=self._now_fn(),
                    detail=f"Commit succeeded, but PR rate limit/quota hit: {err}",
                    unattended_native_verified=unattended_verified,
                )

        return ProbeRunResult(
            outcome=(
                ProbeOutcome.DELIVERED_READY_FOR_REVIEW
                if pr_snapshot is not None
                else ProbeOutcome.DELIVERED_NO_PR
            ),
            trigger_mode=trigger_mode,
            trigger_event_id=trigger_event_id,
            task_id=candidate.task_id,
            revision=candidate.revision,
            task_commit_sha=head_sha,
            deliverable_path=deliv_path,
            delivery_commit_sha=write_res.commit_sha,
            operation_id=op_id,
            pr_snapshot=pr_snapshot,
            started_at_utc=started_at,
            completed_at_utc=self._now_fn(),
            detail="Isolated Stage 7 delivery completed and verified.",
            unattended_native_verified=unattended_verified,
        )

    def reconcile_frozen_intent(self, *, operation_id: str) -> ProbeRunResult:
        """Controlled observation-only recovery for frozen PENDING_BEFORE_SEND / UNKNOWN_FROZEN intents.

        Only unfreezes to `RECONCILED_DELIVERED` when `GitHubAdapter.reconcile_unknown_write`
        cryptographically proves `outcome == 'APPLIED'` via exact standalone `Operation-Id`,
        expected parent lineage, and exact content SHA-256. Never blindly retries.
        """
        started_at = self._now_fn()
        entry = self.journal.find_by_operation_id(operation_id)
        if entry is None:
            raise AutoDevJournalError(f"Operation '{operation_id}' not found in probe journal.")
        if entry.state not in UNRESOLVED_INTENT_STATES:
            raise AutoDevJournalError(
                f"Operation '{operation_id}' is in non-frozen state '{entry.state}'."
            )

        rec = self.adapter.reconcile_unknown_write(
            branch=entry.branch,
            path=entry.deliverable_path,
            expected_branch_sha=entry.expected_branch_sha,
            expected_content_sha256=entry.content_sha256,
            operation_id=entry.operation_id,
        )
        if rec.outcome == "APPLIED_VERIFIED_BY_OP_ID" and rec.matched_commit_sha:
            self.journal.update_state(
                operation_id=entry.operation_id,
                new_state="RECONCILED_DELIVERED",
                now_utc=self._now_fn(),
                commit_sha=rec.matched_commit_sha,
                detail=f"Reconciled APPLIED_VERIFIED_BY_OP_ID at commit {rec.matched_commit_sha}.",
            )
            return ProbeRunResult(
                outcome=ProbeOutcome.RECONCILED_DELIVERED,
                trigger_mode=TriggerMode(entry.trigger_mode),
                trigger_event_id=entry.trigger_event_id,
                task_id=entry.task_id,
                revision=entry.revision,
                task_commit_sha=entry.expected_branch_sha,
                deliverable_path=entry.deliverable_path,
                delivery_commit_sha=rec.matched_commit_sha,
                operation_id=entry.operation_id,
                started_at_utc=started_at,
                completed_at_utc=self._now_fn(),
                detail=f"Verified APPLIED via exact Operation-Id at {rec.matched_commit_sha}.",
                auto_retry_allowed=False,
            )

        # Any non-APPLIED outcome stays strictly frozen (`UNKNOWN_FROZEN`) with auto_retry_allowed=False
        self.journal.update_state(
            operation_id=entry.operation_id,
            new_state="UNKNOWN_FROZEN",
            now_utc=self._now_fn(),
            detail=f"Reconciliation inconclusive ({rec.outcome}); keeping frozen, no blind retry.",
        )
        return ProbeRunResult(
            outcome=ProbeOutcome.RECONCILED_STILL_FROZEN,
            trigger_mode=TriggerMode(entry.trigger_mode),
            trigger_event_id=entry.trigger_event_id,
            task_id=entry.task_id,
            revision=entry.revision,
            task_commit_sha=entry.expected_branch_sha,
            deliverable_path=entry.deliverable_path,
            operation_id=entry.operation_id,
            started_at_utc=started_at,
            completed_at_utc=self._now_fn(),
            detail=f"Reconciliation outcome={rec.outcome}; remaining UNKNOWN_FROZEN (no blind retry).",
            auto_retry_allowed=False,
        )
