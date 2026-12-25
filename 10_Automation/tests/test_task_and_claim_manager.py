"""Stage 4 isolated TaskManager & IsolatedClaimManager tests (DY-DEV-001-04 V1.0).

Covers all 12+ required Stage 4 test scenarios completely offline via an in-memory
GitHub REST + Git Trees + GraphQL `createCommitOnBranch` (`expectedHeadOid`) mock server:
1. Valid task discovery & loading (fixed-commit Git Trees + full binding).
2. Invalid JSON Schema rejection.
3. Unauthorized task rejection (formal namespace, Markdown, local bypass flags).
4. Duplicate claim rejection (never overwrites).
5. Two-executor atomic CAS race (including TOCTOU race window -> STALE_DATA).
6. Old/obsolete revision rejection.
7. Task version/blob/repo/commit conflict rejection.
8. Cross-directory & cross-namespace access rejection.
9. Exact standalone Operation-Id reconciliation (prefix & duplicate marker rejection).
10. Network timeout, UNKNOWN_FROZEN freeze, in-flight preservation, & explicit reconcile.
11. Formal vs simulated namespace isolation.
12. Post-restart existing claim recovery from isolated test branch & journal persistence.
13. Stage 4 stop-gate invariants (4 safety switches default False, no execution triggered).
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

import pytest

from adapters.github_adapter import (
    BranchWriteForbiddenError,
    GitHubAdapter,
    GitHubScopePolicy,
    GitHubTimeoutError,
    HttpResponse,
    PathOutOfScopeError,
    compute_git_blob_sha,
)
from core.claim_manager import (
    ClaimAttemptJournal,
    ClaimAuthorizationError,
    ClaimFrozenError,
    ClaimOutcome,
    IsolatedClaimManager,
)
from core.safety import PublishingDisabledError, RuntimeSafetyConfig
from core.state_machine import ActorRole
from core.task_manager import (
    CandidateTaskType,
    TaskAuthorizationError,
    TaskManager,
    TaskNamespace,
    TaskNamespaceViolationError,
    TaskValidationError,
    TaskVersionConflictError,
)

FAKE_TOKEN = "ghp_stage4mocktoken00000000000000000000"
ISOLATED_BRANCH = "test/dy-auto-001-03-probe"
SIM_TASK_DIR = "11_Tests/sandbox_tasks"
SIM_CLAIM_DIR = "11_Tests/sandbox_probes/dy_dev_001_04_claims"


class _StaticToken:
    def get_token(self) -> str:
        return FAKE_TOKEN


def _sha40(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()


def _valid_engineering_task(
    task_id: str = "DY-DEV-904-01",
    revision: int = 1,
    status: str = "PENDING",
) -> bytes:
    doc = {
        "schema_version": "1.0",
        "task_kind": "engineering",
        "task_id": task_id,
        "parent_task_id": "DY-DEV-001",
        "revision": revision,
        "title": f"Simulated isolated task {task_id} rev {revision}",
        "objective": "Verify Stage 4 isolated task discovery and unique claiming.",
        "priority": "P0",
        "status": status,
        "created_at": "2026-12-25T03:00:00Z",
        "scope": ["11_Tests/sandbox_probes/"],
        "acceptance": ["Isolated unique claim recorded without execution."],
        "dependencies": ["DY-DEV-001-03-R1"],
        "stop_gate": "STOP_AFTER_ISOLATED_CLAIM",
        "disallowed_actions": ["formal_auto_claim", "douyin_publish"],
    }
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _valid_work_task(work_id: str = "DY-WORK-0001", revision: int = 1) -> bytes:
    h = "a" * 64
    doc = {
        "schema_version": "1.0",
        "work_id": work_id,
        "revision": revision,
        "objective": "Simulated work task for namespace isolation check.",
        "priority": "P1",
        "script": {"uri": "02_Scripts/s1.md", "sha256": h, "media_type": "text/markdown"},
        "storyboard": {"uri": "03_Storyboards/sb1.json", "sha256": h, "media_type": "application/json"},
        "publish_plan": {"uri": "08_Publishing/p1.json", "sha256": h, "media_type": "application/json"},
        "assets": [],
        "acceptance": ["schema valid"],
        "dependencies": [],
        "status": "READY",
    }
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


class InMemoryGitHubServer:
    """Deterministic in-memory GitHub REST + Git Trees + GraphQL `createCommitOnBranch` mock."""

    is_in_memory_test_mock: bool = True

    def __init__(self) -> None:
        self.branches: dict[str, str] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.trees: dict[str, dict[str, Any]] = {}
        self.snapshots: dict[str, dict[str, bytes]] = {}
        self.counter = 0
        self.gql_hook: Any = None  # optional hook(server, gql_input) -> HttpResponse | None
        self.permissions: dict[str, str] = {"2199209986": "admin"}

    def _build_trees(self, files: dict[str, bytes]) -> str:
        """Recursively construct exact Git tree hierarchy for non-recursive `/git/trees/{sha}`."""
        dir_children: dict[str, dict[str, Any]] = {"": {}}
        for full_path, raw in sorted(files.items()):
            parts = full_path.split("/")
            for i in range(len(parts) - 1):
                parent = "/".join(parts[:i])
                child_dir = "/".join(parts[: i + 1])
                dir_children.setdefault(parent, {})[parts[i]] = ("tree", child_dir)
                dir_children.setdefault(child_dir, {})
            parent = "/".join(parts[:-1])
            dir_children.setdefault(parent, {})[parts[-1]] = ("blob", raw)

        dir_shas: dict[str, str] = {}
        for d in sorted(
            dir_children.keys(),
            key=lambda x: (0 if x == "" else len(x.split("/"))),
            reverse=True,
        ):
            entries = []
            for name, (kind, val) in sorted(dir_children[d].items()):
                if kind == "blob":
                    entries.append(
                        {
                            "path": name,
                            "type": "blob",
                            "sha": compute_git_blob_sha(val),
                            "size": len(val),
                        }
                    )
                else:
                    entries.append(
                        {
                            "path": name,
                            "type": "tree",
                            "sha": dir_shas[val],
                        }
                    )
            t_sha = _sha40(f"tree:{d}:{json.dumps(entries, sort_keys=True)}")
            self.trees[t_sha] = {"sha": t_sha, "truncated": False, "tree": entries}
            dir_shas[d] = t_sha
        return dir_shas[""]

    def commit_files(
        self,
        branch: str,
        updates: dict[str, bytes],
        *,
        message: str = "seed commit",
        login: str = "2199209986",
        verified: bool = False,
        reason: str = "unsigned",
    ) -> str:
        self.counter += 1
        parent = self.branches.get(branch)
        base_files = dict(self.snapshots[parent]) if parent else {}
        base_files.update(updates)
        root_tree = self._build_trees(base_files)
        c_sha = _sha40(f"commit:{self.counter}:{branch}:{root_tree}:{message}")
        self.snapshots[c_sha] = base_files
        self.commits[c_sha] = {
            "sha": c_sha,
            "parents": [{"sha": parent}] if parent else [],
            "author": {"login": login},
            "committer": {"login": login},
            "commit": {
                "message": message,
                "tree": {"sha": root_tree},
                "author": {"name": login, "email": f"{login}@example.invalid"},
                "verification": {"verified": verified, "reason": reason},
            },
        }
        self.branches[branch] = c_sha
        return c_sha

    @staticmethod
    def _json_resp(status: int, payload: Any) -> HttpResponse:
        return HttpResponse(
            status_code=status,
            headers={"Content-Type": "application/json"},
            body=json.dumps(payload).encode("utf-8"),
        )

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        parsed = urlparse(url)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if method == "POST" and path == "/graphql":
            payload = json.loads((body or b"{}").decode("utf-8"))
            inp = payload["variables"]["input"]
            if self.gql_hook is not None:
                hook_resp = self.gql_hook(self, inp)
                if hook_resp is not None:
                    return hook_resp
            branch = inp["branch"]["branchName"]
            expected_oid = inp["expectedHeadOid"]
            cur_oid = self.branches.get(branch)
            if cur_oid != expected_oid:
                return self._json_resp(
                    200,
                    {
                        "data": None,
                        "errors": [
                            {
                                "type": "STALE_DATA",
                                "path": ["createCommitOnBranch"],
                                "message": (
                                    f'Expected branch to point to "{expected_oid}" '
                                    "but it did not.  Pull and try again."
                                ),
                            }
                        ],
                    },
                )
            additions = inp["fileChanges"]["additions"]
            updates = {
                a["path"]: base64.b64decode(a["contents"]) for a in additions
            }
            msg = f"{inp['message']['headline']}\n\n{inp['message']['body']}"
            new_oid = self.commit_files(
                branch,
                updates,
                message=msg,
                login="2199209986",
                verified=True,
                reason="valid",
            )
            return self._json_resp(
                200,
                {
                    "data": {
                        "createCommitOnBranch": {
                            "commit": {"oid": new_oid, "message": msg, "url": "https://github.com/mock"}
                        }
                    }
                },
            )

        prefix = "/repos/2199209986/DouyinAIStudio"
        if not path.startswith(prefix):
            return self._json_resp(404, {"message": "Not Found"})
        rel = path[len(prefix) :]

        if method == "GET" and rel.startswith("/git/ref/heads/"):
            bname = rel[len("/git/ref/heads/") :]
            if bname not in self.branches:
                return self._json_resp(404, {"message": "Not Found"})
            return self._json_resp(
                200, {"object": {"sha": self.branches[bname], "type": "commit"}}
            )

        if method == "GET" and rel.startswith("/commits/"):
            sha = rel[len("/commits/") :]
            if sha not in self.commits:
                return self._json_resp(404, {"message": "Not Found"})
            return self._json_resp(200, self.commits[sha])

        if method == "GET" and rel.startswith("/git/trees/"):
            tsha = rel[len("/git/trees/") :]
            if tsha not in self.trees:
                return self._json_resp(404, {"message": "Not Found"})
            return self._json_resp(200, self.trees[tsha])

        if method == "GET" and rel.startswith("/contents/"):
            fpath = rel[len("/contents/") :]
            ref = (qs.get("ref") or [""])[0]
            commit_sha = self.branches.get(ref, ref)
            files = self.snapshots.get(commit_sha, {})
            if fpath not in files:
                return self._json_resp(404, {"message": "Not Found"})
            raw = files[fpath]
            return self._json_resp(
                200,
                {
                    "type": "file",
                    "path": fpath,
                    "sha": compute_git_blob_sha(raw),
                    "size": len(raw),
                    "encoding": "base64",
                    "content": base64.b64encode(raw).decode("ascii"),
                },
            )

        if method == "GET" and rel.startswith("/collaborators/") and rel.endswith("/permission"):
            user = rel[len("/collaborators/") : -len("/permission")]
            perm = self.permissions.get(user, "none")
            return self._json_resp(200, {"permission": perm})

        return self._json_resp(404, {"message": "Not Found"})


def _make_adapter(server: InMemoryGitHubServer) -> GitHubAdapter:
    policy = GitHubScopePolicy(
        owner="2199209986",
        repo="DouyinAIStudio",
        allowed_read_branches=frozenset({"main", "feat/dy-auto-001", ISOLATED_BRANCH}),
        allowed_write_branches=frozenset({ISOLATED_BRANCH}),
        allowed_read_prefixes=(
            "04_Production_Tasks/",
            "11_Tests/",
            "10_Automation/",
        ),
        allowed_write_prefixes=("11_Tests/sandbox_probes/",),
    )
    return GitHubAdapter(policy, token_provider=_StaticToken(), transport=server)


# =====================================================================
# 1. Valid task discovery & loading + full version binding
# =====================================================================


def test_01_valid_simulated_task_discovery_and_binding() -> None:
    server = InMemoryGitHubServer()
    eng_bytes = _valid_engineering_task("DY-DEV-904-01", revision=1, status="PENDING")
    work_bytes = _valid_work_task("DY-WORK-0001", revision=1)
    task_commit = server.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json": eng_bytes,
            f"{SIM_TASK_DIR}/DY-WORK-0001.task.json": work_bytes,
        },
    )

    tm = TaskManager(_make_adapter(server), trusted_provenance_logins=["2199209986"])
    disc = tm.discover_candidates(
        SIM_TASK_DIR, commit_sha=task_commit, namespace=TaskNamespace.SIMULATED
    )
    assert disc.completeness_verified is True
    assert disc.commit_sha == task_commit
    assert len(disc.rejected_files) == 0
    assert len(disc.candidates) == 2

    by_id = {c.task_id: c for c in disc.candidates}
    eng = by_id["DY-DEV-904-01"]
    assert eng.task_type is CandidateTaskType.ENGINEERING_JSON
    assert eng.revision == 1
    assert eng.claim_key == "DY-DEV-904-01@r1"
    assert eng.binding.repo == "2199209986/DouyinAIStudio"
    assert eng.binding.task_commit_sha == task_commit
    assert eng.binding.blob_sha == compute_git_blob_sha(eng_bytes)
    assert eng.schema_valid is True
    assert eng.formal_authorized is False  # Stage 4 hard deny!
    assert eng.isolated_claim_eligible is True

    work = by_id["DY-WORK-0001"]
    assert work.task_type is CandidateTaskType.WORK_JSON
    assert work.task_kind == "work"
    assert work.formal_authorized is False
    assert work.isolated_claim_eligible is True


# =====================================================================
# 2. Invalid schema rejection
# =====================================================================


def test_02_invalid_schema_tasks_rejected() -> None:
    server = InMemoryGitHubServer()
    bad_unknown_field = json.loads(_valid_engineering_task().decode("utf-8"))
    bad_unknown_field["trusted"] = True  # additionalProperties: false MUST reject!
    bad_datetime = json.loads(_valid_engineering_task("DY-DEV-904-02").decode("utf-8"))
    bad_datetime["created_at"] = "not-a-timestamp"
    mixed_ids = json.loads(_valid_engineering_task("DY-DEV-904-03").decode("utf-8"))
    mixed_ids["work_id"] = "DY-WORK-0009"

    commit_sha = server.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_TASK_DIR}/bad_unknown.json": json.dumps(bad_unknown_field).encode(),
            f"{SIM_TASK_DIR}/bad_date.json": json.dumps(bad_datetime).encode(),
            f"{SIM_TASK_DIR}/mixed_ids.json": json.dumps(mixed_ids).encode(),
            f"{SIM_TASK_DIR}/broken.json": b"{not valid json",
        },
    )

    tm = TaskManager(_make_adapter(server))
    disc = tm.discover_candidates(
        SIM_TASK_DIR, commit_sha=commit_sha, namespace=TaskNamespace.SIMULATED
    )
    assert len(disc.rejected_files) == 4
    assert all(not c.schema_valid and not c.isolated_claim_eligible for c in disc.candidates)

    with pytest.raises(TaskValidationError):
        tm.load_and_bind_task(
            f"{SIM_TASK_DIR}/bad_unknown.json",
            commit_sha=commit_sha,
            namespace=TaskNamespace.SIMULATED,
            strict_schema=True,
        )


# =====================================================================
# 3. Unauthorized task rejection (formal, Markdown, local bypass flags)
# =====================================================================


def test_03_unauthorized_formal_markdown_and_local_bypass_rejected() -> None:
    server = InMemoryGitHubServer()
    # Even if a commit on main were signed AND task JSON is PENDING, Stage 4 MUST deny formal claim!
    formal_commit = server.commit_files(
        "main",
        {
            "04_Production_Tasks/DY-DEV-001-04-V1.0.md": b"# DY-DEV-001-04 PENDING\n",
            "04_Production_Tasks/DY-DEV-001-04.task.json": _valid_engineering_task(
                "DY-DEV-001-04", revision=1, status="PENDING"
            ),
        },
        verified=True,
        reason="valid",
    )
    server.commit_files(ISOLATED_BRANCH, {f"{SIM_CLAIM_DIR}/.keep": b"keep\n"})

    adapter = _make_adapter(server)
    tm = TaskManager(adapter, trusted_provenance_logins=["2199209986"])
    cm = IsolatedClaimManager(
        adapter,
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-alpha",
    )

    disc = tm.discover_candidates(
        "04_Production_Tasks", commit_sha=formal_commit, namespace=TaskNamespace.FORMAL
    )
    assert len(disc.candidates) == 2
    for cand in disc.candidates:
        assert cand.formal_authorized is False
        assert cand.isolated_claim_eligible is False
        with pytest.raises(ClaimAuthorizationError):
            cm.claim_task(cand)

    # Attempting to pass local trusted flag, ActorRole, signature, or filename MUST raise
    for kwargs in (
        {"trusted": True},
        {"actor_role": ActorRole.PROJECT_OWNER},
        {"signature_verified": True},
        {"filename_hint": "DY-DEV-001-04-V1.0.md"},
    ):
        with pytest.raises(TaskAuthorizationError):
            TaskManager.reject_local_authorization_bypass(**kwargs)


# =====================================================================
# 4. Duplicate claim detection (never overwrites)
# =====================================================================


def test_04_duplicate_claim_rejected_without_overwriting() -> None:
    server = InMemoryGitHubServer()
    task_commit = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json": _valid_engineering_task("DY-DEV-904-01", 1)},
    )
    adapter = _make_adapter(server)
    tm = TaskManager(adapter)
    cand = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json",
        commit_sha=task_commit,
        namespace=TaskNamespace.SIMULATED,
    )

    cm_a = IsolatedClaimManager(
        adapter, claim_branch=ISOLATED_BRANCH, claim_directory=SIM_CLAIM_DIR, executor_id="executor-alpha"
    )
    res1 = cm_a.claim_task(cand)
    assert res1.outcome is ClaimOutcome.CLAIMED
    assert res1.execution_triggered is False
    assert res1.formal_execution_authorized is False
    commit_after_first = server.branches[ISOLATED_BRANCH]

    # Duplicate claim attempt by same or another executor MUST NOT overwrite
    cm_b = IsolatedClaimManager(
        _make_adapter(server),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-beta",
    )
    res2 = cm_b.claim_task(cand)
    assert res2.outcome is ClaimOutcome.ALREADY_CLAIMED
    assert res2.existing_claim is not None
    assert res2.existing_claim.executor_id == "executor-alpha"
    assert server.branches[ISOLATED_BRANCH] == commit_after_first


# =====================================================================
# 5. Two-executor atomic CAS race (including TOCTOU race window -> STALE_DATA)
# =====================================================================


def test_05_two_executors_atomic_cas_race_only_one_wins() -> None:
    server = InMemoryGitHubServer()
    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json": _valid_engineering_task("DY-DEV-904-01", 1)},
    )
    tm = TaskManager(_make_adapter(server))
    cand = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json",
        commit_sha=h0,
        namespace=TaskNamespace.SIMULATED,
    )

    cm_alpha = IsolatedClaimManager(
        _make_adapter(server),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-alpha",
    )
    cm_beta = IsolatedClaimManager(
        _make_adapter(server),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-beta",
    )

    # Simulate true TOCTOU race: beta passes pre-flight get_ref(H0), then RIGHT BEFORE
    # beta's GraphQL mutation executes, alpha lands its atomic claim commit (H0 -> H1)!
    alpha_result_holder: dict[str, Any] = {}

    def race_hook(srv: InMemoryGitHubServer, gql_input: dict[str, Any]) -> HttpResponse | None:
        if "executor-beta" in gql_input["message"]["headline"] and not alpha_result_holder:
            srv.gql_hook = None  # disable hook during alpha's write
            alpha_result_holder["res"] = cm_alpha.claim_task(cand, observed_branch_sha=h0)
        return None  # proceed with beta's GraphQL mutation -> server MUST return STALE_DATA!

    server.gql_hook = race_hook

    res_beta = cm_beta.claim_task(cand, observed_branch_sha=h0)
    res_alpha = alpha_result_holder["res"]

    assert res_alpha.outcome is ClaimOutcome.CLAIMED
    assert res_beta.outcome is ClaimOutcome.LOST_RACE_ALREADY_CLAIMED
    assert res_beta.existing_claim is not None
    assert res_beta.existing_claim.executor_id == "executor-alpha"
    assert res_beta.existing_claim.operation_id == res_alpha.operation_id
    assert res_beta.auto_retry_allowed is False
    assert res_beta.execution_triggered is False
    # Branch head remains alpha's exact commit (beta NEVER overwrote!)
    assert server.branches[ISOLATED_BRANCH] == res_alpha.claim_commit_sha


# =====================================================================
# 6. Old / obsolete revision rejection
# =====================================================================


def test_06_old_revision_rejected() -> None:
    server = InMemoryGitHubServer()
    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_TASK_DIR}/DY-DEV-904-01_r1.task.json": _valid_engineering_task("DY-DEV-904-01", revision=1),
            f"{SIM_TASK_DIR}/DY-DEV-904-01_r2.task.json": _valid_engineering_task("DY-DEV-904-01", revision=2),
        },
    )
    adapter = _make_adapter(server)
    tm = TaskManager(adapter)
    cand_r1 = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-01_r1.task.json", commit_sha=h0, namespace=TaskNamespace.SIMULATED
    )
    cand_r2 = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-01_r2.task.json", commit_sha=h0, namespace=TaskNamespace.SIMULATED
    )

    cm = IsolatedClaimManager(
        adapter, claim_branch=ISOLATED_BRANCH, claim_directory=SIM_CLAIM_DIR, executor_id="executor-alpha"
    )
    # A: Known latest revision > candidate revision -> rejected without writing
    res_stale_hint = cm.claim_task(cand_r1, known_latest_revision=2)
    assert res_stale_hint.outcome is ClaimOutcome.STALE_REVISION_REJECTED
    assert server.branches[ISOLATED_BRANCH] == h0

    # B: Claim rev 2 first, then attempt to claim obsolete rev 1 -> rejected via remote scan!
    res_r2 = cm.claim_task(cand_r2)
    assert res_r2.outcome is ClaimOutcome.CLAIMED
    head_after_r2 = server.branches[ISOLATED_BRANCH]

    res_r1_after_r2 = cm.claim_task(cand_r1)
    assert res_r1_after_r2.outcome is ClaimOutcome.STALE_REVISION_REJECTED
    assert res_r1_after_r2.existing_claim is not None
    assert res_r1_after_r2.existing_claim.revision == 2
    assert server.branches[ISOLATED_BRANCH] == head_after_r2


# =====================================================================
# 7. Task version / blob / repo / mutable-ref conflict rejection
# =====================================================================


def test_07_task_version_and_binding_conflicts_rejected() -> None:
    server = InMemoryGitHubServer()
    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json": _valid_engineering_task("DY-DEV-904-01", 1)},
    )
    tm = TaskManager(_make_adapter(server))

    # Mutable branch name instead of fixed 40-hex commit SHA rejected
    with pytest.raises(TaskVersionConflictError):
        tm.discover_candidates(SIM_TASK_DIR, commit_sha=ISOLATED_BRANCH, namespace=TaskNamespace.SIMULATED)

    # Wrong repository binding rejected
    with pytest.raises(TaskVersionConflictError):
        tm.load_and_bind_task(
            f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json",
            commit_sha=h0,
            namespace=TaskNamespace.SIMULATED,
            expected_repo="other-org/other-repo",
        )

    # Wrong blob SHA rejected
    with pytest.raises(TaskVersionConflictError):
        tm.load_and_bind_task(
            f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json",
            commit_sha=h0,
            namespace=TaskNamespace.SIMULATED,
            expected_blob_sha="f" * 40,
        )

    # Wrong revision / task_id binding rejected
    with pytest.raises(TaskVersionConflictError):
        tm.load_and_bind_task(
            f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json",
            commit_sha=h0,
            namespace=TaskNamespace.SIMULATED,
            expected_revision=2,
        )


# =====================================================================
# 8. Cross-directory & cross-namespace access rejection
# =====================================================================


def test_08_cross_directory_and_protected_branch_access_rejected() -> None:
    server = InMemoryGitHubServer()
    h0 = server.commit_files(ISOLATED_BRANCH, {f"{SIM_TASK_DIR}/.keep": b"ok\n"})
    adapter = _make_adapter(server)
    tm = TaskManager(adapter)

    # Simulated namespace trying to scan formal directory
    with pytest.raises(TaskNamespaceViolationError):
        tm.discover_candidates("04_Production_Tasks", commit_sha=h0, namespace=TaskNamespace.SIMULATED)

    # Formal namespace trying to scan simulated directory
    with pytest.raises(TaskNamespaceViolationError):
        tm.discover_candidates(SIM_TASK_DIR, commit_sha=h0, namespace=TaskNamespace.FORMAL)

    # Path traversal rejected
    with pytest.raises(PathOutOfScopeError):
        tm.load_and_bind_task(
            f"{SIM_TASK_DIR}/../04_Production_Tasks/DY-DEV-001-04-V1.0.md",
            commit_sha=h0,
            namespace=TaskNamespace.SIMULATED,
        )

    # ClaimManager refusing main branch or formal directory
    with pytest.raises(BranchWriteForbiddenError):
        IsolatedClaimManager(
            adapter, claim_branch="main", claim_directory=SIM_CLAIM_DIR, executor_id="executor-alpha"
        )
    with pytest.raises(PathOutOfScopeError):
        IsolatedClaimManager(
            adapter,
            claim_branch=ISOLATED_BRANCH,
            claim_directory="04_Production_Tasks/claims",
            executor_id="executor-alpha",
        )


# =====================================================================
# 9 & 10. Exact Operation-Id matching + Timeout UNKNOWN_FROZEN & Reconciliation
# =====================================================================


def test_09_and_10_timeout_freeze_exact_op_id_reconcile_and_duplicate_marker_rejection() -> None:
    server = InMemoryGitHubServer()
    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json": _valid_engineering_task("DY-DEV-904-01", 1)},
    )
    adapter = _make_adapter(server)
    tm = TaskManager(adapter)
    cand = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-01.task.json", commit_sha=h0, namespace=TaskNamespace.SIMULATED
    )

    # Simulate timeout on GraphQL POST (request never landed yet -> in-flight!)
    def timeout_hook(srv: InMemoryGitHubServer, gql_input: dict[str, Any]) -> HttpResponse | None:
        raise GitHubTimeoutError("Simulated network timeout during GraphQL claim")

    server.gql_hook = timeout_hook
    cm = IsolatedClaimManager(
        adapter, claim_branch=ISOLATED_BRANCH, claim_directory=SIM_CLAIM_DIR, executor_id="executor-alpha"
    )
    res_frozen = cm.claim_task(cand, operation_id="op-claim-exact-0001")
    assert res_frozen.outcome is ClaimOutcome.UNKNOWN_FROZEN
    assert res_frozen.frozen is True
    assert res_frozen.auto_retry_allowed is False
    assert res_frozen.execution_triggered is False

    # Pre-request intent MUST be saved in journal
    saved = cm.journal.get("op-claim-exact-0001")
    assert saved is not None
    assert saved.state == "UNKNOWN_FROZEN"
    assert saved.expected_branch_sha == h0

    # Any new claim attempt on frozen key MUST be blocked with ClaimFrozenError
    with pytest.raises(ClaimFrozenError):
        cm.claim_task(cand)

    # Reconcile while HEAD unchanged -> stays UNKNOWN_FROZEN (may still be in-flight!)
    rec_inflight = cm.reconcile_frozen_claim("op-claim-exact-0001")
    assert rec_inflight.outcome is ClaimOutcome.UNKNOWN_FROZEN
    assert rec_inflight.reconciliation is not None
    assert rec_inflight.reconciliation.outcome == "UNKNOWN_IN_FLIGHT_OR_UNAPPLIED"

    # Now simulate a commit containing DUPLICATE Operation-Id markers -> MUST stay UNKNOWN_FROZEN!
    server.gql_hook = None
    fake_claim_bytes = (
        json.dumps(
            {
                "schema_version": "1.0",
                "namespace": "simulated",
                "claim_key": "DY-DEV-904-01@r1",
                "repo": "2199209986/DouyinAIStudio",
                "task_id": "DY-DEV-904-01",
                "task_kind": "engineering",
                "revision": 1,
                "task_path": cand.binding.task_path,
                "task_commit_sha": h0,
                "task_blob_sha": cand.binding.blob_sha,
                "task_content_sha256": cand.binding.content_sha256,
                "executor_id": "executor-alpha",
                "operation_id": "op-claim-exact-0001",
                "claimed_at": saved.created_at,
                "claim_status": "CLAIMED_ISOLATED_PROTOTYPE",
                "formal_execution_authorized": False,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")

    server.commit_files(
        ISOLATED_BRANCH,
        {saved.claim_path: fake_claim_bytes},
        message="spoof\n\nOperation-Id: op-spoof-99999999\nOperation-Id: op-claim-exact-0001",
    )
    rec_dup = cm.reconcile_frozen_claim("op-claim-exact-0001")
    assert rec_dup.outcome is ClaimOutcome.UNKNOWN_FROZEN
    assert rec_dup.reconciliation is not None
    assert rec_dup.reconciliation.outcome == "UNKNOWN_AMBIGUOUS_OP_ID"

    # Now test clean exact standalone-line recovery on a separate task where request DID land before timeout
    h2 = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-02.task.json": _valid_engineering_task("DY-DEV-904-02", 1)},
    )
    cand2 = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-02.task.json", commit_sha=h2, namespace=TaskNamespace.SIMULATED
    )

    def commit_then_timeout_hook(
        srv: InMemoryGitHubServer, gql_input: dict[str, Any]
    ) -> HttpResponse | None:
        # Commit succeeds on GitHub server, then client experiences response timeout!
        add = gql_input["fileChanges"]["additions"][0]
        msg = f"{gql_input['message']['headline']}\n\n{gql_input['message']['body']}"
        srv.commit_files(ISOLATED_BRANCH, {add["path"]: base64.b64decode(add["contents"])}, message=msg)
        raise GitHubTimeoutError("Timeout after server committed")

    server.gql_hook = commit_then_timeout_hook
    res_frozen2 = cm.claim_task(cand2, operation_id="op-claim-exact-0002")
    assert res_frozen2.outcome is ClaimOutcome.UNKNOWN_FROZEN

    server.gql_hook = None
    rec_verified = cm.reconcile_frozen_claim("op-claim-exact-0002")
    assert rec_verified.outcome is ClaimOutcome.CLAIMED_VERIFIED_BY_OP_ID
    assert rec_verified.frozen is False
    assert rec_verified.auto_retry_allowed is False
    assert rec_verified.execution_triggered is False


# =====================================================================
# 11 & 12. Namespace isolation + Restart Recovery of Existing Claims
# =====================================================================


def test_11_and_12_namespace_isolation_and_restart_recovery(tmp_path: Path) -> None:
    server = InMemoryGitHubServer()
    formal_commit = server.commit_files(
        "main",
        {"04_Production_Tasks/DY-DEV-001-04-V1.0.md": b"# Formal Markdown Task\n"},
    )
    sim_commit = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-09.task.json": _valid_engineering_task("DY-DEV-904-09", 1)},
    )

    # Formal read-only scan works completely independently of simulated claims
    tm = TaskManager(_make_adapter(server))
    formal_disc = tm.discover_candidates(
        "04_Production_Tasks", commit_sha=formal_commit, namespace=TaskNamespace.FORMAL
    )
    assert len(formal_disc.candidates) == 1
    assert formal_disc.candidates[0].task_type is CandidateTaskType.MARKDOWN_DISPATCH
    assert formal_disc.candidates[0].isolated_claim_eligible is False

    # Process instance 1 claims simulated task with file-backed isolated journal
    journal_file = tmp_path / "isolated_claim_journal.json"
    cand_sim = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-09.task.json",
        commit_sha=sim_commit,
        namespace=TaskNamespace.SIMULATED,
    )
    cm_before_restart = IsolatedClaimManager(
        _make_adapter(server),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-restart-1",
        journal=ClaimAttemptJournal(journal_file),
    )
    res_claim = cm_before_restart.claim_task(cand_sim)
    assert res_claim.outcome is ClaimOutcome.CLAIMED

    # Simulate complete process restart: brand-new adapter, brand-new ClaimManager, reloaded journal
    cm_after_restart = IsolatedClaimManager(
        _make_adapter(server),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-restart-2",
        journal=ClaimAttemptJournal(journal_file),
    )
    recovered = cm_after_restart.recover_all_claims()
    assert len(recovered) == 1
    assert recovered[0].record.task_id == "DY-DEV-904-09"
    assert recovered[0].record.revision == 1
    assert recovered[0].record.executor_id == "executor-restart-1"
    assert recovered[0].record.operation_id == res_claim.operation_id
    assert recovered[0].record.formal_execution_authorized is False

    # Reloaded journal preserved pre-request record across restart
    assert cm_after_restart.journal.get(res_claim.operation_id or "") is not None

    # Attempting to claim again after restart detects ALREADY_CLAIMED without overwriting
    res_post_restart = cm_after_restart.claim_task(cand_sim)
    assert res_post_restart.outcome is ClaimOutcome.ALREADY_CLAIMED
    assert res_post_restart.existing_claim is not None
    assert res_post_restart.existing_claim.executor_id == "executor-restart-1"


# =====================================================================
# 13. Stage 4 Stop-Gate & Safety Switch Invariants
# =====================================================================


def test_13_stage4_safety_switches_and_stop_gate_invariants() -> None:
    cfg = RuntimeSafetyConfig()
    assert cfg.production_enabled is False
    assert cfg.review_enabled is False
    assert cfg.publishing_enabled is False
    assert cfg.analytics_enabled is False
    with pytest.raises(PublishingDisabledError):
        cfg.assert_publishing_allowed()

    # Confirm no lease renewal, expiry takeover, worker, scheduler, or wakeup methods exist
    for forbidden_attr in (
        "renew_lease",
        "takeover_expired_lease",
        "start_worker",
        "run_scheduler",
        "wake_gpt",
        "wake_antigravity",
        "publish_to_douyin",
    ):
        assert not hasattr(IsolatedClaimManager, forbidden_attr)
        assert not hasattr(TaskManager, forbidden_attr)


# =====================================================================
# DY-DEV-001-04-R1 V1.0 Security Hardening & Fault Injection Tests
# =====================================================================


def test_r1_p0_01_forged_candidate_formal_disguise_non_initial_status_and_no_bypass() -> None:
    from adapters.github_adapter import compute_sha256
    from core.task_manager import BoundTaskCandidate, TaskVersionBinding

    server = InMemoryGitHubServer()
    completed_bytes = _valid_engineering_task("DY-DEV-904-11", revision=1, status="COMPLETED")
    invalid_schema_doc = json.loads(_valid_engineering_task("DY-DEV-904-12", revision=1).decode())
    invalid_schema_doc["extra_forged_field"] = True
    invalid_bytes = json.dumps(invalid_schema_doc).encode("utf-8")
    formal_bytes = _valid_engineering_task("DY-DEV-001-04", revision=1, status="PENDING")

    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_TASK_DIR}/DY-DEV-904-11.task.json": completed_bytes,
            f"{SIM_TASK_DIR}/DY-DEV-904-12.task.json": invalid_bytes,
            "04_Production_Tasks/DY-DEV-001-04.task.json": formal_bytes,
        },
    )
    adapter = _make_adapter(server)
    cm = IsolatedClaimManager(
        adapter,
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-r1-sec",
    )

    # 1. Attempting to pass removed bypass parameter verify_task_snapshot=False MUST raise TypeError
    forged_completed = BoundTaskCandidate(
        namespace=TaskNamespace.SIMULATED,
        task_type=CandidateTaskType.ENGINEERING_JSON,
        task_kind="engineering",
        task_id="DY-DEV-904-11",
        revision=1,
        status="PENDING",  # Forged! Remote file is COMPLETED
        binding=TaskVersionBinding(
            repo="2199209986/DouyinAIStudio",
            task_path=f"{SIM_TASK_DIR}/DY-DEV-904-11.task.json",
            task_commit_sha=h0,
            blob_sha=compute_git_blob_sha(completed_bytes),
            content_sha256=compute_sha256(completed_bytes),
        ),
        schema_valid=True,
        formal_authorized=False,
        isolated_claim_eligible=True,
    )
    with pytest.raises(TypeError):
        cm.claim_task(forged_completed, verify_task_snapshot=False)  # type: ignore[call-arg]

    # 2. Forged non-initial status (remote is COMPLETED, caller faked PENDING) MUST be rejected!
    with pytest.raises(ClaimAuthorizationError, match="NOT eligible"):
        cm.claim_task(forged_completed)

    # 3. Forged invalid-schema candidate (caller faked schema_valid=True) MUST be rejected!
    forged_invalid_schema = BoundTaskCandidate(
        namespace=TaskNamespace.SIMULATED,
        task_type=CandidateTaskType.ENGINEERING_JSON,
        task_kind="engineering",
        task_id="DY-DEV-904-12",
        revision=1,
        status="PENDING",
        binding=TaskVersionBinding(
            repo="2199209986/DouyinAIStudio",
            task_path=f"{SIM_TASK_DIR}/DY-DEV-904-12.task.json",
            task_commit_sha=h0,
            blob_sha=compute_git_blob_sha(invalid_bytes),
            content_sha256=compute_sha256(invalid_bytes),
        ),
        schema_valid=True,
        formal_authorized=False,
        isolated_claim_eligible=True,
    )
    with pytest.raises(TaskValidationError):
        cm.claim_task(forged_invalid_schema)

    # 4. Formal path disguised with namespace=SIMULATED MUST be rejected!
    forged_formal_path = BoundTaskCandidate(
        namespace=TaskNamespace.SIMULATED,
        task_type=CandidateTaskType.ENGINEERING_JSON,
        task_kind="engineering",
        task_id="DY-DEV-001-04",
        revision=1,
        status="PENDING",
        binding=TaskVersionBinding(
            repo="2199209986/DouyinAIStudio",
            task_path="04_Production_Tasks/DY-DEV-001-04.task.json",
            task_commit_sha=h0,
            blob_sha=compute_git_blob_sha(formal_bytes),
            content_sha256=compute_sha256(formal_bytes),
        ),
        schema_valid=True,
        formal_authorized=False,
        isolated_claim_eligible=True,
    )
    with pytest.raises(TaskNamespaceViolationError):
        cm.claim_task(forged_formal_path)
    assert server.branches[ISOLATED_BRANCH] == h0


def test_r1_p0_02_real_transport_requires_durable_journal() -> None:
    from adapters.github_adapter import GhCliApiTransport, UrllibHttpTransport
    from core.claim_manager import ClaimJournalError

    policy = GitHubScopePolicy(
        owner="2199209986",
        repo="DouyinAIStudio",
        allowed_read_branches=frozenset({"main", ISOLATED_BRANCH}),
        allowed_write_branches=frozenset({ISOLATED_BRANCH}),
        allowed_read_prefixes=("04_Production_Tasks/", "11_Tests/"),
        allowed_write_prefixes=("11_Tests/sandbox_probes/",),
    )
    for real_transport in (GhCliApiTransport(), UrllibHttpTransport()):
        real_adapter = GitHubAdapter(policy, transport=real_transport)
        with pytest.raises(ClaimJournalError, match="durable file-backed"):
            IsolatedClaimManager(
                real_adapter,
                claim_branch=ISOLATED_BRANCH,
                claim_directory=SIM_CLAIM_DIR,
                executor_id="executor-live-check",
            )


def test_r1_p0_02_crash_at_pending_before_send_freezes_after_restart_and_reconciles(
    tmp_path: Path,
) -> None:
    server = InMemoryGitHubServer()
    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-20.task.json": _valid_engineering_task("DY-DEV-904-20", 1)},
    )
    journal_file = tmp_path / "durable_crash_journal.json"
    tm = TaskManager(_make_adapter(server))
    cand = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-20.task.json",
        commit_sha=h0,
        namespace=TaskNamespace.SIMULATED,
    )

    # Simulate abrupt process crash (BaseException / SystemExit) AFTER PENDING_BEFORE_SEND
    # was atomically persisted and AFTER server committed, BEFORE client updated journal!
    def power_loss_after_server_commit(
        srv: InMemoryGitHubServer, gql_input: dict[str, Any]
    ) -> HttpResponse | None:
        add = gql_input["fileChanges"]["additions"][0]
        msg = f"{gql_input['message']['headline']}\n\n{gql_input['message']['body']}"
        srv.commit_files(
            ISOLATED_BRANCH,
            {add["path"]: base64.b64decode(add["contents"])},
            message=msg,
        )
        raise SystemExit("Simulated sudden power loss after GraphQL commit")

    server.gql_hook = power_loss_after_server_commit
    cm_before_crash = IsolatedClaimManager(
        _make_adapter(server),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-crash-1",
        journal=ClaimAttemptJournal(journal_file),
    )
    with pytest.raises(SystemExit):
        cm_before_crash.claim_task(cand, operation_id="op-crash-pending-001")

    # Restart with a brand-new manager loading the durable journal file!
    server.gql_hook = None
    reloaded_journal = ClaimAttemptJournal(journal_file)
    unresolved = reloaded_journal.list_unresolved_attempts()
    assert len(unresolved) == 1
    assert unresolved[0].operation_id == "op-crash-pending-001"
    assert unresolved[0].state == "PENDING_BEFORE_SEND"

    cm_after_restart = IsolatedClaimManager(
        _make_adapter(server),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-crash-1",
        journal=reloaded_journal,
    )
    # Default-frozen after restart: MUST block any new claim attempt!
    with pytest.raises(ClaimFrozenError, match="PENDING_BEFORE_SEND"):
        cm_after_restart.claim_task(cand)

    # Explicit reconciliation proves our exact Operation-Id committed before power loss
    rec = cm_after_restart.reconcile_frozen_claim("op-crash-pending-001")
    assert rec.outcome is ClaimOutcome.CLAIMED_VERIFIED_BY_OP_ID
    assert rec.frozen is False
    assert rec.auto_retry_allowed is False
    assert rec.execution_triggered is False
    assert reloaded_journal.list_unresolved_attempts() == ()


def test_r1_p0_02_journal_corruption_interrupted_write_and_duplicate_op_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import core.claim_manager as cm_mod
    from core.claim_manager import (
        ClaimJournalCorruptError,
        ClaimJournalError,
        DuplicateOperationIdError,
        PendingClaimAttempt,
    )

    journal_file = tmp_path / "atomic_journal.json"
    j = ClaimAttemptJournal(journal_file)
    first = PendingClaimAttempt(
        operation_id="op-unique-hist-0001",
        claim_key="DY-DEV-904-21@r1",
        task_id="DY-DEV-904-21",
        revision=1,
        executor_id="executor-j1",
        claim_branch=ISOLATED_BRANCH,
        claim_path=f"{SIM_CLAIM_DIR}/DY-DEV-904-21__rev1.claim.json",
        expected_branch_sha="a" * 40,
        payload_sha256="b" * 64,
        created_at="2026-12-25T04:00:00Z",
        state="CLAIMED",
    )
    j.record_new(first)

    # 1. Duplicate operation_id MUST NOT overwrite history!
    with pytest.raises(DuplicateOperationIdError):
        j.record_new(first)

    # 2. Interrupted atomic persistence (os.replace fails) leaves original journal intact!
    def fail_replace(src: Any, dst: Any) -> None:
        raise OSError("Simulated disk I/O interruption during os.replace")

    monkeypatch.setattr(cm_mod.os, "replace", fail_replace)
    second = PendingClaimAttempt(
        operation_id="op-unique-hist-0002",
        claim_key="DY-DEV-904-22@r1",
        task_id="DY-DEV-904-22",
        revision=1,
        executor_id="executor-j1",
        claim_branch=ISOLATED_BRANCH,
        claim_path=f"{SIM_CLAIM_DIR}/DY-DEV-904-22__rev1.claim.json",
        expected_branch_sha="a" * 40,
        payload_sha256="c" * 64,
        created_at="2026-12-25T04:01:00Z",
        state="PENDING_BEFORE_SEND",
    )
    with pytest.raises(ClaimJournalError, match="Atomic journal persistence failed"):
        j.record_new(second)

    monkeypatch.undo()
    # Original journal file still intact with ONLY first record (no partial corruption!)
    reloaded = ClaimAttemptJournal(journal_file)
    assert [a.operation_id for a in reloaded.all_attempts()] == ["op-unique-hist-0001"]

    # 3. Corrupted / checksum-tampered journal file MUST fail closed!
    bad_file = tmp_path / "corrupt_journal.json"
    bad_file.write_text('{"schema_version": "1.0", "journal_sha256": "deadbeef", "attempts": {}}', encoding="utf-8")
    with pytest.raises(ClaimJournalCorruptError, match="checksum mismatch"):
        ClaimAttemptJournal(bad_file)

    trunc_file = tmp_path / "truncated_journal.json"
    trunc_file.write_text('{"schema_version": "1.0", "attempts": {', encoding="utf-8")
    with pytest.raises(ClaimJournalCorruptError):
        ClaimAttemptJournal(trunc_file)


def test_r1_p0_02_http_5xx_readback_mismatch_and_post_conflict_query_failure_all_freeze(
    tmp_path: Path,
) -> None:
    # A. HTTP 503 during GraphQL claim -> UNKNOWN_FROZEN
    server_5xx = InMemoryGitHubServer()
    h0 = server_5xx.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-25.task.json": _valid_engineering_task("DY-DEV-904-25", 1)},
    )
    cand_5xx = TaskManager(_make_adapter(server_5xx)).load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-25.task.json", commit_sha=h0, namespace=TaskNamespace.SIMULATED
    )
    server_5xx.gql_hook = lambda srv, inp: InMemoryGitHubServer._json_resp(
        503, {"message": "Service Unavailable"}
    )
    j_5xx = ClaimAttemptJournal(tmp_path / "j_5xx.json")
    cm_5xx = IsolatedClaimManager(
        _make_adapter(server_5xx),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-5xx",
        journal=j_5xx,
    )
    res_5xx = cm_5xx.claim_task(cand_5xx, operation_id="op-err-503-00001")
    assert res_5xx.outcome is ClaimOutcome.UNKNOWN_FROZEN
    assert res_5xx.frozen is True
    assert res_5xx.auto_retry_allowed is False
    assert j_5xx.get("op-err-503-00001").state == "UNKNOWN_FROZEN"

    # B. Post-write read-back failure (returned commit message lacks exact Operation-Id) -> UNKNOWN_FROZEN
    server_rb = InMemoryGitHubServer()
    h_rb = server_rb.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-26.task.json": _valid_engineering_task("DY-DEV-904-26", 1)},
    )
    cand_rb = TaskManager(_make_adapter(server_rb)).load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-26.task.json", commit_sha=h_rb, namespace=TaskNamespace.SIMULATED
    )

    def bad_readback_hook(srv: InMemoryGitHubServer, inp: dict[str, Any]) -> HttpResponse:
        add = inp["fileChanges"]["additions"][0]
        # Commit lands with stripped Operation-Id -> post-write read-back raises GitHubReadbackMismatchError!
        oid = srv.commit_files(
            ISOLATED_BRANCH,
            {add["path"]: base64.b64decode(add["contents"])},
            message="stripped trailer message",
        )
        return InMemoryGitHubServer._json_resp(
            200, {"data": {"createCommitOnBranch": {"commit": {"oid": oid, "message": "stripped"}}}}
        )

    server_rb.gql_hook = bad_readback_hook
    j_rb = ClaimAttemptJournal(tmp_path / "j_rb.json")
    cm_rb = IsolatedClaimManager(
        _make_adapter(server_rb),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-rb",
        journal=j_rb,
    )
    res_rb = cm_rb.claim_task(cand_rb, operation_id="op-err-readback-01")
    assert res_rb.outcome is ClaimOutcome.UNKNOWN_FROZEN
    assert res_rb.frozen is True
    assert res_rb.auto_retry_allowed is False
    assert j_rb.get("op-err-readback-01").state == "UNKNOWN_FROZEN"

    # C. Conflict followed by post-conflict remote query failure -> UNKNOWN_FROZEN
    server_cf = InMemoryGitHubServer()
    h_cf = server_cf.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-27.task.json": _valid_engineering_task("DY-DEV-904-27", 1)},
    )
    cand_cf = TaskManager(_make_adapter(server_cf)).load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-27.task.json", commit_sha=h_cf, namespace=TaskNamespace.SIMULATED
    )
    fail_next_get_ref = {"armed": False}
    orig_request = server_cf.request

    def flaky_after_conflict(
        method: str, url: str, headers: Mapping[str, str], body: bytes | None = None, timeout: float = 15.0
    ) -> HttpResponse:
        if fail_next_get_ref["armed"] and method == "GET" and "/git/ref/heads/" in url:
            raise GitHubTimeoutError("Timeout during post-conflict get_ref")
        return orig_request(method, url, headers, body, timeout)

    def stale_then_arm(srv: InMemoryGitHubServer, inp: dict[str, Any]) -> HttpResponse:
        fail_next_get_ref["armed"] = True
        return InMemoryGitHubServer._json_resp(
            200,
            {"data": None, "errors": [{"type": "STALE_DATA", "message": "Expected branch to point to ..."}]},
        )

    server_cf.gql_hook = stale_then_arm
    server_cf.request = flaky_after_conflict  # type: ignore[method-assign]
    j_cf = ClaimAttemptJournal(tmp_path / "j_cf.json")
    cm_cf = IsolatedClaimManager(
        _make_adapter(server_cf),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-cf",
        journal=j_cf,
    )
    res_cf = cm_cf.claim_task(cand_cf, operation_id="op-err-postcf-001")
    assert res_cf.outcome is ClaimOutcome.UNKNOWN_FROZEN
    assert res_cf.frozen is True
    assert res_cf.auto_retry_allowed is False
    assert j_cf.get("op-err-postcf-001").state == "UNKNOWN_FROZEN"


def test_r1_p1_03_unclaimed_higher_revision_and_same_rev_content_conflict_rejected() -> None:
    # A. Higher revision published (UNCLAIMED) -> old revision rejected WITHOUT known_latest_revision hint!
    server = InMemoryGitHubServer()
    h0 = server.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_TASK_DIR}/DY-DEV-904-30_r1.task.json": _valid_engineering_task("DY-DEV-904-30", revision=1),
            f"{SIM_TASK_DIR}/DY-DEV-904-30_r2.task.json": _valid_engineering_task("DY-DEV-904-30", revision=2),
        },
    )
    adapter = _make_adapter(server)
    tm = TaskManager(adapter)
    cand_r1 = tm.load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-30_r1.task.json", commit_sha=h0, namespace=TaskNamespace.SIMULATED
    )
    cm = IsolatedClaimManager(
        adapter,
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-ver-auth",
    )
    # Note: rev 2 is NOT claimed AND no known_latest_revision hint is passed!
    res = cm.claim_task(cand_r1)
    assert res.outcome is ClaimOutcome.STALE_REVISION_REJECTED
    assert res.existing_claim is None
    assert "unclaimed" in res.detail.lower()
    assert server.branches[ISOLATED_BRANCH] == h0

    # B. Same (task_id, revision) appearing in two files with DIFFERENT content -> TaskVersionConflictError!
    server_dup = InMemoryGitHubServer()
    t1 = _valid_engineering_task("DY-DEV-904-31", revision=1)
    t2_obj = json.loads(t1.decode("utf-8"))
    t2_obj["objective"] = "Conflicting different objective for same task_id and revision!"
    t2 = (json.dumps(t2_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    h_dup = server_dup.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_TASK_DIR}/DY-DEV-904-31_a.task.json": t1,
            f"{SIM_TASK_DIR}/DY-DEV-904-31_b.task.json": t2,
        },
    )
    ad_dup = _make_adapter(server_dup)
    cand_dup = TaskManager(ad_dup).load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-31_a.task.json", commit_sha=h_dup, namespace=TaskNamespace.SIMULATED
    )
    cm_dup = IsolatedClaimManager(
        ad_dup, claim_branch=ISOLATED_BRANCH, claim_directory=SIM_CLAIM_DIR, executor_id="executor-ver-dup"
    )
    with pytest.raises(TaskVersionConflictError, match="Conflicting content"):
        cm_dup.claim_task(cand_dup)

    # C. Corrupt/unverifiable JSON in authoritative task directory -> cannot confirm latest -> FAIL CLOSED!
    server_bad = InMemoryGitHubServer()
    h_bad = server_bad.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_TASK_DIR}/DY-DEV-904-32.task.json": _valid_engineering_task("DY-DEV-904-32", revision=1),
            f"{SIM_TASK_DIR}/mystery_corrupt.task.json": b"{corrupt json",
        },
    )
    ad_bad = _make_adapter(server_bad)
    cand_bad = TaskManager(ad_bad).load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-32.task.json", commit_sha=h_bad, namespace=TaskNamespace.SIMULATED
    )
    cm_bad = IsolatedClaimManager(
        ad_bad, claim_branch=ISOLATED_BRANCH, claim_directory=SIM_CLAIM_DIR, executor_id="executor-ver-bad"
    )
    with pytest.raises(TaskVersionConflictError, match="Cannot confirm authoritative latest revision"):
        cm_bad.claim_task(cand_bad)


@pytest.mark.parametrize(
    "mutator_name,mutator",
    [
        ("unknown_field", lambda d: d.__setitem__("unknown_extra", "evil")),
        ("bool_as_int_revision", lambda d: d.__setitem__("revision", True)),
        ("str_revision", lambda d: d.__setitem__("revision", "1")),
        ("bad_datetime", lambda d: d.__setitem__("claimed_at", "2026-99-99T99:99:99Z")),
        ("bad_sha256", lambda d: d.__setitem__("task_content_sha256", "not-64-hex")),
        ("bad_status", lambda d: d.__setitem__("claim_status", "AUTHORIZED_FORMAL")),
        ("formal_auth_true", lambda d: d.__setitem__("formal_execution_authorized", True)),
        ("wrong_repo", lambda d: d.__setitem__("repo", "attacker/other-repo")),
        ("formal_task_path", lambda d: d.__setitem__("task_path", "04_Production_Tasks/DY-DEV-001-04.task.json")),
        ("kind_id_mismatch", lambda d: d.__setitem__("task_kind", "work")),
    ],
)
def test_r1_p1_04_corrupt_or_forged_claim_record_stops_recovery_and_claiming(
    mutator_name: str, mutator: Any
) -> None:
    from adapters.github_adapter import compute_sha256
    from core.claim_manager import ClaimRecordCorruptError

    server = InMemoryGitHubServer()
    t_bytes = _valid_engineering_task("DY-DEV-904-40", revision=1)
    h_seed = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-40.task.json": t_bytes},
    )
    base_claim: dict[str, Any] = {
        "schema_version": "1.0",
        "namespace": "simulated",
        "claim_key": "DY-DEV-904-40@r1",
        "repo": "2199209986/DouyinAIStudio",
        "task_id": "DY-DEV-904-40",
        "task_kind": "engineering",
        "revision": 1,
        "task_path": f"{SIM_TASK_DIR}/DY-DEV-904-40.task.json",
        "task_commit_sha": h_seed,
        "task_blob_sha": compute_git_blob_sha(t_bytes),
        "task_content_sha256": compute_sha256(t_bytes),
        "executor_id": "executor-forger",
        "operation_id": "op-forged-rec-0001",
        "claimed_at": "2026-12-25T04:00:00Z",
        "claim_status": "CLAIMED_ISOLATED_PROTOTYPE",
        "formal_execution_authorized": False,
    }
    mutator(base_claim)

    h_corrupt = server.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_CLAIM_DIR}/DY-DEV-904-40__rev1.claim.json": json.dumps(base_claim).encode("utf-8"),
        },
    )
    adapter = _make_adapter(server)
    cm = IsolatedClaimManager(
        adapter, claim_branch=ISOLATED_BRANCH, claim_directory=SIM_CLAIM_DIR, executor_id="executor-audit"
    )
    # Batch recovery MUST fail closed on corrupt record (never ignore!)
    with pytest.raises(ClaimRecordCorruptError):
        cm.recover_all_claims(ref=h_corrupt)

    # Claiming MUST also stop and fail closed (never treat corrupt claim as non-existent!)
    cand = TaskManager(adapter).load_and_bind_task(
        f"{SIM_TASK_DIR}/DY-DEV-904-40.task.json", commit_sha=h_corrupt, namespace=TaskNamespace.SIMULATED
    )
    with pytest.raises(ClaimRecordCorruptError):
        cm.claim_task(cand)


def test_r1_p1_04_mismatched_claim_filename_stops_batch_recovery() -> None:
    from adapters.github_adapter import compute_sha256
    from core.claim_manager import ClaimRecordCorruptError

    server = InMemoryGitHubServer()
    t_bytes = _valid_engineering_task("DY-DEV-904-41", revision=1)
    h_seed = server.commit_files(
        ISOLATED_BRANCH,
        {f"{SIM_TASK_DIR}/DY-DEV-904-41.task.json": t_bytes},
    )
    valid_rec = {
        "schema_version": "1.0",
        "namespace": "simulated",
        "claim_key": "DY-DEV-904-41@r1",
        "repo": "2199209986/DouyinAIStudio",
        "task_id": "DY-DEV-904-41",
        "task_kind": "engineering",
        "revision": 1,
        "task_path": f"{SIM_TASK_DIR}/DY-DEV-904-41.task.json",
        "task_commit_sha": h_seed,
        "task_blob_sha": compute_git_blob_sha(t_bytes),
        "task_content_sha256": compute_sha256(t_bytes),
        "executor_id": "executor-valid",
        "operation_id": "op-mismatch-fn-0001",
        "claimed_at": "2026-12-25T04:00:00Z",
        "claim_status": "CLAIMED_ISOLATED_PROTOTYPE",
        "formal_execution_authorized": False,
    }
    # Stored under WRONG filename DY-DEV-904-99__rev1.claim.json -> MUST fail closed!
    h_bad_fn = server.commit_files(
        ISOLATED_BRANCH,
        {
            f"{SIM_CLAIM_DIR}/DY-DEV-904-99__rev1.claim.json": json.dumps(valid_rec).encode("utf-8"),
        },
    )
    cm = IsolatedClaimManager(
        _make_adapter(server),
        claim_branch=ISOLATED_BRANCH,
        claim_directory=SIM_CLAIM_DIR,
        executor_id="executor-audit",
    )
    with pytest.raises(ClaimRecordCorruptError, match="Claim filename"):
        cm.recover_all_claims(ref=h_bad_fn)

