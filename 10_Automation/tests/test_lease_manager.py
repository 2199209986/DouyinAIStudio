"""Stage 5 Pre-Hardening & Persistent Lease Concurrency Control Tests (DY-DEV-001-05 V1.0).

Covers:
- Pre-hardening:
  1. Real dual-process OS race sharing one durable journal with different operation_ids.
  2. Crashed stale lockfile safe blocking (no blind delete) + auditable recovery.
  3. Same operation_id with unproven attribution staying UNKNOWN_FROZEN (never LOST_RACE).
  4. Fixed authoritative task_directory blocking cross-directory bypass + arbitrary custom
     non-mock transport requiring durable journal by default.
- Stage 5 Lease System:
  5. Lease creation (bound to claim commit without overwriting claim), renewal, safe release,
     and duplicate release rejection.
  6. Renewal CAS conflict handling (no overwrite, no blind retry).
  7. Expiry boundary, clock-skew safety margin (60s heartbeat / 300s TTL / 30s skew margin),
     and backward NTP clock drift monotonicity.
  8. Unsafe takeover denial (time-only, unconfirmed halt, unresolved ops, frozen journal).
  9. Safe takeover, monotonic Fencing Token increment, and partitioned zombie holder fenced out.
  10. Unknown commit timeout freeze, restart recovery, and explicit Operation-Id reconciliation.
  11. Corrupt/forged lease record fail-closed validation and post-restart recovery.
  12. Stage 5 stop-gate invariants (no GPT/AG auto-call, Worker, scheduler, or publishing).
"""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import pytest

from adapters.github_adapter import (
    GitHubAdapter,
    GitHubScopePolicy,
    GitHubTimeoutError,
    HttpResponse,
    compute_git_blob_sha,
    compute_sha256,
)
from core.claim_manager import (
    ClaimAttemptJournal,
    ClaimFrozenError,
    ClaimJournalError,
    ClaimJournalLockError,
    ClaimOutcome,
    IsolatedClaimManager,
    PendingClaimAttempt,
)
from core.lease_manager import (
    CANDIDATE_CLOCK_SKEW_MARGIN_SECONDS,
    CANDIDATE_HEARTBEAT_INTERVAL_SECONDS,
    CANDIDATE_LEASE_TTL_SECONDS,
    ClockRollbackError,
    IsolatedLeaseManager,
    LeaseExpiryState,
    LeaseOutcome,
    LeaseOwnershipError,
    LeaseRecordCorruptError,
    LeaseStateTransitionError,
    LeaseStatus,
    PriorHolderStatusCheck,
    SimulatedTakeoverEvidence,
    StaleFencingTokenError,
    generate_evidence_id,
)
from core.safety import PublishingDisabledError, RuntimeSafetyConfig
from core.task_manager import (
    TaskManager,
    TaskNamespace,
    TaskNamespaceViolationError,
    TaskVersionConflictError,
)
from tests.test_task_and_claim_manager import (
    ISOLATED_BRANCH,
    SIM_CLAIM_DIR,
    SIM_TASK_DIR,
    InMemoryGitHubServer,
    _make_adapter,
    _valid_engineering_task,
)

SIM_LEASE_DIR = "11_Tests/sandbox_probes/dy_dev_001_05_leases"
SIM_ARTIFACT_DIR = "11_Tests/sandbox_probes/dy_dev_001_05_artifacts"


class MutableClock:
    """Controllable simulated UTC clock for expiry boundary & clock-drift testing."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


def _seed_task_and_claim(
    server: InMemoryGitHubServer,
    journal_path: Path,
    *,
    task_id: str = "DY-DEV-905-01",
    revision: int = 1,
    owner_id: str = "executor-alpha",
) -> tuple[str, str]:
    """Seed a simulated task JSON and atomically claim it; returns (task_commit, claim_commit)."""
    t_bytes = _valid_engineering_task(task_id, revision=revision, status="PENDING")
    task_commit = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/{task_id}.task.json": t_bytes},
    )
    adapter = _make_adapter(server)
    tm = TaskManager(adapter)
    cand = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/{task_id}.task.json",
        commit_sha=task_commit,
        namespace=TaskNamespace.SIMULATED,
    )
    cm = IsolatedClaimManager(
        adapter,
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        task_directory=SIM_TASK_DIR,
        executor_id=owner_id,
        journal=ClaimAttemptJournal(journal_path),
    )
    res = cm.claim_task(cand)
    assert res.outcome is ClaimOutcome.CLAIMED
    assert res.claim_commit_sha is not None
    return task_commit, res.claim_commit_sha


# =====================================================================
# Pre-Hardening Tests (Items 1–10)
# =====================================================================


def test_pre_01_dual_process_shared_journal_race_blocks_different_op_ids(
    tmp_path: Path,
) -> None:
    """Spawn two real OS processes racing on the same claim_key with DIFFERENT operation_ids."""
    journal_file = tmp_path / "shared_dual_proc_journal.json"
    go_flag = tmp_path / "go.flag"
    auto_root = Path(__file__).resolve().parents[1]

    worker_code = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from core.claim_manager import ClaimAttemptJournal, ClaimFrozenError, PendingClaimAttempt

journal_path = Path(sys.argv[2])
go_flag = Path(sys.argv[3])
op_id = sys.argv[4]

j = ClaimAttemptJournal(journal_path, lock_timeout_seconds=5.0)
while not go_flag.exists():
    time.sleep(0.005)

attempt = PendingClaimAttempt(
    operation_id=op_id,
    claim_key="DY-DEV-905-99@r1",
    task_id="DY-DEV-905-99",
    revision=1,
    executor_id=f"proc-{op_id[-4:]}",
    claim_branch="test/dy-auto-001-03-probe",
    claim_path="11_Tests/sandbox_probes/dy_dev_001_04_claims/DY-DEV-905-99__rev1.claim.json",
    expected_branch_sha="a" * 40,
    payload_sha256="b" * 64,
    created_at="2026-12-25T05:00:00Z",
    state="PENDING_BEFORE_SEND",
)
try:
    j.check_and_record_pending(attempt, enforce_unfrozen_key=True)
    print(json.dumps({"op_id": op_id, "result": "REGISTERED"}))
except ClaimFrozenError as exc:
    print(json.dumps({"op_id": op_id, "result": "BLOCKED_FROZEN", "err": str(exc)}))
"""
    p1 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(auto_root), str(journal_file), str(go_flag), "op-dualproc-0001"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(auto_root), str(journal_file), str(go_flag), "op-dualproc-0002"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.2)
    go_flag.write_text("GO", encoding="utf-8")

    out1, err1 = p1.communicate(timeout=15)
    out2, err2 = p2.communicate(timeout=15)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2

    r1 = json.loads(out1.strip())
    r2 = json.loads(out2.strip())
    outcomes = sorted([r1["result"], r2["result"]])
    assert outcomes == ["BLOCKED_FROZEN", "REGISTERED"]

    # Durable journal MUST contain strictly ONE unresolved attempt
    final_j = ClaimAttemptJournal(journal_file)
    assert len(final_j.all_attempts()) == 1
    assert len(final_j.list_unresolved_attempts()) == 1


