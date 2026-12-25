"""Offline contract & fail-closed tests for Stage 6 IsolatedReviewBridge (DY-DEV-001-06 V1.0).

IMPORTANT HONESTY NOTE:
These unit tests verify the offline event/receipt verification contract, duplicate-event
blocking, timeout/quota fail-closed handling, forged-receipt rejection, and version-binding
checks using an injectable stub backend. They NEVER represent or replace a real live
ChatGPT / Codex invocation (real live invocation feasibility & quota block status are
verified separately against the live `codex exec` CLI and reported honestly).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from core.claim_manager import ClaimAttemptJournal
from core.review_bridge import (
    BackendReviewResponse,
    IsolatedReviewBridge,
    ReviewBackendBlockedError,
    ReviewBackendTimeoutError,
    ReviewBridgeOutcome,
    SyntheticDeliveryEvent,
)
from core.safety import PublishingDisabledError, RuntimeSafetyConfig
from tests.test_task_and_claim_manager import (
    ISOLATED_BRANCH,
    InMemoryGitHubServer,
    _make_adapter,
)

PROBE_EVENTS_DIR = "11_Tests/sandbox_probes/dy_dev_001_06_review_probe/events"
PROBE_RECEIPTS_DIR = "11_Tests/sandbox_probes/dy_dev_001_06_review_probe/receipts"


class _StubBackend:
    backend_name = "offline-contract-stub"

    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def review(
        self, event: SyntheticDeliveryEvent, *, timeout_seconds: float
    ) -> BackendReviewResponse:
        return self._handler(event, timeout_seconds)


def _seed_synthetic_event(
    server: InMemoryGitHubServer,
    event_id: str = "ev-stage6-000001",
    task_id: str = "DY-DEV-906-01",
    revision: int = 1,
) -> tuple[str, str]:
    path = f"{PROBE_EVENTS_DIR}/{event_id}.event.json"
    doc = {
        "schema_version": "1.0",
        "namespace": "simulated",
        "event_id": event_id,
        "task_id": task_id,
        "revision": revision,
        "summary": "Harmless synthetic delivery fixture for Stage 6 contract testing.",
    }
    commit_sha = server.commit_files(
        ISOLATED_BRANCH,
        {path: (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")},
    )
    return path, commit_sha


def _valid_model_payload(event: SyntheticDeliveryEvent) -> dict[str, Any]:
    return {
        "event_id": event.event_id,
        "task_id": event.task_id,
        "revision": event.revision,
        "delivery_commit_sha": event.delivery_commit_sha,
        "delivery_sha256": event.delivery_sha256,
        "decision": "PASS",
        "summary": "Simulated offline contract review passed (non-authoritative).",
        "findings": ["Synthetic fixture verified."],
        "formal_execution_authorized": False,
        "formal_publish_authorized": False,
    }


def test_stage6_valid_event_to_isolated_receipt_and_duplicate_event_rejected(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    ev_path, ev_commit = _seed_synthetic_event(server, "ev-stage6-000001")
    j_path = tmp_path / "review_j1.json"

    bridge = IsolatedReviewBridge(
        _make_adapter(server),
        _StubBackend(lambda ev, _t: BackendReviewResponse("offline-contract-stub", _valid_model_payload(ev))),
        isolated_branch=ISOLATED_BRANCH,
        receipt_directory=PROBE_RECEIPTS_DIR,
        journal=ClaimAttemptJournal(j_path),
    )
    event = bridge.load_synthetic_delivery_event(ev_path, commit_sha=ev_commit)
    res1 = bridge.process_delivery_event(event)
    assert res1.outcome is ReviewBridgeOutcome.SIMULATED_RECEIPT_WRITTEN
    assert res1.decision == "PASS"
    assert res1.formal_execution_authorized is False
    assert res1.formal_publish_authorized is False
    assert res1.receipt_commit_sha is not None
    head_after_first = server.branches[ISOLATED_BRANCH]

    # Replaying the exact same event_id MUST be rejected without writing!
    res_dup = bridge.process_delivery_event(event)
    assert res_dup.outcome is ReviewBridgeOutcome.DUPLICATE_EVENT_REJECTED
    assert server.branches[ISOLATED_BRANCH] == head_after_first


def test_stage6_timeout_and_quota_blocked_fail_closed_with_zero_writes(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    ev_path, ev_commit = _seed_synthetic_event(server, "ev-stage6-000002")

    # 1. Timeout -> fail closed, zero write
    def raise_timeout(_ev: SyntheticDeliveryEvent, _t: float) -> BackendReviewResponse:
        raise ReviewBackendTimeoutError("Simulated reviewer timeout")

    bridge_to = IsolatedReviewBridge(
        _make_adapter(server),
        _StubBackend(raise_timeout),
        isolated_branch=ISOLATED_BRANCH,
        receipt_directory=PROBE_RECEIPTS_DIR,
        journal=ClaimAttemptJournal(tmp_path / "j_to.json"),
    )
    event = bridge_to.load_synthetic_delivery_event(ev_path, commit_sha=ev_commit)
    res_to = bridge_to.process_delivery_event(event)
    assert res_to.outcome is ReviewBridgeOutcome.TIMEOUT_FAILED_CLOSED
    assert res_to.receipt_commit_sha is None
    assert server.branches[ISOLATED_BRANCH] == ev_commit

    # 2. Quota/usage-limit BLOCKED -> fail closed, zero write
    def raise_blocked(_ev: SyntheticDeliveryEvent, _t: float) -> BackendReviewResponse:
        raise ReviewBackendBlockedError("You've hit your usage limit")

    bridge_blk = IsolatedReviewBridge(
        _make_adapter(server),
        _StubBackend(raise_blocked),
        isolated_branch=ISOLATED_BRANCH,
        receipt_directory=PROBE_RECEIPTS_DIR,
        journal=ClaimAttemptJournal(tmp_path / "j_blk.json"),
    )
    res_blk = bridge_blk.process_delivery_event(event)
    assert res_blk.outcome is ReviewBridgeOutcome.BLOCKED_BACKEND
    assert "BLOCKED" in res_blk.detail
    assert res_blk.receipt_commit_sha is None
    assert server.branches[ISOLATED_BRANCH] == ev_commit


@pytest.mark.parametrize(
    "tamper_kind,tamper_fn,expected_outcome",
    [
        ("escalate_exec", lambda d: d.__setitem__("formal_execution_authorized", True), ReviewBridgeOutcome.FORGED_RECEIPT_REJECTED),
        ("escalate_publish", lambda d: d.__setitem__("formal_publish_authorized", True), ReviewBridgeOutcome.FORGED_RECEIPT_REJECTED),
        ("unknown_field", lambda d: d.__setitem__("evil_extra", 1), ReviewBridgeOutcome.FORGED_RECEIPT_REJECTED),
        ("wrong_event_id", lambda d: d.__setitem__("event_id", "ev-wrong-999999"), ReviewBridgeOutcome.FORGED_RECEIPT_REJECTED),
        ("wrong_commit_sha", lambda d: d.__setitem__("delivery_commit_sha", "f" * 40), ReviewBridgeOutcome.VERSION_MISMATCH_REJECTED),
        ("wrong_revision", lambda d: d.__setitem__("revision", 99), ReviewBridgeOutcome.VERSION_MISMATCH_REJECTED),
        ("wrong_sha256", lambda d: d.__setitem__("delivery_sha256", "0" * 64), ReviewBridgeOutcome.VERSION_MISMATCH_REJECTED),
    ],
)
def test_stage6_forged_receipt_and_version_mismatch_fail_closed(
    tmp_path: Path, tamper_kind: str, tamper_fn: Any, expected_outcome: ReviewBridgeOutcome
) -> None:
    server = InMemoryGitHubServer()
    ev_path, ev_commit = _seed_synthetic_event(server, f"ev-tamper-{tamper_kind[:8]}")

    def tampered_handler(ev: SyntheticDeliveryEvent, _t: float) -> BackendReviewResponse:
        p = _valid_model_payload(ev)
        tamper_fn(p)
        return BackendReviewResponse("offline-contract-stub", p)

    bridge = IsolatedReviewBridge(
        _make_adapter(server),
        _StubBackend(tampered_handler),
        isolated_branch=ISOLATED_BRANCH,
        receipt_directory=PROBE_RECEIPTS_DIR,
        journal=ClaimAttemptJournal(tmp_path / f"j_{tamper_kind}.json"),
    )
    event = bridge.load_synthetic_delivery_event(ev_path, commit_sha=ev_commit)
    res = bridge.process_delivery_event(event)
    assert res.outcome is expected_outcome
    assert res.receipt_commit_sha is None
    assert res.formal_execution_authorized is False
    assert res.formal_publish_authorized is False
    assert server.branches[ISOLATED_BRANCH] == ev_commit


def test_stage6_stop_gate_invariants() -> None:
    cfg = RuntimeSafetyConfig()
    assert cfg.production_enabled is False
    assert cfg.review_enabled is False
    assert cfg.publishing_enabled is False
    assert cfg.analytics_enabled is False
    with pytest.raises(PublishingDisabledError):
        cfg.assert_publishing_allowed()

    for forbidden_attr in (
        "invoke_antigravity",
        "start_worker",
        "run_scheduler",
        "publish_to_douyin",
        "wake_chatgpt_web_session",
    ):
        assert not hasattr(IsolatedReviewBridge, forbidden_attr)
