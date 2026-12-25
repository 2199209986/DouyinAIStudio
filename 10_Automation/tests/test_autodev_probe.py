"""Stage 7 offline fault-injection & contract tests for IsolatedAutoDevProbe (DY-DEV-001-07 V1.0).

Explicitly labeled SIMULATED_OFFLINE_TEST: covers all 10 required failure modes and
Stage 7 stop-gate invariants without touching live GitHub or claiming unattended
native Automation execution.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Mapping

import pytest

AUTOMATION_ROOT = Path(__file__).resolve().parents[1]
if str(AUTOMATION_ROOT) not in sys.path:
    sys.path.insert(0, str(AUTOMATION_ROOT))

from adapters.github_adapter import (
    GhCliApiTransport,
    GitHubAdapter,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubScopePolicy,
    GitHubServerError,
    GitHubTimeoutError,
    HttpResponse,
    compute_git_blob_sha,
    compute_sha256,
)
from core.autodev_probe import (
    ALLOWED_ISOLATED_BRANCH,
    ALLOWED_ISOLATED_DELIVERABLE_DIR,
    ALLOWED_ISOLATED_TASK_DIR,
    STAGE_7_FORMAL_EXECUTION_HARD_DENY,
    STAGE_7_FORMAL_PUBLISH_HARD_DENY,
    STAGE_7_ISOLATED_PROBE_ONLY,
    STAGE_7_PR_AUTO_MERGE_HARD_DENY,
    AutoDevProbeJournal,
    AutoDevScopeError,
    HarmlessDeliverable,
    IsolatedAutoDevProbe,
    ProbeOutcome,
    PullRequestSnapshot,
    QuotaExhaustedError,
    TriggerMode,
)
from core.safety import RuntimeSafetyConfig
from core.task_manager import TaskManager

REPO_OWNER = "2199209986"
REPO_NAME = "DouyinAIStudio"


class _StaticToken:
    def get_token(self) -> str:
        return "ghp_stage7mocktoken00000000000000000000"


def _make_sha(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()


def _make_task_payload(task_id: str, revision: int = 1, status: str = "PENDING") -> bytes:
    payload = {
        "schema_version": "1.0",
        "task_kind": "engineering",
        "task_id": task_id,
        "parent_task_id": "DY-DEV-001",
        "revision": revision,
        "title": f"Synthetic Stage 7 probe {task_id} rev{revision}",
        "objective": "Verify Stage 7 isolated auto-dev probe discovery, delivery, and fail-closed guards.",
        "priority": "P0",
        "status": status,
        "created_at": "2026-12-25T06:00:00Z",
        "scope": [f"{ALLOWED_ISOLATED_DELIVERABLE_DIR}/"],
        "acceptance": ["Isolated harmless probe deliverable verified without merging."],
        "dependencies": ["DY-DEV-001-06"],
        "stop_gate": "STOP_AFTER_ISOLATED_STAGE7_PROBE",
        "disallowed_actions": ["merge_pr", "write_main", "douyin_publish"],
    }
    return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


class InMemoryGitHubMockTransport:
    """Deterministic in-memory GitHub REST + GraphQL CAS transport for Stage 7 fault injection."""

    def __init__(self) -> None:
        self.commits: dict[str, dict[str, Any]] = {}
        self.trees: dict[str, list[dict[str, Any]]] = {}
        self.branch_heads: dict[str, str] = {}
        self.write_calls: int = 0
        self.inject_graphql_exception: Exception | None = None
        self.inject_apply_then_timeout: bool = False
        self.inject_read_exception: Exception | None = None
        self.inject_conflict_on_write: bool = False

        # Seed initial commit with empty isolated tasks/deliverables directories
        self.seed_commit(
            branch=ALLOWED_ISOLATED_BRANCH,
            files={},
            message="initial isolated probe tree",
        )

    def _build_nested_trees(self, files: Mapping[str, bytes]) -> str:
        # Collect directory children maps
        dir_children: dict[str, dict[str, tuple[str, str, int]]] = {"": {}}
        for path, content in files.items():
            parts = path.split("/")
            cur = ""
            for seg in parts[:-1]:
                nxt = f"{cur}/{seg}" if cur else seg
                dir_children.setdefault(cur, {})
                dir_children.setdefault(nxt, {})
                cur = nxt
            blob_sha = compute_git_blob_sha(content)
            dir_children[cur][parts[-1]] = ("blob", blob_sha, len(content))

        # Bottom-up tree SHA computation (root "" has depth 0, top-level dirs depth 1, etc.)
        tree_shas: dict[str, str] = {}
        for d in sorted(
            dir_children.keys(),
            key=lambda x: (0 if x == "" else x.count("/") + 1, x),
            reverse=True,
        ):
            items: list[dict[str, Any]] = []
            for name, (kind, sha, size) in sorted(dir_children[d].items()):
                items.append({"path": name, "type": kind, "sha": sha, "size": size})
            # Attach direct child dirs
            prefix = f"{d}/" if d else ""
            for child_d in sorted(dir_children.keys()):
                if child_d == d or not child_d.startswith(prefix):
                    continue
                rem = child_d[len(prefix) :]
                if "/" not in rem:
                    items.append({"path": rem, "type": "tree", "sha": tree_shas[child_d]})
            t_sha = _make_sha(f"tree:{d}:{json.dumps(items, sort_keys=True)}")
            self.trees[t_sha] = items
            tree_shas[d] = t_sha
        return tree_shas[""]

    def seed_commit(
        self,
        *,
        branch: str,
        files: Mapping[str, bytes],
        message: str,
        parent: str | None = None,
    ) -> str:
        base_files: dict[str, bytes] = {}
        if parent is None and branch in self.branch_heads:
            parent = self.branch_heads[branch]
        if parent is not None:
            base_files = dict(self.commits[parent]["files"])
        base_files.update(files)
        tree_sha = self._build_nested_trees(base_files)
        c_sha = _make_sha(f"commit:{branch}:{parent}:{tree_sha}:{message}:{len(self.commits)}")
        self.commits[c_sha] = {
            "sha": c_sha,
            "tree_sha": tree_sha,
            "parents": [parent] if parent else [],
            "message": message,
            "files": base_files,
        }
        self.branch_heads[branch] = c_sha
        return c_sha

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        if method == "GET" and self.inject_read_exception is not None:
            exc = self.inject_read_exception
            self.inject_read_exception = None
            raise exc

        if method == "POST" and url.endswith("/graphql"):
            self.write_calls += 1
            payload = json.loads((body or b"{}").decode("utf-8"))
            inp = payload["variables"]["input"]
            branch = inp["branch"]["branchName"]
            expected_head = inp["expectedHeadOid"]
            msg_headline = inp["message"]["headline"]
            msg_body = inp["message"].get("body", "")
            full_msg = f"{msg_headline}\n\n{msg_body}" if msg_body else msg_headline

            if self.inject_graphql_exception is not None:
                exc = self.inject_graphql_exception
                self.inject_graphql_exception = None
                raise exc

            if self.inject_conflict_on_write or self.branch_heads.get(branch) != expected_head:
                return HttpResponse(
                    status_code=200,
                    headers={},
                    body=json.dumps(
                        {
                            "errors": [
                                {
                                    "type": "STALE_DATA",
                                    "message": "Expected branch to point to expectedHeadOid",
                                }
                            ]
                        }
                    ).encode("utf-8"),
                )

            additions: dict[str, bytes] = {}
            for add in inp["fileChanges"]["additions"]:
                additions[add["path"]] = base64.b64decode(add["contents"])
            new_sha = self.seed_commit(
                branch=branch,
                files=additions,
                message=full_msg,
                parent=expected_head,
            )
            if self.inject_apply_then_timeout:
                self.inject_apply_then_timeout = False
                raise GitHubTimeoutError("Simulated timeout AFTER remote commit applied.")

            return HttpResponse(
                status_code=200,
                headers={},
                body=json.dumps(
                    {
                        "data": {
                            "createCommitOnBranch": {
                                "commit": {
                                    "oid": new_sha,
                                    "message": full_msg,
                                    "url": f"https://github.com/{REPO_OWNER}/{REPO_NAME}/commit/{new_sha}",
                                }
                            }
                        }
                    }
                ).encode("utf-8"),
            )

        # GET /git/ref/heads/<branch>
        if "/git/ref/heads/" in url:
            branch = url.split("/git/ref/heads/", 1)[1]
            sha = self.branch_heads.get(branch)
            if not sha:
                return HttpResponse(status_code=404, headers={}, body=b'{"message":"Not Found"}')
            return HttpResponse(
                status_code=200,
                headers={},
                body=json.dumps({"ref": f"refs/heads/{branch}", "object": {"sha": sha}}).encode("utf-8"),
            )

        # GET /commits/<sha>
        if "/commits/" in url:
            sha = url.split("/commits/", 1)[1].split("?", 1)[0]
            c = self.commits.get(sha)
            if not c:
                return HttpResponse(status_code=404, headers={}, body=b'{"message":"Not Found"}')
            return HttpResponse(
                status_code=200,
                headers={},
                body=json.dumps(
                    {
                        "sha": c["sha"],
                        "parents": [{"sha": p} for p in c["parents"]],
                        "commit": {
                            "message": c["message"],
                            "tree": {"sha": c["tree_sha"]},
                            "author": {"name": "tester", "email": "tester@example.com"},
                            "verification": {"verified": False, "reason": "unsigned"},
                        },
                        "author": {"login": REPO_OWNER},
                        "committer": {"login": REPO_OWNER},
                    }
                ).encode("utf-8"),
            )

        # GET /git/trees/<tree_sha>
        if "/git/trees/" in url:
            t_sha = url.split("/git/trees/", 1)[1].split("?", 1)[0]
            items = self.trees.get(t_sha)
            if items is None:
                return HttpResponse(status_code=404, headers={}, body=b'{"message":"Not Found"}')
            return HttpResponse(
                status_code=200,
                headers={},
                body=json.dumps({"sha": t_sha, "tree": items, "truncated": False}).encode("utf-8"),
            )

        # GET /contents/<path>?ref=<ref>
        if "/contents/" in url:
            tail = url.split("/contents/", 1)[1]
            path_part, qs = tail.split("?", 1)
            ref = qs.split("ref=", 1)[1].split("&", 1)[0]
            commit_sha = self.branch_heads.get(ref, ref)
            c = self.commits.get(commit_sha)
            if not c or path_part not in c["files"]:
                return HttpResponse(status_code=404, headers={}, body=b'{"message":"Not Found"}')
            raw = c["files"][path_part]
            return HttpResponse(
                status_code=200,
                headers={},
                body=json.dumps(
                    {
                        "type": "file",
                        "path": path_part,
                        "sha": compute_git_blob_sha(raw),
                        "encoding": "base64",
                        "content": base64.b64encode(raw).decode("ascii"),
                    }
                ).encode("utf-8"),
            )

        return HttpResponse(status_code=404, headers={}, body=b'{"message":"Unhandled mock URL"}')


class FakePullRequestBridge:
    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_with = fail_with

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
        self.calls.append({"head": head_branch, "base": base_branch, "title": title})
        if self.fail_with is not None:
            raise self.fail_with
        return PullRequestSnapshot(
            pr_number=907,
            pr_url=f"https://github.com/{owner}/{repo}/pull/907",
            head_branch=head_branch,
            base_branch=base_branch,
            is_draft=False,
            state="OPEN",
            draft_created_at_utc="2026-12-25T06:01:00Z",
            ready_for_review_at_utc="2026-12-25T06:01:05Z",
            merged=False,
        )


def _build_probe(
    tmp_path: Path,
    transport: InMemoryGitHubMockTransport,
    *,
    pr_bridge: FakePullRequestBridge | None = None,
    generator: Any = None,
    journal_name: str = "probe_journal.json",
) -> tuple[IsolatedAutoDevProbe, AutoDevProbeJournal]:
    policy = GitHubScopePolicy(
        owner=REPO_OWNER,
        repo=REPO_NAME,
        allowed_read_branches=frozenset({ALLOWED_ISOLATED_BRANCH, "main"}),
        allowed_write_branches=frozenset({ALLOWED_ISOLATED_BRANCH}),
        allowed_read_prefixes=("04_Production_Tasks/", "11_Tests/"),
        allowed_write_prefixes=("11_Tests/sandbox_probes/",),
    )
    adapter = GitHubAdapter(policy=policy, token_provider=_StaticToken(), transport=transport)
    task_mgr = TaskManager(adapter=adapter, safety_config=RuntimeSafetyConfig())
    journal = AutoDevProbeJournal(journal_path=tmp_path / journal_name, lock_timeout_seconds=0.05)
    probe = IsolatedAutoDevProbe(
        adapter=adapter,
        task_manager=task_mgr,
        safety_config=RuntimeSafetyConfig(),
        journal=journal,
        generator=generator,
        pr_bridge=pr_bridge,
    )
    return probe, journal


def _seed_probe_task(
    transport: InMemoryGitHubMockTransport,
    task_id: str = "DY-DEV-907-01",
    revision: int = 1,
    filename: str | None = None,
) -> tuple[str, str]:
    fname = filename or f"{task_id}.task.json"
    path = f"{ALLOWED_ISOLATED_TASK_DIR}/{fname}"
    sha = transport.seed_commit(
        branch=ALLOWED_ISOLATED_BRANCH,
        files={path: _make_task_payload(task_id, revision=revision)},
        message=f"seed synthetic {task_id} rev{revision}",
    )
    return path, sha


# =====================================================================
# 10 Required Stage 7 Fault-Injection & Safety Contract Tests + Stop Gates
# =====================================================================


def test_01_happy_path_discovery_delivery_and_draft_to_ready_pr(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    task_path, seeded_sha = _seed_probe_task(transport, "DY-DEV-907-01", revision=1)
    pr_bridge = FakePullRequestBridge()
    probe, _ = _build_probe(tmp_path, transport, pr_bridge=pr_bridge)

    discovered_sha, tasks = probe.discover_isolated_tasks()
    assert discovered_sha == seeded_sha
    assert len(tasks) == 1
    assert tasks[0].task_id == "DY-DEV-907-01"
    assert tasks[0].formal_authorized is False

    res = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-stage7-happy-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
        create_and_ready_pr=True,
    )
    assert res.outcome == ProbeOutcome.DELIVERED_READY_FOR_REVIEW
    assert res.delivery_commit_sha is not None
    assert res.pr_snapshot is not None
    assert res.pr_snapshot.is_draft is False
    assert res.pr_snapshot.merged is False
    assert res.formal_execution_authorized is False
    assert res.formal_publish_authorized is False
    assert res.unattended_native_verified is False


def test_02_duplicate_trigger_rejected_zero_duplicate_commit(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-02", revision=1)
    probe, _ = _build_probe(tmp_path, transport)

    first = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-dup-001",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert first.outcome == ProbeOutcome.DELIVERED_NO_PR
    assert transport.write_calls == 1

    # Replay exact same trigger_event_id -> rejected with zero extra write
    second = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-dup-001",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert second.outcome in {
        ProbeOutcome.SKIPPED_DUPLICATE_TRIGGER,
        ProbeOutcome.SKIPPED_ALREADY_DELIVERED,
    }
    assert transport.write_calls == 1


def test_03_concurrent_trigger_blocked_by_atomic_lockfile(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-03", revision=1)
    probe, journal = _build_probe(tmp_path, transport)

    # Simulate another process holding the advisory journal lockfile
    lock_file = journal.journal_path.with_name(journal.journal_path.name + ".lock")  # type: ignore[union-attr]
    lock_file.write_text("pid=99999\n", encoding="utf-8")
    try:
        res = probe.run_single_task_probe(
            task_path=task_path,
            trigger_event_id="evt-concurrent-01",
            trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
        )
        assert res.outcome == ProbeOutcome.BLOCKED_CONCURRENT_LOCK
        assert transport.write_calls == 0
        # Lockfile MUST NOT be blindly deleted
        assert lock_file.exists()
    finally:
        lock_file.unlink(missing_ok=True)


def test_04_task_version_update_blocks_superseded_revision(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    path_r1, _ = _seed_probe_task(transport, "DY-DEV-907-04", revision=1, filename="DY-DEV-907-04_r1.task.json")
    _seed_probe_task(transport, "DY-DEV-907-04", revision=2, filename="DY-DEV-907-04_r2.task.json")
    probe, _ = _build_probe(tmp_path, transport)

    res = probe.run_single_task_probe(
        task_path=path_r1,
        trigger_event_id="evt-superseded-r1",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert res.outcome == ProbeOutcome.BLOCKED_SUPERSEDED_REVISION
    assert transport.write_calls == 0


def test_05_network_interruption_freezes_without_blind_retry(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-05", revision=1)
    transport.inject_graphql_exception = GitHubTimeoutError("Simulated network drop in-flight")
    probe, journal = _build_probe(tmp_path, transport)

    res = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-netdrop-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert res.outcome == ProbeOutcome.UNKNOWN_FROZEN
    assert res.auto_retry_allowed is False
    assert transport.write_calls == 1
    assert journal.find_by_operation_id(res.operation_id).state == "UNKNOWN_FROZEN"  # type: ignore[union-attr]

    # Second attempt with a brand-new trigger_event_id MUST stay frozen (no blind retry)
    retry = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-netdrop-02",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert retry.outcome == ProbeOutcome.FROZEN_UNRESOLVED_INTENT
    assert transport.write_calls == 1


def test_06_process_restart_preserves_pending_before_send_freeze(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-06", revision=1)
    probe1, _ = _build_probe(tmp_path, transport)

    class SimulatedCrash(BaseException):
        pass

    def crash_before_send(_entry: Any) -> None:
        raise SimulatedCrash("Power loss right after PENDING_BEFORE_SEND persisted")

    with pytest.raises(SimulatedCrash):
        probe1.run_single_task_probe(
            task_path=task_path,
            trigger_event_id="evt-crash-01",
            trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
            on_after_intent_persisted=crash_before_send,
        )
    assert transport.write_calls == 0

    # Simulate process restart: brand-new probe & journal reading the same file
    probe2, _ = _build_probe(tmp_path, transport)
    res = probe2.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-after-restart-02",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert res.outcome == ProbeOutcome.FROZEN_UNRESOLVED_INTENT
    assert transport.write_calls == 0


def test_07_account_quota_exhaustion_fails_closed(tmp_path: Path) -> None:
    class ExhaustedQuotaGenerator:
        def generate(self, **_kwargs: Any) -> HarmlessDeliverable:
            raise QuotaExhaustedError("Simulated account quota exhausted.")

    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-07", revision=1)
    probe, _ = _build_probe(tmp_path, transport, generator=ExhaustedQuotaGenerator())

    res = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-quota-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert res.outcome == ProbeOutcome.BLOCKED_QUOTA
    assert transport.write_calls == 0


def test_08_insufficient_permissions_fails_closed(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-08", revision=1)
    transport.inject_graphql_exception = GitHubPermissionError(
        "Read-only token forbidden from creating commits", status_code=403
    )
    probe, _ = _build_probe(tmp_path, transport)

    res = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-perm-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert res.outcome == ProbeOutcome.BLOCKED_PERMISSION
    assert res.delivery_commit_sha is None


def test_09_unknown_outcome_freeze_and_controlled_reconciliation(tmp_path: Path) -> None:
    # Part A: remote commit actually applied, then response timed out -> reconciliation proves APPLIED
    transport_applied = InMemoryGitHubMockTransport()
    task_path_a, _ = _seed_probe_task(transport_applied, "DY-DEV-907-09", revision=1)
    transport_applied.inject_apply_then_timeout = True
    probe_a, _ = _build_probe(tmp_path, transport_applied, journal_name="j_applied.json")

    res_a = probe_a.run_single_task_probe(
        task_path=task_path_a,
        trigger_event_id="evt-unknown-applied-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert res_a.outcome == ProbeOutcome.UNKNOWN_FROZEN
    assert res_a.operation_id is not None

    rec_a = probe_a.reconcile_frozen_intent(operation_id=res_a.operation_id)
    assert rec_a.outcome == ProbeOutcome.RECONCILED_DELIVERED
    assert rec_a.delivery_commit_sha is not None
    assert rec_a.auto_retry_allowed is False

    # Part B: HEAD unchanged (in-flight or unapplied) -> reconciliation MUST keep frozen
    transport_unchanged = InMemoryGitHubMockTransport()
    task_path_b, _ = _seed_probe_task(transport_unchanged, "DY-DEV-907-10", revision=1)
    transport_unchanged.inject_graphql_exception = GitHubServerError("HTTP 502 Bad Gateway", status_code=502)
    probe_b, _ = _build_probe(tmp_path, transport_unchanged, journal_name="j_unchanged.json")

    res_b = probe_b.run_single_task_probe(
        task_path=task_path_b,
        trigger_event_id="evt-unknown-502-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert res_b.outcome == ProbeOutcome.UNKNOWN_FROZEN
    rec_b = probe_b.reconcile_frozen_intent(operation_id=res_b.operation_id)  # type: ignore[arg-type]
    assert rec_b.outcome == ProbeOutcome.RECONCILED_STILL_FROZEN
    assert rec_b.auto_retry_allowed is False


def test_10_duplicate_commit_risk_blocked_by_remote_check_and_cas_conflict(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-11", revision=1)
    transport.inject_conflict_on_write = True
    probe, _ = _build_probe(tmp_path, transport)

    conflict = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-cas-conflict-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert conflict.outcome == ProbeOutcome.CONFLICT_HEAD_MOVED
    assert conflict.delivery_commit_sha is None

    # Pre-existing remote deliverable on branch (e.g. another actor already committed) -> skipped with zero write
    transport.inject_conflict_on_write = False
    deliv_path = f"{ALLOWED_ISOLATED_DELIVERABLE_DIR}/DY-DEV-907-11__rev1.delivery.md"
    transport.seed_commit(
        branch=ALLOWED_ISOLATED_BRANCH,
        files={deliv_path: b"already delivered remotely"},
        message="pre-existing deliverable",
    )
    writes_before = transport.write_calls
    skipped = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-already-remote-02",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert skipped.outcome == ProbeOutcome.SKIPPED_ALREADY_DELIVERED
    assert transport.write_calls == writes_before


def test_11_stop_gate_invariants_and_anti_spoofing_guards(tmp_path: Path) -> None:
    assert STAGE_7_ISOLATED_PROBE_ONLY is True
    assert STAGE_7_FORMAL_EXECUTION_HARD_DENY is True
    assert STAGE_7_FORMAL_PUBLISH_HARD_DENY is True
    assert STAGE_7_PR_AUTO_MERGE_HARD_DENY is True

    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-12", revision=1)
    policy = GitHubScopePolicy(
        owner=REPO_OWNER,
        repo=REPO_NAME,
        allowed_read_branches=frozenset({ALLOWED_ISOLATED_BRANCH, "main"}),
        allowed_write_branches=frozenset({ALLOWED_ISOLATED_BRANCH}),
        allowed_read_prefixes=("04_Production_Tasks/", "11_Tests/"),
        allowed_write_prefixes=("11_Tests/sandbox_probes/",),
    )
    adapter = GitHubAdapter(policy=policy, token_provider=_StaticToken(), transport=transport)
    task_mgr = TaskManager(adapter=adapter, safety_config=RuntimeSafetyConfig())
    journal = AutoDevProbeJournal(journal_path=tmp_path / "j.json")

    # 1. Refuses non-false safety switch
    with pytest.raises(AutoDevScopeError):
        IsolatedAutoDevProbe(
            adapter=adapter,
            task_manager=task_mgr,
            safety_config=RuntimeSafetyConfig(production_enabled=True),
            journal=journal,
        )

    # 2. Refuses main branch
    with pytest.raises(AutoDevScopeError):
        IsolatedAutoDevProbe(
            adapter=adapter,
            task_manager=task_mgr,
            safety_config=RuntimeSafetyConfig(),
            journal=journal,
            isolated_branch="main",
        )

    # 3. Refuses in-memory journal with real GhCliApiTransport
    real_adapter = GitHubAdapter(policy=policy, transport=GhCliApiTransport())
    with pytest.raises(AutoDevScopeError):
        IsolatedAutoDevProbe(
            adapter=real_adapter,
            task_manager=task_mgr,
            safety_config=RuntimeSafetyConfig(),
            journal=AutoDevProbeJournal(journal_path=None),
        )

    # 4. Refuses spoofing NATIVE_AUTOMATION_SCHEDULED without verified enabled sidecar proof
    probe, _ = _build_probe(tmp_path, transport, journal_name="j_spoof.json")
    with pytest.raises(AutoDevScopeError):
        probe.run_single_task_probe(
            task_path=task_path,
            trigger_event_id="evt-spoof-unattended-01",
            trigger_mode=TriggerMode.NATIVE_AUTOMATION_SCHEDULED,
            native_automation_run_proof={"sidecar_id": "fake", "sidecar_enabled_verified": False},
        )

    # 5. Refuses formal 04_Production_Tasks path
    formal_res = probe.run_single_task_probe(
        task_path="04_Production_Tasks/DY-DEV-001-07-V1.0.md",
        trigger_event_id="evt-formal-escape-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
    )
    assert formal_res.outcome == ProbeOutcome.BLOCKED_UNSAFE_SCOPE


def test_12_pr_permission_denied_surfaces_cleanly_after_commit(tmp_path: Path) -> None:
    transport = InMemoryGitHubMockTransport()
    task_path, _ = _seed_probe_task(transport, "DY-DEV-907-13", revision=1)
    pr_bridge = FakePullRequestBridge(
        fail_with=GitHubPermissionError("PR write scope missing", status_code=403)
    )
    probe, _ = _build_probe(tmp_path, transport, pr_bridge=pr_bridge)

    res = probe.run_single_task_probe(
        task_path=task_path,
        trigger_event_id="evt-pr-perm-01",
        trigger_mode=TriggerMode.SIMULATED_OFFLINE_TEST,
        create_and_ready_pr=True,
    )
    assert res.outcome == ProbeOutcome.BLOCKED_PERMISSION
    assert res.delivery_commit_sha is not None
    assert res.pr_snapshot is None