def test_pre_02_crashed_lockfile_blocks_blind_delete_and_recovers_auditably(
    tmp_path: Path,
) -> None:
    journal_file = tmp_path / "lock_recovery_journal.json"
    lock_file = Path(f"{journal_file}.lock")

    # 1. Corrupt lockfile blocks normal lock acquisition (NEVER blindly deleted!)
    lock_file.write_text("{corrupt lock", encoding="utf-8")
    j = ClaimAttemptJournal(journal_file, lock_timeout_seconds=0.1)
    with pytest.raises(ClaimJournalLockError, match="refusing blind lock deletion"):
        j.all_attempts()
    assert lock_file.exists()

    # Refuses corrupt lock recovery unless allow_corrupt_lock=True
    with pytest.raises(ClaimJournalLockError, match="allow_corrupt_lock=True"):
        j.recover_stale_lock(force_reason="investigated crash")

    # 2. Foreign-host lockfile MUST be refused (cannot verify remote PID liveness)
    lock_file.write_text(
        json.dumps({"pid": 999999, "hostname": "other-remote-host.invalid", "token": "tok-foreign"}),
        encoding="utf-8",
    )
    with pytest.raises(ClaimJournalLockError, match="foreign host"):
        j.recover_stale_lock(force_reason="attempt foreign recovery")
    assert lock_file.exists()

    # 3. Live local PID lockfile MUST be refused
    lock_file.write_text(
        json.dumps({"pid": os.getpid(), "hostname": socket.gethostname(), "token": "tok-alive"}),
        encoding="utf-8",
    )
    with pytest.raises(ClaimJournalLockError, match="still alive"):
        j.recover_stale_lock(force_reason="attempt live recovery")
    assert lock_file.exists()

    # 4. Confirmed-dead local PID recovers cleanly & writes auditable log BEFORE unlinking
    lock_file.write_text(
        json.dumps({"pid": 999991, "hostname": socket.gethostname(), "token": "tok-dead"}),
        encoding="utf-8",
    )
    rec = j.recover_stale_lock(
        force_reason="confirmed dead pid 999991 after crash",
        pid_checker=lambda pid: False,
    )
    assert rec.recovered is True
    assert rec.dead_pid == 999991
    assert not lock_file.exists()
    audit_log = Path(f"{journal_file}.lock_recovery.log")
    assert audit_log.is_file()
    audit_line = json.loads(audit_log.read_text(encoding="utf-8").strip())
    assert audit_line["dead_pid"] == 999991
    assert audit_line["lock_token"] == "tok-dead"
    # Journal is operational again after auditable recovery
    assert j.all_attempts() == ()


def test_pre_03_same_op_id_unproven_stays_unknown_not_lost_race(tmp_path: Path) -> None:
    server = InMemoryGitHubServer()
    t_bytes = _valid_engineering_task("DY-DEV-905-03", revision=1)
    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-905-03.task.json": t_bytes},
    )
    adapter = _make_adapter(server)
    cand = TaskManager(adapter).load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-905-03.task.json", commit_sha=h0, namespace=TaskNamespace.SIMULATED
    )

    # Hook: commit lands with SAME operation_id in JSON body, BUT duplicate Operation-Id
    # markers in commit message + return STALE_DATA so post-conflict reread sees same op_id
    # with unproven attribution -> MUST stay UNKNOWN_FROZEN (NEVER LOST_RACE)!
    def ambiguous_same_op_hook(
        srv: InMemoryGitHubServer, gql_input: dict[str, Any]
    ) -> HttpResponse:
        add = gql_input["fileChanges"]["additions"][0]
        body_op = gql_input["message"]["body"]
        srv.commit_files(
            ISOLATED_BRANCH,
            {add["path"]: base64.b64decode(add["contents"])},
            message=f"ambiguous\n\nOperation-Id: op-spoof-00000001\n{body_op}",
        )
        return InMemoryGitHubServer._json_resp(
            200,
            {"data": None, "errors": [{"type": "STALE_DATA", "message": "Expected branch to point to ..."}]},
        )

    server.gql_hook = ambiguous_same_op_hook
    j = ClaimAttemptJournal(tmp_path / "ambig_journal.json")
    cm = IsolatedClaimManager(
        adapter,
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        task_directory=SIM_TASK_DIR,
        executor_id="executor-ambig",
        journal=j,
    )
    res = cm.claim_task(cand, operation_id="op-same-unproven-001")
    assert res.outcome is ClaimOutcome.UNKNOWN_FROZEN
    assert res.frozen is True
    assert j.get("op-same-unproven-001").state == "UNKNOWN_FROZEN"


def test_pre_04_cross_directory_bypass_and_arbitrary_transport_durable_journal() -> None:
    server = InMemoryGitHubServer()
    alt_dir = "11_Tests/sandbox_probes/sneaky_alt_tasks"
    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_TASK_DIR}/DY-DEV-905-04_r2.task.json": _valid_engineering_task("DY-DEV-905-04", revision=2),
            f"{alt_dir}/DY-DEV-905-04_r1.task.json": _valid_engineering_task("DY-DEV-905-04", revision=1),
        },
    )
    adapter = _make_adapter(server)
    alt_cand = TaskManager(adapter).load_and_bind_task(
        f"{alt_dir}/DY-DEV-905-04_r1.task.json", commit_sha=h0, namespace=TaskNamespace.SIMULATED
    )
    cm = IsolatedClaimManager(
        adapter,
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        task_directory=SIM_TASK_DIR,
        executor_id="executor-dir-check",
    )
    # Candidate from sneaky_alt_tasks MUST be rejected against fixed task_directory!
    with pytest.raises(TaskNamespaceViolationError, match="Cross-directory bypass rejected"):
        cm.claim_task(alt_cand)

    # Any custom non-mock transport (not GhCli/Urllib!) MUST default-require durable journal
    class CustomUnknownTransport:
        def request(self, *args: Any, **kwargs: Any) -> HttpResponse:
            return HttpResponse(status_code=500, headers={}, body=b"{}")

    policy = GitHubScopePolicy(
        owner="2199209986",
        repo="DouyinAIStudio",
        allowed_read_branches=frozenset({"main", ISOLATED_BRANCH}),
        allowed_write_branches=frozenset({ISOLATED_BRANCH}),
        allowed_read_prefixes=("04_Production_Tasks/", "11_Tests/"),
        allowed_write_prefixes=("11_Tests/sandbox_probes/",),
    )
    custom_adapter = GitHubAdapter(policy, transport=CustomUnknownTransport())
    with pytest.raises(ClaimJournalError, match="durable file-backed"):
        IsolatedClaimManager(
            custom_adapter,
            claim_branch=ISOLATED_BRANCH,
            claim_directory=SIM_CLAIM_DIR,
            task_directory=SIM_TASK_DIR,
            executor_id="executor-custom-t",
        )
    with pytest.raises(ClaimJournalError, match="durable file-backed"):
        IsolatedLeaseManager(
            custom_adapter,
            coordination_branch=ISOLATED_BRANCH,
            task_directory=SIM_TASK_DIR,
            claim_directory=SIM_CLAIM_DIR,
            lease_directory=SIM_LEASE_DIR,
            executor_id="executor-custom-t",
        )


# =====================================================================
# Stage 5 Lease Lifecycle, Fencing, Clock Skew, Partition & Recovery Tests
# =====================================================================


