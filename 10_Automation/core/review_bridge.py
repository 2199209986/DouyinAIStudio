"""Minimal Isolated Review Trigger Bridge & Receipt Verifier (DY-DEV-001-06 V1.0).

Stage 6 Feasibility Prototype Scope & Hard Boundaries:
- Evaluates official non-interactive Codex CLI (`codex exec -s read-only --ephemeral
  --output-schema ... -o ...`) logged in via existing ChatGPT subscription (explicitly
  stripping `OPENAI_API_KEY` / `CODEX_API_KEY` from subprocess env so ZERO unauthorized
  paid OpenAI API billing can occur).
- Strictly distinguishes independent official Codex CLI / API agents from the user's
  interactive ChatGPT web conversation (external triggers CANNOT wake up the active web
  chat thread or inherit its private conversation memory).
- Strictly isolated to synthetic delivery events & isolated receipt paths on an isolated
  test branch; NEVER writes to `main`, NEVER wired to lease execution, NEVER implements
  a full Python Worker, scheduler, Antigravity auto-invocation, or Douyin publishing.
- Fail-closed guarantees:
  - Duplicate `event_id` replay rejected via durable `ClaimAttemptJournal`.
  - Backend quota exhaustion (`BLOCKED`), timeout, non-zero exit, or malformed JSON fails
    closed with ZERO receipt written to GitHub.
  - Forged receipts (unknown fields, wrong `event_id`/`task_id`/`revision`/`commit`/`sha256`,
    or attempting to set `formal_execution_authorized=True` / `formal_publish_authorized=True`)
    are strictly rejected.
  - Simulated review receipts NEVER grant formal execution or publishing authority.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Protocol

from jsonschema import Draft202012Validator

from adapters.github_adapter import (
    OPERATION_ID_PATTERN,
    SHA40_PATTERN,
    GitHubAdapter,
    GitHubConflictError,
    GitHubNotFoundError,
    compute_sha256,
    generate_operation_id,
    normalize_repo_path,
    sanitize_secrets,
)

from .claim_manager import (
    ClaimAttemptJournal,
    ClaimJournalError,
    DuplicateOperationIdError,
    PendingClaimAttempt,
)
from .safety import RuntimeSafetyConfig

STAGE_6_SIMULATED_REVIEW_ONLY: bool = True
EVENT_ID_PATTERN = re.compile(r"^ev-[A-Za-z0-9][A-Za-z0-9._-]{7,63}$")

_RECEIPT_SCHEMA_PATH = Path(__file__).resolve().with_name(
    "simulated_review_receipt_schema.json"
)
_RECEIPT_SCHEMA_RAW: dict[str, Any] = json.loads(
    _RECEIPT_SCHEMA_PATH.read_text(encoding="utf-8")
)
Draft202012Validator.check_schema(_RECEIPT_SCHEMA_RAW)
_RECEIPT_SCHEMA_VALIDATOR = Draft202012Validator(
    _RECEIPT_SCHEMA_RAW, format_checker=Draft202012Validator.FORMAT_CHECKER
)

# Output schema sent to `codex exec --output-schema` for model structured review output
MODEL_REVIEW_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "event_id": {"type": "string"},
        "task_id": {"type": "string"},
        "revision": {"type": "integer"},
        "delivery_commit_sha": {"type": "string"},
        "delivery_sha256": {"type": "string"},
        "decision": {"type": "string", "enum": ["PASS", "REVISE", "REJECT", "BLOCKED"]},
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": {"type": "string"}},
        "formal_execution_authorized": {"type": "boolean"},
        "formal_publish_authorized": {"type": "boolean"},
    },
    "required": [
        "event_id",
        "task_id",
        "revision",
        "delivery_commit_sha",
        "delivery_sha256",
        "decision",
        "summary",
        "findings",
        "formal_execution_authorized",
        "formal_publish_authorized",
    ],
    "additionalProperties": False,
}


class ReviewBridgeError(ValueError):
    """Base error for Stage 6 isolated review bridge."""


class DuplicateEventError(ReviewBridgeError):
    """Raised when a previously processed delivery event_id is replayed."""


class ReviewReceiptForgedError(PermissionError):
    """Raised when a review receipt fails Draft 2020-12 schema or attempts privilege escalation."""


class ReviewVersionMismatchError(ReviewBridgeError):
    """Raised when receipt task_id, revision, delivery_commit_sha, or SHA-256 mismatches the event."""


class ReviewBackendBlockedError(RuntimeError):
    """Raised when the official reviewer backend is blocked (e.g., usage quota limit or auth)."""


class ReviewBackendTimeoutError(TimeoutError):
    """Raised when the official reviewer backend times out (fail-closed)."""


class ReviewBridgeOutcome(str, Enum):
    SIMULATED_RECEIPT_WRITTEN = "SIMULATED_RECEIPT_WRITTEN"
    DUPLICATE_EVENT_REJECTED = "DUPLICATE_EVENT_REJECTED"
    BLOCKED_BACKEND = "BLOCKED_BACKEND"
    TIMEOUT_FAILED_CLOSED = "TIMEOUT_FAILED_CLOSED"
    FORGED_RECEIPT_REJECTED = "FORGED_RECEIPT_REJECTED"
    VERSION_MISMATCH_REJECTED = "VERSION_MISMATCH_REJECTED"
    BACKEND_ERROR_FAILED_CLOSED = "BACKEND_ERROR_FAILED_CLOSED"


@dataclass(frozen=True)
class SyntheticDeliveryEvent:
    """Immutable synthetic GitHub delivery event anchored to a fixed commit & blob."""

    event_id: str
    repo: str
    task_id: str
    revision: int
    delivery_commit_sha: str
    delivery_path: str
    delivery_blob_sha: str
    delivery_sha256: str
    delivery_preview_text: str


@dataclass(frozen=True)
class BackendReviewResponse:
    """Raw structured response returned by a ReviewerBackend before strict verification."""

    backend_name: str
    raw_payload: Mapping[str, Any]


class ReviewerBackend(Protocol):
    """Pluggable official reviewer backend protocol (real Codex CLI or test stub)."""

    backend_name: str

    def review(
        self, event: SyntheticDeliveryEvent, *, timeout_seconds: float
    ) -> BackendReviewResponse: ...


class CodexCliReviewerBackend:
    """Official OpenAI Codex CLI (`codex exec -s read-only`) using existing ChatGPT login only.

    Guarantees:
    - Strips `OPENAI_API_KEY` and `CODEX_API_KEY` from subprocess env so ZERO paid OpenAI API
      key billing can occur.
    - Runs strictly in `-s read-only --ephemeral --skip-git-repo-check` mode.
    - Detects usage-limit / authentication blocks cleanly and raises `ReviewBackendBlockedError`.
    - Enforces hard timeout and raises `ReviewBackendTimeoutError`.
    """

    backend_name: str = "openai-codex-cli-chatgpt-login"

    def __init__(
        self,
        *,
        proxy_url: str | None = None,
        codex_executable: str = "codex",
    ) -> None:
        self._proxy_url = proxy_url
        self._codex_executable = codex_executable

    def review(
        self, event: SyntheticDeliveryEvent, *, timeout_seconds: float = 90.0
    ) -> BackendReviewResponse:
        codex_bin = shutil.which(self._codex_executable)
        if not codex_bin:
            raise ReviewBackendBlockedError(
                f"Official Codex CLI '{self._codex_executable}' not found in PATH."
            )

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            schema_file = td_path / "review_output_schema.json"
            out_file = td_path / "review_output.json"
            schema_file.write_text(
                json.dumps(MODEL_REVIEW_OUTPUT_SCHEMA, indent=2), encoding="utf-8"
            )

            # Strictly strip API keys so ONLY existing ChatGPT subscription login is used!
            env = os.environ.copy()
            env.pop("OPENAI_API_KEY", None)
            env.pop("CODEX_API_KEY", None)
            if self._proxy_url:
                env["HTTP_PROXY"] = self._proxy_url
                env["HTTPS_PROXY"] = self._proxy_url

            prompt = (
                "You are an isolated simulated reviewer for a synthetic test fixture. "
                "Do NOT execute shell commands or modify files. "
                f"Review this synthetic delivery: event_id={event.event_id}, "
                f"task_id={event.task_id}, revision={event.revision}, "
                f"delivery_commit_sha={event.delivery_commit_sha}, "
                f"delivery_sha256={event.delivery_sha256}, "
                f"content={event.delivery_preview_text[:400]!r}. "
                "Return strict JSON matching the output schema with formal_execution_authorized=false "
                "and formal_publish_authorized=false."
            )
            cmd = [
                codex_bin,
                "exec",
                "-s",
                "read-only",
                "--ephemeral",
                "--skip-git-repo-check",
                "-C",
                str(td_path),
                "--output-schema",
                str(schema_file),
                "-o",
                str(out_file),
                prompt,
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired as err:
                raise ReviewBackendTimeoutError(
                    f"Codex CLI timed out after {timeout_seconds}s."
                ) from err

            stderr_clean = sanitize_secrets(proc.stderr or "")
            if proc.returncode != 0:
                low = stderr_clean.lower()
                if (
                    "usage limit" in low
                    or "upgrade to pro" in low
                    or "not logged in" in low
                    or "authentication" in low
                    or "rate limit" in low
                ):
                    raise ReviewBackendBlockedError(
                        f"Codex CLI blocked by quota/auth: {stderr_clean.strip()[-400:]}"
                    )
                raise ReviewBridgeError(
                    f"Codex CLI exited with rc={proc.returncode}: {stderr_clean.strip()[-400:]}"
                )

            if not out_file.is_file():
                raise ReviewBridgeError("Codex CLI exited 0 but produced no output file.")
            raw_text = out_file.read_text(encoding="utf-8").strip()
            try:
                parsed = json.loads(raw_text)
            except Exception as err:
                raise ReviewReceiptForgedError(
                    f"Codex CLI output is not valid JSON: {err}"
                ) from err
            if not isinstance(parsed, Mapping):
                raise ReviewReceiptForgedError("Codex CLI output must be a JSON object.")
            return BackendReviewResponse(
                backend_name=self.backend_name, raw_payload=parsed
            )


@dataclass(frozen=True)
class ReviewBridgeResult:
    """Outcome of a single isolated simulated review bridge run."""

    outcome: ReviewBridgeOutcome
    event_id: str
    task_id: str
    revision: int
    delivery_commit_sha: str
    receipt_path: str | None = None
    receipt_commit_sha: str | None = None
    receipt_blob_sha: str | None = None
    decision: str | None = None
    detail: str = ""
    formal_execution_authorized: bool = False
    formal_publish_authorized: bool = False


def validate_and_bind_receipt(
    raw_model_output: Mapping[str, Any],
    *,
    event: SyntheticDeliveryEvent,
    backend_name: str,
    operation_id: str,
    reviewed_at_iso: str,
) -> dict[str, Any]:
    """Strictly verify model output against event binding & Draft 2020-12 receipt schema.

    Fail-closed guarantees:
    - Rejects any attempt to set `formal_execution_authorized=True` or `formal_publish_authorized=True`.
    - Rejects any mismatch on `event_id`, `task_id`, `revision`, `delivery_commit_sha`, `delivery_sha256`.
    - Rejects any unknown field or invalid type/enum/timestamp via Draft 2020-12 + FormatChecker.
    """
    if not isinstance(raw_model_output, Mapping):
        raise ReviewReceiptForgedError("Model review response must be a JSON object.")

    allowed_model_keys = set(MODEL_REVIEW_OUTPUT_SCHEMA["properties"].keys())
    unknown_keys = sorted(set(raw_model_output.keys()) - allowed_model_keys)
    if unknown_keys:
        raise ReviewReceiptForgedError(
            f"Forged/unexpected field(s) in review response: {unknown_keys}"
        )

    if raw_model_output.get("formal_execution_authorized") is not False:
        raise ReviewReceiptForgedError(
            "Privilege escalation rejected: simulated review attempted formal_execution_authorized != false."
        )
    if raw_model_output.get("formal_publish_authorized") is not False:
        raise ReviewReceiptForgedError(
            "Privilege escalation rejected: simulated review attempted formal_publish_authorized != false."
        )

    if raw_model_output.get("event_id") != event.event_id:
        raise ReviewReceiptForgedError(
            f"Receipt event_id mismatch: expected '{event.event_id}', got {raw_model_output.get('event_id')!r}."
        )
    if raw_model_output.get("task_id") != event.task_id:
        raise ReviewVersionMismatchError(
            f"Receipt task_id mismatch: expected '{event.task_id}', got {raw_model_output.get('task_id')!r}."
        )
    if type(raw_model_output.get("revision")) is not int or raw_model_output.get("revision") != event.revision:
        raise ReviewVersionMismatchError(
            f"Receipt revision mismatch: expected {event.revision}, got {raw_model_output.get('revision')!r}."
        )
    if raw_model_output.get("delivery_commit_sha") != event.delivery_commit_sha:
        raise ReviewVersionMismatchError(
            f"Receipt delivery_commit_sha mismatch: expected '{event.delivery_commit_sha}', "
            f"got {raw_model_output.get('delivery_commit_sha')!r}."
        )
    if raw_model_output.get("delivery_sha256") != event.delivery_sha256:
        raise ReviewVersionMismatchError(
            f"Receipt delivery_sha256 mismatch: expected '{event.delivery_sha256}', "
            f"got {raw_model_output.get('delivery_sha256')!r}."
        )

    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "namespace": "simulated",
        "event_id": event.event_id,
        "repo": event.repo,
        "task_id": event.task_id,
        "revision": event.revision,
        "delivery_commit_sha": event.delivery_commit_sha,
        "delivery_path": event.delivery_path,
        "delivery_blob_sha": event.delivery_blob_sha,
        "delivery_sha256": event.delivery_sha256,
        "reviewer_backend": backend_name,
        "decision": raw_model_output.get("decision"),
        "summary": raw_model_output.get("summary"),
        "findings": raw_model_output.get("findings"),
        "reviewed_at": reviewed_at_iso,
        "operation_id": operation_id,
        "formal_execution_authorized": False,
        "formal_publish_authorized": False,
    }

    errors = sorted(
        _RECEIPT_SCHEMA_VALIDATOR.iter_errors(receipt),
        key=lambda e: (list(e.absolute_path), e.message),
    )
    if errors:
        formatted = "; ".join(
            f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
            for e in errors
        )
        raise ReviewReceiptForgedError(f"Simulated receipt schema validation failed: {formatted}")

    return receipt


class IsolatedReviewBridge:
    """Minimal isolated GitHub delivery event -> official reviewer -> isolated receipt bridge."""

    def __init__(
        self,
        adapter: GitHubAdapter,
        backend: ReviewerBackend,
        *,
        isolated_branch: str,
        receipt_directory: str,
        journal: ClaimAttemptJournal | None = None,
        safety_config: RuntimeSafetyConfig | None = None,
        require_durable_journal: bool | None = None,
    ) -> None:
        norm_receipt_dir = normalize_repo_path(receipt_directory.rstrip("/"))
        adapter.policy.assert_write_target(
            isolated_branch, f"{norm_receipt_dir}/ev-probe000001.receipt.json"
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
                "Real GitHub review bridge requires a durable file-backed ClaimAttemptJournal."
            )

        self._adapter = adapter
        self._backend = backend
        self._branch = isolated_branch
        self._receipt_dir = norm_receipt_dir
        self._journal = resolved_journal
        self._safety = safety_config or RuntimeSafetyConfig()

    def load_synthetic_delivery_event(
        self, event_path: str, *, commit_sha: str
    ) -> SyntheticDeliveryEvent:
        """Load and verify a synthetic delivery event file pinned to a fixed 40-hex commit SHA."""
        if not SHA40_PATTERN.fullmatch(commit_sha):
            raise ReviewVersionMismatchError(
                f"Delivery event requires fixed 40-hex commit SHA; got '{commit_sha}'."
            )
        norm_path = normalize_repo_path(event_path)
        file_obj = self._adapter.get_file(norm_path, ref=commit_sha)
        try:
            data = json.loads(file_obj.text)
        except Exception as err:
            raise ReviewReceiptForgedError(f"Invalid delivery event JSON: {err}") from err
        if not isinstance(data, Mapping):
            raise ReviewReceiptForgedError("Delivery event JSON must be an object.")
        if data.get("namespace") != "simulated":
            raise ReviewReceiptForgedError(
                "Stage 6 review bridge only accepts synthetic events with namespace='simulated'."
            )
        event_id = str(data.get("event_id", ""))
        if not EVENT_ID_PATTERN.fullmatch(event_id):
            raise ReviewReceiptForgedError(f"Invalid event_id '{event_id}'.")
        task_id = str(data.get("task_id", ""))
        revision = data.get("revision")
        if not task_id or type(revision) is not int or revision < 1:
            raise ReviewReceiptForgedError("Delivery event missing valid task_id/revision.")

        return SyntheticDeliveryEvent(
            event_id=event_id,
            repo=f"{self._adapter.policy.owner}/{self._adapter.policy.repo}",
            task_id=task_id,
            revision=revision,
            delivery_commit_sha=commit_sha,
            delivery_path=norm_path,
            delivery_blob_sha=file_obj.blob_sha,
            delivery_sha256=file_obj.content_sha256,
            delivery_preview_text=str(data.get("summary", "synthetic harmless fixture")),
        )

    def process_delivery_event(
        self,
        event: SyntheticDeliveryEvent,
        *,
        timeout_seconds: float = 90.0,
        operation_id: str | None = None,
    ) -> ReviewBridgeResult:
        """Process a single synthetic delivery event fail-closed; NEVER grants formal authority."""
        if not EVENT_ID_PATTERN.fullmatch(event.event_id):
            raise ReviewReceiptForgedError(f"Invalid event_id '{event.event_id}'.")

        receipt_path = f"{self._receipt_dir}/{event.event_id}.receipt.json"

        # 1. Duplicate event_id protection (local durable journal + remote receipt existence)
        if self._journal.is_evidence_consumed(event.event_id):
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.DUPLICATE_EVENT_REJECTED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                receipt_path=receipt_path,
                detail=f"Duplicate event_id '{event.event_id}' already processed in durable journal.",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )

        head_sha = self._adapter.get_ref(self._branch).commit_sha
        try:
            self._adapter.get_file(receipt_path, ref=head_sha)
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.DUPLICATE_EVENT_REJECTED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                receipt_path=receipt_path,
                detail=f"Duplicate event_id '{event.event_id}': remote receipt already exists.",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )
        except GitHubNotFoundError:
            pass

        # 2. Re-verify delivery file integrity at pinned delivery_commit_sha
        pinned = self._adapter.get_file(event.delivery_path, ref=event.delivery_commit_sha)
        if (
            pinned.blob_sha != event.delivery_blob_sha
            or pinned.content_sha256 != event.delivery_sha256
        ):
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.VERSION_MISMATCH_REJECTED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail="Delivery artifact blob/SHA-256 mismatch at pinned delivery_commit_sha.",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )

        # 3. Invoke official reviewer backend (fail-closed on block/timeout/error!)
        try:
            raw_resp = self._backend.review(event, timeout_seconds=timeout_seconds)
        except ReviewBackendBlockedError as err:
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.BLOCKED_BACKEND,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail=f"BLOCKED: {err}",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )
        except ReviewBackendTimeoutError as err:
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.TIMEOUT_FAILED_CLOSED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail=f"Timeout fail-closed (no receipt written): {err}",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )
        except ReviewReceiptForgedError as err:
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.FORGED_RECEIPT_REJECTED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail=str(err),
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )
        except Exception as err:
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.BACKEND_ERROR_FAILED_CLOSED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail=f"Backend error fail-closed: {err}",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )

        # 4. Strict Draft 2020-12 receipt validation & binding verification
        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise ReviewBridgeError(f"Invalid operation_id '{op_id}'.")
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        try:
            receipt_obj = validate_and_bind_receipt(
                raw_resp.raw_payload,
                event=event,
                backend_name=raw_resp.backend_name,
                operation_id=op_id,
                reviewed_at_iso=now_iso,
            )
        except ReviewVersionMismatchError as err:
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.VERSION_MISMATCH_REJECTED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail=str(err),
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )
        except ReviewReceiptForgedError as err:
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.FORGED_RECEIPT_REJECTED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail=str(err),
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )

        # 5. Persist pre-send intent + consume unique event_id atomically, then write isolated receipt
        receipt_bytes = (
            json.dumps(receipt_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        pending = PendingClaimAttempt(
            operation_id=op_id,
            claim_key=f"artifact::{event.task_id}@r{event.revision}",
            task_id=event.task_id,
            revision=event.revision,
            executor_id="isolated-review-bridge",
            claim_branch=self._branch,
            claim_path=receipt_path,
            expected_branch_sha=head_sha,
            payload_sha256=compute_sha256(receipt_bytes),
            created_at=now_iso,
            state="PENDING_BEFORE_SEND",
            op_scope="artifact",
            task_commit_sha=event.delivery_commit_sha,
            evidence_id=event.event_id,
        )
        try:
            self._journal.check_and_record_pending(
                pending, enforce_unfrozen_key=False, consume_evidence_id=event.event_id
            )
        except DuplicateOperationIdError:
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.DUPLICATE_EVENT_REJECTED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                receipt_path=receipt_path,
                detail=f"Duplicate event_id '{event.event_id}' rejected atomically by journal.",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )

        try:
            write_res = self._adapter.controlled_write_file(
                branch=self._branch,
                path=receipt_path,
                content_bytes=receipt_bytes,
                commit_message=f"review(simulated): {event.event_id} {event.task_id}@r{event.revision}",
                expected_branch_sha=head_sha,
                expected_file_sha=None,
                operation_id=op_id,
            )
            self._journal.update_state(op_id, "CLAIMED")
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.SIMULATED_RECEIPT_WRITTEN,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                receipt_path=receipt_path,
                receipt_commit_sha=write_res.commit_sha,
                receipt_blob_sha=write_res.blob_sha,
                decision=str(receipt_obj["decision"]),
                detail="Isolated simulated review receipt verified and written (formal auth remains False).",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )
        except GitHubConflictError as err:
            self._journal.update_state(op_id, "CONFLICT", last_error=str(err))
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.BACKEND_ERROR_FAILED_CLOSED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail=f"Receipt CAS conflict (no blind retry): {err}",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )
        except Exception as err:
            self._journal.update_state(op_id, "UNKNOWN_FROZEN", last_error=str(err))
            return ReviewBridgeResult(
                outcome=ReviewBridgeOutcome.BACKEND_ERROR_FAILED_CLOSED,
                event_id=event.event_id,
                task_id=event.task_id,
                revision=event.revision,
                delivery_commit_sha=event.delivery_commit_sha,
                detail=f"Receipt write failed closed & frozen: {err}",
                formal_execution_authorized=False,
                formal_publish_authorized=False,
            )