def test_lease_01_create_renew_release_preserves_claim_history(tmp_path: Path) -> None:
    server = InMemoryGitHubServer()
    j_path = tmp_path / "lease_01.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-10", owner_id="executor-alpha")
    orig_claim_blob = compute_git_blob_sha(
        server.snapshots[claim_commit][f"{SIM_CLAIM_DIR}/DY-DEV-905-10__rev1.claim.json"]
    )

    clock = MutableClock(datetime(2026, 12, 25, 5, 0, 0, tzinfo=timezone.utc))
    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )

    # 1. Create epoch-1 lease (candidate 60s heartbeat / 300s TTL)
    res_create = lm.create_lease("DY-DEV-905-10", 1, claim_commit_sha=claim_commit)
    assert res_create.outcome is LeaseOutcome.CREATED
    assert res_create.lease_record is not None
    assert res_create.lease_record.epoch == 1
    assert res_create.lease_record.fencing_token == 1
    assert res_create.lease_record.heartbeat_interval_seconds == CANDIDATE_HEARTBEAT_INTERVAL_SECONDS
    assert res_create.lease_record.lease_ttl_seconds == CANDIDATE_LEASE_TTL_SECONDS
    assert res_create.lease_record.claim_commit_sha == claim_commit
    assert res_create.execution_triggered is False
    assert res_create.formal_execution_authorized is False

    # Duplicate create returns ALREADY_LEASED
    res_dup_create = lm.create_lease("DY-DEV-905-10", 1, claim_commit_sha=claim_commit)
    assert res_dup_create.outcome is LeaseOutcome.ALREADY_LEASED

    # 2. Heartbeat renew at +60s
    clock.advance(60)
    res_renew = lm.renew_lease("DY-DEV-905-10", 1, expected_epoch=1)
    assert res_renew.outcome is LeaseOutcome.RENEWED
    assert res_renew.lease_record is not None
    assert [e.action for e in res_renew.lease_record.audit_trail] == ["CREATE", "RENEW"]
    assert res_renew.lease_record.expires_at == "2026-12-25T05:06:00Z"

    # 3. Safe release at +120s
    clock.advance(60)
    res_rel = lm.release_lease("DY-DEV-905-10", 1, expected_epoch=1, reason="unit test done")
    assert res_rel.outcome is LeaseOutcome.RELEASED
    assert res_rel.lease_record is not None
    assert res_rel.lease_record.status == LeaseStatus.RELEASED.value
    assert [e.action for e in res_rel.lease_record.audit_trail] == ["CREATE", "RENEW", "RELEASE"]

    # 4. Duplicate release MUST be rejected!
    with pytest.raises(LeaseStateTransitionError, match="already in terminal"):
        lm.release_lease("DY-DEV-905-10", 1, expected_epoch=1)

    # 5. Original claim file MUST remain 100% untouched!
    final_head = server.branches[ISOLATED_BRANCH]
    assert (
        compute_git_blob_sha(server.snapshots[final_head][f"{SIM_CLAIM_DIR}/DY-DEV-905-10__rev1.claim.json"])
        == orig_claim_blob
    )


def test_lease_02_renewal_cas_conflict_no_overwrite(tmp_path: Path) -> None:
    server = InMemoryGitHubServer()
    j1 = tmp_path / "r_j1.json"
    j2 = tmp_path / "r_j2.json"
    _, claim_commit = _seed_task_and_claim(server, j1, task_id="DY-DEV-905-11", owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 5, 0, 0, tzinfo=timezone.utc))

    lm1 = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j1),
        clock=clock,
    )
    created = lm1.create_lease("DY-DEV-905-11", 1, claim_commit_sha=claim_commit)
    h_lease = created.lease_commit_sha
    assert h_lease is not None

    clock.advance(60)
    # First renewal advances branch HEAD
    r1 = lm1.renew_lease("DY-DEV-905-11", 1, expected_epoch=1, observed_branch_sha=h_lease)
    assert r1.outcome is LeaseOutcome.RENEWED
    head_after_r1 = server.branches[ISOLATED_BRANCH]

    # Competing stale-HEAD renewal from same owner hits CAS conflict without overwriting
    lm2 = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j2),
        clock=clock,
    )
    r2 = lm2.renew_lease("DY-DEV-905-11", 1, expected_epoch=1, observed_branch_sha=h_lease)
    assert r2.outcome is LeaseOutcome.CONFLICT_CAS
    assert r2.auto_retry_allowed is False
    assert server.branches[ISOLATED_BRANCH] == head_after_r1


def test_lease_03_expiry_boundary_and_clock_drift_safety_margin(tmp_path: Path) -> None:
    server = InMemoryGitHubServer()
    j_a = tmp_path / "drift_a.json"
    j_b = tmp_path / "drift_b.json"
    _, claim_commit = _seed_task_and_claim(server, j_a, task_id="DY-DEV-905-12", owner_id="executor-alpha")

    t0 = datetime(2026, 12, 25, 5, 0, 0, tzinfo=timezone.utc)
    clock_a = MutableClock(t0)
    clock_b = MutableClock(t0)

    lm_a = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_a),
        clock=clock_a,
    )
    lm_b = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-beta",
        journal=ClaimAttemptJournal(j_b),
        clock=clock_b,
    )
    res_c = lm_a.create_lease("DY-DEV-905-12", 1, claim_commit_sha=claim_commit)
    lease = res_c.lease_record
    assert lease is not None

    # Backward clock drift (-45s) MUST fail closed with ClockRollbackError (R1 P1-04)!
    clock_a.advance(-45)
    with pytest.raises(ClockRollbackError):
        lm_a.renew_lease("DY-DEV-905-12", 1, expected_epoch=1)

    # Restore valid forward clock (+60s from t0) -> renewal succeeds cleanly
    clock_a.now = t0 + timedelta(seconds=60)
    res_valid_renew = lm_a.renew_lease("DY-DEV-905-12", 1, expected_epoch=1)
    assert res_valid_renew.outcome is LeaseOutcome.RENEWED
    assert res_valid_renew.lease_record is not None
    lease = res_valid_renew.lease_record

    # Exact expiry boundary checks (TTL=300s from 05:01:00Z = 05:06:00Z, skew margin=30s -> 05:06:30Z)
    exp_dt = datetime.fromisoformat(lease.expires_at.replace("Z", "+00:00"))
    assert lm_b.evaluate_expiry(lease, now=exp_dt - timedelta(seconds=1)) is LeaseExpiryState.VALID
    assert lm_b.evaluate_expiry(lease, now=exp_dt) is LeaseExpiryState.EXPIRED_WITHIN_SKEW_MARGIN
    assert (
        lm_b.evaluate_expiry(
            lease, now=exp_dt + timedelta(seconds=CANDIDATE_CLOCK_SKEW_MARGIN_SECONDS - 1)
        )
        is LeaseExpiryState.EXPIRED_WITHIN_SKEW_MARGIN
    )
    assert (
        lm_b.evaluate_expiry(
            lease, now=exp_dt + timedelta(seconds=CANDIDATE_CLOCK_SKEW_MARGIN_SECONDS)
        )
        is LeaseExpiryState.EXPIRED_PAST_SKEW_MARGIN
    )

    # Renewal at exact expiry boundary is rejected
    clock_a.now = exp_dt
    with pytest.raises(LeaseStateTransitionError, match="expired"):
        lm_a.renew_lease("DY-DEV-905-12", 1, expected_epoch=1)

    # Takeover inside clock-skew safety margin MUST be denied even with valid simulated evidence!
    clock_b.now = exp_dt + timedelta(seconds=CANDIDATE_CLOCK_SKEW_MARGIN_SECONDS - 1)
    cur_head = server.branches[ISOLATED_BRANCH]
    res_skew_denied = lm_b.takeover_lease_simulated(
        "DY-DEV-905-12",
        1,
        expected_prior_owner="executor-alpha",
        expected_prior_epoch=1,
        simulated_evidence=SimulatedTakeoverEvidence(
            evidence_id=generate_evidence_id(),
            task_id="DY-DEV-905-12",
            revision=1,
            prior_lease_id=lease.lease_id,
            prior_owner_id="executor-alpha",
            prior_epoch=1,
            fixed_head_oid=cur_head,
            evidence_source="sim-skew-check",
            issued_at=clock_b.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            expires_at=(clock_b.now + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    )
    assert res_skew_denied.outcome is LeaseOutcome.TAKEOVER_DENIED_UNSAFE
    assert "EXPIRED_WITHIN_SKEW_MARGIN" in res_skew_denied.detail


def test_lease_04_unsafe_takeover_denied_without_prior_status_or_with_unresolved_ops(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    j_shared = tmp_path / "takeover_unsafe.json"
    _, claim_commit = _seed_task_and_claim(server, j_shared, task_id="DY-DEV-905-13", owner_id="executor-alpha")

    t0 = datetime(2026, 12, 25, 5, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(t0)
    lm_a = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_shared),
        clock=clock,
    )
    lm_b = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-beta",
        journal=ClaimAttemptJournal(j_shared),
        clock=clock,
    )
    lm_a.create_lease("DY-DEV-905-13", 1, claim_commit_sha=claim_commit)
    head_before = server.branches[ISOLATED_BRANCH]

    # Advance well past TTL + skew margin (400s)
    clock.advance(400)

    # 1. Missing prior_status_evidence -> DENIED (cannot take over on time alone!)
    d1 = lm_b.takeover_lease(
        "DY-DEV-905-13", 1, expected_prior_owner="executor-alpha", expected_prior_epoch=1, prior_status_evidence=None
    )
    assert d1.outcome is LeaseOutcome.TAKEOVER_DENIED_UNSAFE
    assert d1.frozen is True

    # 2. Unconfirmed execution halt -> DENIED
    d2 = lm_b.takeover_lease(
        "DY-DEV-905-13",
        1,
        expected_prior_owner="executor-alpha",
        expected_prior_epoch=1,
        prior_status_evidence=PriorHolderStatusCheck(
            prior_owner_id="executor-alpha",
            prior_epoch=1,
            execution_halted_confirmed=False,
            no_unresolved_operations_confirmed=True,
            evidence_source="heartbeat-missing-only",
        ),
    )
    assert d2.outcome is LeaseOutcome.TAKEOVER_DENIED_UNSAFE
    assert d2.frozen is True

    # 3. Unconfirmed unresolved operations -> DENIED
    d3 = lm_b.takeover_lease(
        "DY-DEV-905-13",
        1,
        expected_prior_owner="executor-alpha",
        expected_prior_epoch=1,
        prior_status_evidence=PriorHolderStatusCheck(
            prior_owner_id="executor-alpha",
            prior_epoch=1,
            execution_halted_confirmed=True,
            no_unresolved_operations_confirmed=False,
            evidence_source="unknown-inflight",
        ),
    )
    assert d3.outcome is LeaseOutcome.TAKEOVER_DENIED_UNSAFE
    assert server.branches[ISOLATED_BRANCH] == head_before

    # 4. Unresolved local journal intent blocks takeover with ClaimFrozenError
    j_obj = ClaimAttemptJournal(j_shared)
    j_obj.check_and_record_pending(
        PendingClaimAttempt(
            operation_id="op-unresolved-lease-01",
            claim_key="lease::DY-DEV-905-13@r1",
            task_id="DY-DEV-905-13",
            revision=1,
            executor_id="executor-alpha",
            claim_branch=ISOLATED_BRANCH,
            claim_path=f"{SIM_LEASE_DIR}/DY-DEV-905-13__rev1.lease.json",
            expected_branch_sha=head_before,
            payload_sha256="c" * 64,
            created_at="2026-12-25T05:01:00Z",
            state="UNKNOWN_FROZEN",
        )
    )
    with pytest.raises(ClaimFrozenError):
        lm_b.takeover_lease(
            "DY-DEV-905-13",
            1,
            expected_prior_owner="executor-alpha",
            expected_prior_epoch=1,
            prior_status_evidence=PriorHolderStatusCheck(
                prior_owner_id="executor-alpha",
                prior_epoch=1,
                execution_halted_confirmed=True,
                no_unresolved_operations_confirmed=True,
                evidence_source="operator-audit",
            ),
        )


def test_lease_05_safe_takeover_monotonic_token_and_zombie_holder_rejected(
    tmp_path: Path,
) -> None:
    """Simulates network partition: holder A paused -> B takes over epoch 2 -> zombie A fenced out!"""
    server = InMemoryGitHubServer()
    j_a = tmp_path / "part_a.json"
    j_b = tmp_path / "part_b.json"
    _, claim_commit = _seed_task_and_claim(server, j_a, task_id="DY-DEV-905-14", owner_id="executor-alpha")

    t0 = datetime(2026, 12, 25, 5, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(t0)

    lm_a = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_a),
        clock=clock,
    )
    lm_b = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-beta",
        journal=ClaimAttemptJournal(j_b),
        clock=clock,
    )

    c1 = lm_a.create_lease("DY-DEV-905-14", 1, claim_commit_sha=claim_commit)
    assert c1.lease_record is not None and c1.lease_record.fencing_token == 1

    # Holder A performs fenced isolated write with valid token 1 into task-bound artifact subpath
    task_artifact_path = f"{SIM_ARTIFACT_DIR}/DY-DEV-905-14__rev1/step1.txt"
    w1 = lm_a.fenced_isolated_write(
        "DY-DEV-905-14",
        1,
        fencing_token=1,
        artifact_path=task_artifact_path,
        content_bytes=b"epoch 1 harmless output\n",
    )
    assert w1.outcome is LeaseOutcome.WRITTEN
    assert w1.fencing_token == 1

    # Network partition / pause: 360s elapses (> 300s TTL + 30s skew margin)
    clock.advance(360)

    # Holder B performs isolated simulated takeover with bound one-time SimulatedTakeoverEvidence
    cur_head = server.branches[ISOLATED_BRANCH]
    tk = lm_b.takeover_lease_simulated(
        "DY-DEV-905-14",
        1,
        expected_prior_owner="executor-alpha",
        expected_prior_epoch=1,
        simulated_evidence=SimulatedTakeoverEvidence(
            evidence_id=generate_evidence_id(),
            task_id="DY-DEV-905-14",
            revision=1,
            prior_lease_id=c1.lease_record.lease_id,
            prior_owner_id="executor-alpha",
            prior_epoch=1,
            fixed_head_oid=cur_head,
            evidence_source="simulated-isolated-process-halt",
            issued_at=clock.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            expires_at=(clock.now + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    )
    assert tk.outcome is LeaseOutcome.TAKEN_OVER
    assert tk.lease_record is not None
    assert tk.lease_record.epoch == 2
    assert tk.lease_record.fencing_token == 2
    assert tk.lease_record.previous_epoch == 1
    assert tk.lease_record.previous_lease_id == c1.lease_record.lease_id
    assert [e.action for e in tk.lease_record.audit_trail] == ["CREATE", "TAKEOVER"]

    # Partition heals: ZOMBIE Holder A wakes up still holding stale fencing_token=1!
    with pytest.raises(StaleFencingTokenError):
        lm_a.renew_lease("DY-DEV-905-14", 1, expected_epoch=1)
    with pytest.raises(StaleFencingTokenError):
        lm_a.release_lease("DY-DEV-905-14", 1, expected_epoch=1)
    with pytest.raises(StaleFencingTokenError):
        lm_a.fenced_isolated_write(
            "DY-DEV-905-14",
            1,
            fencing_token=1,
            artifact_path=task_artifact_path,
            content_bytes=b"ZOMBIE OVERWRITE ATTEMPT\n",
        )
    # Wrong owner presenting token 2 MUST also be rejected with LeaseOwnershipError!
    with pytest.raises(LeaseOwnershipError):
        lm_a.fenced_isolated_write(
            "DY-DEV-905-14",
            1,
            fencing_token=2,
            artifact_path=task_artifact_path,
            content_bytes=b"IMPERSONATION ATTEMPT\n",
        )

    # New owner B with valid monotonic fencing_token=2 succeeds!
    w2 = lm_b.fenced_isolated_write(
        "DY-DEV-905-14",
        1,
        fencing_token=2,
        artifact_path=task_artifact_path,
        content_bytes=b"epoch 2 authoritative output\n",
    )
    assert w2.outcome is LeaseOutcome.WRITTEN
    assert w2.fencing_token == 2
    assert w2.execution_triggered is False


def test_lease_06_unknown_commit_freeze_restart_and_reconcile(tmp_path: Path) -> None:
    server = InMemoryGitHubServer()
    j_path = tmp_path / "lease_timeout.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-15", owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 5, 0, 0, tzinfo=timezone.utc))

    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    lm.create_lease("DY-DEV-905-15", 1, claim_commit_sha=claim_commit)
    clock.advance(60)

    # Commit succeeds on GitHub server, then client experiences network timeout!
    def commit_then_timeout(srv: InMemoryGitHubServer, gql_input: dict[str, Any]) -> HttpResponse:
        add = gql_input["fileChanges"]["additions"][0]
        msg = f"{gql_input['message']['headline']}\n\n{gql_input['message']['body']}"
        srv.commit_files(ISOLATED_BRANCH, {add["path"]: base64.b64decode(add["contents"])}, message=msg)
        raise GitHubTimeoutError("Simulated timeout after server committed renewal")

    server.gql_hook = commit_then_timeout
    res_unk = lm.renew_lease("DY-DEV-905-15", 1, expected_epoch=1, operation_id="op-lease-unk-0001")
    assert res_unk.outcome is LeaseOutcome.UNKNOWN_FROZEN
    assert res_unk.frozen is True
    assert res_unk.auto_retry_allowed is False

    # Restart with fresh IsolatedLeaseManager reloading durable journal -> STILL FROZEN!
    server.gql_hook = None
    lm_restarted = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    with pytest.raises(ClaimFrozenError):
        lm_restarted.renew_lease("DY-DEV-905-15", 1, expected_epoch=1)

    # Reconcile proves exact standalone Operation-Id committed
    rec = lm_restarted.reconcile_frozen_lease("op-lease-unk-0001")
    assert rec.outcome is LeaseOutcome.VERIFIED_BY_OP_ID
    assert rec.frozen is False
    assert rec.lease_record is not None
    assert rec.lease_record.operation_id == "op-lease-unk-0001"


def test_lease_07_corrupt_lease_record_fail_closed_and_restart_recovery(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    j_path = tmp_path / "lease_corrupt.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-16", owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 5, 0, 0, tzinfo=timezone.utc))

    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    res_c = lm.create_lease("DY-DEV-905-16", 1, claim_commit_sha=claim_commit)
    assert res_c.lease_record is not None

    # Clean restart recovers valid lease strictly
    lm_clean = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        executor_id="executor-audit",
        journal=ClaimAttemptJournal(tmp_path / "audit_j.json"),
        clock=clock,
    )
    recovered = lm_clean.recover_all_leases()
    assert len(recovered) == 1
    assert recovered[0].record.lease_id == res_c.lease_record.lease_id

    # Inject a forged lease record with mismatched fencing_token != epoch -> fail closed!
    bad_dict = json.loads(res_c.lease_record.to_json_bytes().decode("utf-8"))
    bad_dict["fencing_token"] = 99
    h_bad = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_LEASE_DIR}/DY-DEV-905-16__rev1.lease.json": json.dumps(bad_dict).encode("utf-8")},
    )
    with pytest.raises(LeaseRecordCorruptError, match="fencing_token"):
        lm_clean.recover_all_leases(ref=h_bad)


def test_lease_08_stage5_stop_gate_invariants() -> None:
    cfg = RuntimeSafetyConfig()
    assert cfg.production_enabled is False
    assert cfg.review_enabled is False
    assert cfg.publishing_enabled is False
    assert cfg.analytics_enabled is False
    with pytest.raises(PublishingDisabledError):
        cfg.assert_publishing_allowed()

    for forbidden_attr in (
        "invoke_chatgpt",
        "invoke_antigravity",
        "start_worker",
        "run_scheduler",
        "publish_to_douyin",
    ):
        assert not hasattr(IsolatedLeaseManager, forbidden_attr)


# =====================================================================
# DY-DEV-001-05-R1 V1.0 Security Hardening & Fault Injection Tests
# =====================================================================


def test_r1_p0_01_artifact_write_timeout_freeze_blocks_all_task_ops_and_reconciles(
    tmp_path: Path,
) -> None:
    """Artifact write commits on server then response times out -> freezes claim/lease/artifact -> restart reconciles."""
    server = InMemoryGitHubServer()
    j_path = tmp_path / "r1_art_timeout.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-50", owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc))

    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    lm.create_lease("DY-DEV-905-50", 1, claim_commit_sha=claim_commit)

    def commit_then_timeout(srv: InMemoryGitHubServer, gql_input: dict[str, Any]) -> HttpResponse:
        add = gql_input["fileChanges"]["additions"][0]
        msg = f"{gql_input['message']['headline']}\n\n{gql_input['message']['body']}"
        srv.commit_files(ISOLATED_BRANCH, {add["path"]: base64.b64decode(add["contents"])}, message=msg)
        raise GitHubTimeoutError("Timeout after artifact committed on GitHub")

    server.gql_hook = commit_then_timeout
    art_path = f"{SIM_ARTIFACT_DIR}/DY-DEV-905-50__rev1/out.txt"
    res = lm.fenced_isolated_write(
        "DY-DEV-905-50",
        1,
        fencing_token=1,
        artifact_path=art_path,
        content_bytes=b"artifact committed before timeout\n",
        operation_id="op-r1-art-timeout-01",
    )
    assert res.outcome is LeaseOutcome.UNKNOWN_FROZEN
    assert res.frozen is True
    assert res.auto_retry_allowed is False

    # Unified freeze scope: while artifact op is UNKNOWN_FROZEN, new artifact write, renew, AND release are ALL blocked!
    server.gql_hook = None
    with pytest.raises(ClaimFrozenError, match="artifact"):
        lm.fenced_isolated_write(
            "DY-DEV-905-50",
            1,
            fencing_token=1,
            artifact_path=art_path,
            content_bytes=b"retry while frozen\n",
        )
    with pytest.raises(ClaimFrozenError, match="artifact"):
        lm.renew_lease("DY-DEV-905-50", 1, expected_epoch=1)
    with pytest.raises(ClaimFrozenError, match="artifact"):
        lm.release_lease("DY-DEV-905-50", 1, expected_epoch=1)

    # Restart with brand-new IsolatedLeaseManager reloading durable journal -> STILL frozen, then reconciles!
    lm_restarted = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    with pytest.raises(ClaimFrozenError):
        lm_restarted.fenced_isolated_write(
            "DY-DEV-905-50", 1, fencing_token=1, artifact_path=art_path, content_bytes=b"after restart\n"
        )

    rec = lm_restarted.reconcile_frozen_artifact_write("op-r1-art-timeout-01")
    assert rec.outcome is LeaseOutcome.VERIFIED_BY_OP_ID
    assert rec.frozen is False
    assert rec.commit_sha is not None
    assert rec.auto_retry_allowed is False


def test_r1_p0_01_artifact_crash_before_send_after_send_and_readback_failure(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    j_path = tmp_path / "r1_art_crash.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-51", owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc))

    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    lm.create_lease("DY-DEV-905-51", 1, claim_commit_sha=claim_commit)
    art_path = f"{SIM_ARTIFACT_DIR}/DY-DEV-905-51__rev1/crash.txt"

    # A. Process crash right after PENDING_BEFORE_SEND (before remote commit lands) -> frozen after restart!
    def crash_before_commit(srv: InMemoryGitHubServer, gql_input: dict[str, Any]) -> HttpResponse:
        raise SystemExit("Sudden crash before GraphQL completes")

    server.gql_hook = crash_before_commit
    with pytest.raises(SystemExit):
        lm.fenced_isolated_write(
            "DY-DEV-905-51",
            1,
            fencing_token=1,
            artifact_path=art_path,
            content_bytes=b"crash before commit\n",
            operation_id="op-r1-art-crash-001",
        )

    server.gql_hook = None
    lm_restart = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    with pytest.raises(ClaimFrozenError, match="PENDING_BEFORE_SEND"):
        lm_restart.renew_lease("DY-DEV-905-51", 1, expected_epoch=1)

    # Reconciling unchanged HEAD keeps it UNKNOWN_FROZEN (may still be in-flight!)
    rec_inflight = lm_restart.reconcile_frozen_artifact_write("op-r1-art-crash-001")
    assert rec_inflight.outcome is LeaseOutcome.UNKNOWN_FROZEN
    assert rec_inflight.frozen is True

    # B. Remote read-back failure on separate task -> UNKNOWN_FROZEN
    j_rb = tmp_path / "r1_art_rb.json"
    _, cc2 = _seed_task_and_claim(server, j_rb, task_id="DY-DEV-905-52", owner_id="executor-alpha")
    lm2 = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_rb),
        clock=clock,
    )
    lm2.create_lease("DY-DEV-905-52", 1, claim_commit_sha=cc2)

    def bad_readback(srv: InMemoryGitHubServer, gql_input: dict[str, Any]) -> HttpResponse:
        add = gql_input["fileChanges"]["additions"][0]
        oid = srv.commit_files(
            ISOLATED_BRANCH, {add["path"]: b"corrupted bytes"}, message="stripped op id"
        )
        return InMemoryGitHubServer._json_resp(
            200, {"data": {"createCommitOnBranch": {"commit": {"oid": oid, "message": "stripped"}}}}
        )

    server.gql_hook = bad_readback
    res_rb = lm2.fenced_isolated_write(
        "DY-DEV-905-52",
        1,
        fencing_token=1,
        artifact_path=f"{SIM_ARTIFACT_DIR}/DY-DEV-905-52__rev1/rb.txt",
        content_bytes=b"expected bytes\n",
        operation_id="op-r1-art-rb-00001",
    )
    assert res_rb.outcome is LeaseOutcome.UNKNOWN_FROZEN
    assert res_rb.frozen is True
    assert ClaimAttemptJournal(j_rb).get("op-r1-art-rb-00001").state == "UNKNOWN_FROZEN"


def test_r1_p0_02_takeover_evidence_raw_bool_expired_mismatched_and_replay_rejected(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    j_path = tmp_path / "r1_evidence.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-55", owner_id="executor-alpha")
    t0 = datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(t0)

    lm_a = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    lm_b = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-beta",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    c1 = lm_a.create_lease("DY-DEV-905-55", 1, claim_commit_sha=claim_commit)
    assert c1.lease_record is not None
    head1 = server.branches[ISOLATED_BRANCH]
    clock.advance(400)  # well past TTL + skew margin

    # 1. Raw boolean PriorHolderStatusCheck MUST be rejected!
    raw_denied = lm_b.takeover_lease(
        "DY-DEV-905-55",
        1,
        expected_prior_owner="executor-alpha",
        expected_prior_epoch=1,
        prior_status_evidence=PriorHolderStatusCheck(
            prior_owner_id="executor-alpha",
            prior_epoch=1,
            execution_halted_confirmed=True,
            no_unresolved_operations_confirmed=True,
            evidence_source="raw-bool-claim",
        ),
    )
    assert raw_denied.outcome is LeaseOutcome.TAKEOVER_DENIED_UNSAFE
    assert raw_denied.frozen is True

    # 2. Expired SimulatedTakeoverEvidence MUST be rejected!
    exp_ev = SimulatedTakeoverEvidence(
        evidence_id="ev-expired-000001",
        task_id="DY-DEV-905-55",
        revision=1,
        prior_lease_id=c1.lease_record.lease_id,
        prior_owner_id="executor-alpha",
        prior_epoch=1,
        fixed_head_oid=head1,
        evidence_source="sim-audit",
        issued_at=(clock.now - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=(clock.now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    res_exp = lm_b.takeover_lease_simulated(
        "DY-DEV-905-55", 1, expected_prior_owner="executor-alpha", expected_prior_epoch=1, simulated_evidence=exp_ev
    )
    assert res_exp.outcome is LeaseOutcome.TAKEOVER_DENIED_UNSAFE
    assert "expired" in res_exp.detail.lower()

    # 3. Mismatched fixed_head_oid or prior_lease_id MUST be rejected!
    wrong_head_ev = SimulatedTakeoverEvidence(
        evidence_id="ev-wronghead-0001",
        task_id="DY-DEV-905-55",
        revision=1,
        prior_lease_id=c1.lease_record.lease_id,
        prior_owner_id="executor-alpha",
        prior_epoch=1,
        fixed_head_oid="f" * 40,
        evidence_source="sim-audit",
        issued_at=clock.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=(clock.now + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    res_wh = lm_b.takeover_lease_simulated(
        "DY-DEV-905-55", 1, expected_prior_owner="executor-alpha", expected_prior_epoch=1, simulated_evidence=wrong_head_ev
    )
    assert res_wh.outcome is LeaseOutcome.TAKEOVER_DENIED_UNSAFE
    assert "binding mismatch" in res_wh.detail.lower()

    # 4. Valid one-time SimulatedTakeoverEvidence succeeds -> REPLAY of same evidence_id MUST fail even after restart!
    one_time_ev = SimulatedTakeoverEvidence(
        evidence_id="ev-onetime-000001",
        task_id="DY-DEV-905-55",
        revision=1,
        prior_lease_id=c1.lease_record.lease_id,
        prior_owner_id="executor-alpha",
        prior_epoch=1,
        fixed_head_oid=head1,
        evidence_source="sim-isolated-audit",
        issued_at=clock.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=(clock.now + timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    res_ok = lm_b.takeover_lease_simulated(
        "DY-DEV-905-55", 1, expected_prior_owner="executor-alpha", expected_prior_epoch=1, simulated_evidence=one_time_ev
    )
    assert res_ok.outcome is LeaseOutcome.TAKEN_OVER
    assert res_ok.lease_record is not None
    head2 = server.branches[ISOLATED_BRANCH]

    # Advance past epoch-2 expiry and attempt to REPLAY the exact same evidence_id after restart!
    clock.advance(400)
    lm_c_restart = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-gamma",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    replayed_ev = SimulatedTakeoverEvidence(
        evidence_id="ev-onetime-000001",  # REPLAYED one-time nonce!
        task_id="DY-DEV-905-55",
        revision=1,
        prior_lease_id=res_ok.lease_record.lease_id,
        prior_owner_id="executor-beta",
        prior_epoch=2,
        fixed_head_oid=head2,
        evidence_source="sim-isolated-audit",
        issued_at=clock.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=(clock.now + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    res_replay = lm_c_restart.takeover_lease_simulated(
        "DY-DEV-905-55", 1, expected_prior_owner="executor-beta", expected_prior_epoch=2, simulated_evidence=replayed_ev
    )
    assert res_replay.outcome is LeaseOutcome.TAKEOVER_DENIED_UNSAFE
    assert "replay" in res_replay.detail.lower()


def test_r1_p1_03_higher_revision_blocks_renew_takeover_and_write_but_allows_controlled_release(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    j_path = tmp_path / "r1_higher_rev.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-60", revision=1, owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc))

    lm_a = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    c1 = lm_a.create_lease("DY-DEV-905-60", 1, claim_commit_sha=claim_commit)
    assert c1.lease_record is not None

    # Publish higher revision 2 into authoritative SIM_TASK_DIR!
    server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-905-60_r2.task.json": _valid_engineering_task("DY-DEV-905-60", revision=2)},
    )
    clock.advance(60)

    # 1. Renew on obsolete rev 1 MUST be rejected!
    with pytest.raises(TaskVersionConflictError, match="superseded by newer published revision 2"):
        lm_a.renew_lease("DY-DEV-905-60", 1, expected_epoch=1)

    # 2. Fenced artifact write on obsolete rev 1 MUST be rejected!
    with pytest.raises(TaskVersionConflictError, match="superseded by newer published revision 2"):
        lm_a.fenced_isolated_write(
            "DY-DEV-905-60",
            1,
            fencing_token=1,
            artifact_path=f"{SIM_ARTIFACT_DIR}/DY-DEV-905-60__rev1/late.txt",
            content_bytes=b"obsolete rev write\n",
        )

    # 3. Takeover on obsolete rev 1 MUST be rejected!
    clock.advance(360)
    lm_b = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-beta",
        journal=ClaimAttemptJournal(tmp_path / "r1_hr_b.json"),
        clock=clock,
    )
    with pytest.raises(TaskVersionConflictError, match="superseded by newer published revision 2"):
        lm_b.takeover_lease_simulated(
            "DY-DEV-905-60",
            1,
            expected_prior_owner="executor-alpha",
            expected_prior_epoch=1,
            simulated_evidence=SimulatedTakeoverEvidence(
                evidence_id=generate_evidence_id(),
                task_id="DY-DEV-905-60",
                revision=1,
                prior_lease_id=c1.lease_record.lease_id,
                prior_owner_id="executor-alpha",
                prior_epoch=1,
                fixed_head_oid=server.branches[ISOLATED_BRANCH],
                evidence_source="sim-audit",
                issued_at=clock.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                expires_at=(clock.now + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )

    # 4. Controlled halt & release of obsolete rev 1 IS ALLOWED and records superseding rev 2!
    rel = lm_a.release_lease("DY-DEV-905-60", 1, expected_epoch=1, reason="halting obsolete rev 1")
    assert rel.outcome is LeaseOutcome.RELEASED
    assert rel.lease_record is not None
    assert "obsolete_revision_superseded_by_r2" in rel.lease_record.audit_trail[-1].detail


def test_r1_p1_03_cross_task_artifact_overwrite_and_claim_mutation_rejected(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    j_path = tmp_path / "r1_cross_art.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-61", revision=1, owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc))

    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    lm.create_lease("DY-DEV-905-61", 1, claim_commit_sha=claim_commit)

    # Cross-task artifact path (trying to overwrite DY-DEV-905-99's artifact!) -> REJECTED
    with pytest.raises(TaskNamespaceViolationError, match="Cross-task or out-of-bounds"):
        lm.fenced_isolated_write(
            "DY-DEV-905-61",
            1,
            fencing_token=1,
            artifact_path=f"{SIM_ARTIFACT_DIR}/DY-DEV-905-99__rev1/victim.txt",
            content_bytes=b"overwrite another task\n",
        )

    # Out-of-bounds artifact directory -> REJECTED
    with pytest.raises(TaskNamespaceViolationError, match="Cross-task or out-of-bounds"):
        lm.fenced_isolated_write(
            "DY-DEV-905-61",
            1,
            fencing_token=1,
            artifact_path="11_Tests/sandbox_probes/other_dir/escape.txt",
            content_bytes=b"escape\n",
        )

    # Mutating original claim record on branch causes fenced write & renew to fail closed!
    orig_claim = json.loads(
        server.snapshots[server.branches[ISOLATED_BRANCH]][
            f"{SIM_CLAIM_DIR}/DY-DEV-905-61__rev1.claim.json"
        ].decode("utf-8")
    )
    orig_claim["executor_id"] = "executor-tampered"
    server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_CLAIM_DIR}/DY-DEV-905-61__rev1.claim.json": json.dumps(orig_claim).encode("utf-8")},
    )
    with pytest.raises(TaskVersionConflictError, match="Original claim record binding changed"):
        lm.fenced_isolated_write(
            "DY-DEV-905-61",
            1,
            fencing_token=1,
            artifact_path=f"{SIM_ARTIFACT_DIR}/DY-DEV-905-61__rev1/out.txt",
            content_bytes=b"after claim tamper\n",
        )


def test_r1_p1_04_concurrent_stale_lock_recovery_never_deletes_new_live_lock(
    tmp_path: Path,
) -> None:
    journal_file = tmp_path / "conc_lock_rec.json"
    lock_file = Path(f"{journal_file}.lock")
    dead_meta = json.dumps(
        {"pid": 999988, "hostname": socket.gethostname(), "token": "tok-dead-old"}
    )
    new_live_meta = json.dumps(
        {"pid": os.getpid(), "hostname": socket.gethostname(), "token": "tok-brand-new-live"}
    )
    lock_file.write_text(dead_meta, encoding="utf-8")

    # Simulate another process recovering dead lock AND acquiring a brand-new live lock right before quarantine!
    def replace_with_new_live_lock() -> None:
        lock_file.write_text(new_live_meta, encoding="utf-8")

    j = ClaimAttemptJournal(journal_file)
    with pytest.raises(ClaimJournalLockError, match="changed concurrently"):
        j.recover_stale_lock(
            force_reason="concurrent stale recovery race test",
            pid_checker=lambda pid: False,
            on_before_rename_hook=replace_with_new_live_lock,
        )

    # Brand-new live lock MUST remain completely untouched!
    assert lock_file.exists()
    assert json.loads(lock_file.read_text(encoding="utf-8"))["token"] == "tok-brand-new-live"


def test_r1_p1_04_clock_rollback_rejected_across_all_lease_ops(tmp_path: Path) -> None:
    server = InMemoryGitHubServer()
    j_path = tmp_path / "r1_clock_rb.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-65", owner_id="executor-alpha")
    t0 = datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(t0)

    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    c1 = lm.create_lease("DY-DEV-905-65", 1, claim_commit_sha=claim_commit)
    assert c1.lease_record is not None

    # Roll clock backward by 10 seconds before issued_at -> ALL operations MUST raise ClockRollbackError!
    clock.advance(-10)
    with pytest.raises(ClockRollbackError):
        lm.renew_lease("DY-DEV-905-65", 1, expected_epoch=1)
    with pytest.raises(ClockRollbackError):
        lm.release_lease("DY-DEV-905-65", 1, expected_epoch=1)
    with pytest.raises(ClockRollbackError):
        lm.fenced_isolated_write(
            "DY-DEV-905-65",
            1,
            fencing_token=1,
            artifact_path=f"{SIM_ARTIFACT_DIR}/DY-DEV-905-65__rev1/out.txt",
            content_bytes=b"rolled back clock\n",
        )
    with pytest.raises(ClockRollbackError):
        lm.takeover_lease_simulated(
            "DY-DEV-905-65",
            1,
            expected_prior_owner="executor-alpha",
            expected_prior_epoch=1,
            simulated_evidence=None,
        )


@pytest.mark.parametrize(
    "corrupt_case",
    [
        "duplicate_op_id_in_trail",
        "timestamp_regression",
        "action_after_release",
        "renew_changes_owner",
        "takeover_skips_epoch",
        "status_mismatch_final_action",
        "first_action_not_create",
    ],
)
def test_r1_p1_04_semantic_lease_audit_trail_corruption_rejected(
    tmp_path: Path, corrupt_case: str
) -> None:
    """Tests structurally schema-valid lease JSONs with semantically forged/corrupt audit_trail histories."""
    server = InMemoryGitHubServer()
    j_path = tmp_path / f"sem_{corrupt_case}.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-70", owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc))

    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    res = lm.create_lease("DY-DEV-905-70", 1, claim_commit_sha=claim_commit)
    assert res.lease_record is not None
    doc = json.loads(res.lease_record.to_json_bytes().decode("utf-8"))
    e1 = dict(doc["audit_trail"][0])

    if corrupt_case == "duplicate_op_id_in_trail":
        e2 = dict(e1, seq=2, action="RENEW", timestamp="2026-12-25T06:01:00Z")
        doc["audit_trail"] = [e1, e2]
        doc["last_heartbeat_at"] = "2026-12-25T06:01:00Z"
    elif corrupt_case == "timestamp_regression":
        e2 = dict(e1, seq=2, action="RENEW", operation_id="op-sem-reg-00001", timestamp="2026-12-25T05:59:00Z")
        doc["audit_trail"] = [e1, e2]
        doc["operation_id"] = "op-sem-reg-00001"
        doc["last_heartbeat_at"] = "2026-12-25T05:59:00Z"
    elif corrupt_case == "action_after_release":
        e2 = dict(e1, seq=2, action="RELEASE", operation_id="op-sem-rel-00001", timestamp="2026-12-25T06:01:00Z")
        e3 = dict(e1, seq=3, action="RENEW", operation_id="op-sem-ren-00002", timestamp="2026-12-25T06:02:00Z")
        doc["audit_trail"] = [e1, e2, e3]
        doc["operation_id"] = "op-sem-ren-00002"
        doc["last_heartbeat_at"] = "2026-12-25T06:02:00Z"
    elif corrupt_case == "renew_changes_owner":
        e2 = dict(e1, seq=2, action="RENEW", owner_id="executor-hijack", operation_id="op-sem-own-00001", timestamp="2026-12-25T06:01:00Z")
        doc["audit_trail"] = [e1, e2]
        doc["owner_id"] = "executor-hijack"
        doc["operation_id"] = "op-sem-own-00001"
        doc["last_heartbeat_at"] = "2026-12-25T06:01:00Z"
    elif corrupt_case == "takeover_skips_epoch":
        e2 = dict(e1, seq=2, action="TAKEOVER", epoch=3, fencing_token=3, lease_id="lease-skip00000003", owner_id="executor-beta", operation_id="op-sem-skp-00001", timestamp="2026-12-25T06:10:00Z")
        doc["audit_trail"] = [e1, e2]
        doc["epoch"] = 3
        doc["fencing_token"] = 3
        doc["previous_epoch"] = 2
        doc["previous_lease_id"] = e1["lease_id"]
        doc["lease_id"] = "lease-skip00000003"
        doc["owner_id"] = "executor-beta"
        doc["operation_id"] = "op-sem-skp-00001"
        doc["issued_at"] = "2026-12-25T06:10:00Z"
        doc["last_heartbeat_at"] = "2026-12-25T06:10:00Z"
        doc["expires_at"] = "2026-12-25T06:15:00Z"
    elif corrupt_case == "status_mismatch_final_action":
        doc["status"] = "RELEASED"  # final audit action is still CREATE!
    elif corrupt_case == "first_action_not_create":
        doc["audit_trail"] = [dict(e1, action="RENEW")]

    h_bad = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_LEASE_DIR}/DY-DEV-905-70__rev1.lease.json": json.dumps(doc).encode("utf-8")},
    )
    with pytest.raises(LeaseRecordCorruptError):
        lm.recover_all_leases(ref=h_bad)


def test_r1_p1_04_unknown_operation_reconciles_after_subsequent_legitimate_update(
    tmp_path: Path,
) -> None:
    """Verify ancestor reconciliation attributes C1 accurately even after a subsequent commit C2 moves HEAD!"""
    server = InMemoryGitHubServer()
    j_path = tmp_path / "r1_ancestor.json"
    _, claim_commit = _seed_task_and_claim(server, j_path, task_id="DY-DEV-905-80", owner_id="executor-alpha")
    clock = MutableClock(datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc))

    lm = IsolatedLeaseManager(
        _make_adapter(server),
        coordination_branch=ISOLATED_BRANCH,
        task_directory=SIM_TASK_DIR,
        claim_directory=SIM_CLAIM_DIR,
        lease_directory=SIM_LEASE_DIR,
        artifact_directory=SIM_ARTIFACT_DIR,
        executor_id="executor-alpha",
        journal=ClaimAttemptJournal(j_path),
        clock=clock,
    )
    lm.create_lease("DY-DEV-905-80", 1, claim_commit_sha=claim_commit)

    # C1: Artifact write succeeds on server, then client times out (UNKNOWN_FROZEN)
    c1_holder: dict[str, str] = {}

    def commit_c1_then_timeout(srv: InMemoryGitHubServer, gql_input: dict[str, Any]) -> HttpResponse:
        add = gql_input["fileChanges"]["additions"][0]
        msg = f"{gql_input['message']['headline']}\n\n{gql_input['message']['body']}"
        c1_holder["c1"] = srv.commit_files(
            ISOLATED_BRANCH, {add["path"]: base64.b64decode(add["contents"])}, message=msg
        )
        raise GitHubTimeoutError("Timeout after C1 committed")

    server.gql_hook = commit_c1_then_timeout
    art_path = f"{SIM_ARTIFACT_DIR}/DY-DEV-905-80__rev1/seq.txt"
    res_unk = lm.fenced_isolated_write(
        "DY-DEV-905-80",
        1,
        fencing_token=1,
        artifact_path=art_path,
        content_bytes=b"payload from C1\n",
        operation_id="op-r1-ancestor-c1",
    )
    assert res_unk.outcome is LeaseOutcome.UNKNOWN_FROZEN

    # C2: Another legitimate commit advances branch HEAD AFTER C1 (even updating the same or another file!)
    server.gql_hook = None
    c2_sha = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_ARTIFACT_DIR}/DY-DEV-905-80__rev1/other.txt": b"subsequent legitimate update C2\n"},
        message="subsequent legitimate update\n\nOperation-Id: op-r1-subsequent-c2",
    )
    assert server.branches[ISOLATED_BRANCH] == c2_sha

    # Ancestor reconciliation MUST verify C1 accurately via exact matched commit C1 (NOT latest HEAD C2)!
    rec = lm.reconcile_frozen_artifact_write("op-r1-ancestor-c1")
    assert rec.outcome is LeaseOutcome.VERIFIED_BY_OP_ID
    assert rec.commit_sha == c1_holder["c1"]
    assert rec.reconciliation is not None
    assert rec.reconciliation.remote_branch_sha == c2_sha
    assert rec.reconciliation.matched_commit_sha == c1_holder["c1"]
    assert rec.auto_retry_allowed is False

