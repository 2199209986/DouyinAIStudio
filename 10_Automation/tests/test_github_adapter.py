"""Simulated unit & negative tests for GitHubAdapter (DY-DEV-001-03-R1 V1.0).

All tests in this module use an in-memory FakeTransport (ZERO live network calls).
Live GitHub GraphQL/REST verification is executed and reported separately.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import pytest

from adapters.github_adapter import (
    CONTENTS_API_MAX_ENTRIES,
    GITHUB_ACCEPT_HEADER,
    GITHUB_API_VERSION,
    BranchWriteForbiddenError,
    GhCliApiTransport,
    GitHubAdapter,
    GitHubAuthenticationError,
    GitHubConflictError,
    GitHubIncompleteListingError,
    GitHubNetworkError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubReadbackMismatchError,
    GitHubScopePolicy,
    GitHubServerError,
    GitHubTimeoutError,
    GitHubUntrustedSourceError,
    HttpResponse,
    PathOutOfScopeError,
    ScopeViolationError,
    compute_git_blob_sha,
    compute_sha256,
    sanitize_secrets,
)
from core.state_machine import ActorRole, BlockContext, TaskKind, TaskStateMachine, TaskStatus

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40
COMMIT_C = "c" * 40
TREE_ROOT = "d" * 40
TREE_DIR = "e" * 40
FAKE_SECRET = "ghp_1234567890abcdef1234567890abcdef1234"


class StaticTokenProvider:
    def __init__(self, token: str | None) -> None:
        self._token = token

    def get_token(self) -> str | None:
        return self._token


@dataclass
class RecordedCall:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None


class FakeTransport:
    def __init__(self, handler: Callable[[str, str, Mapping[str, str], bytes | None], HttpResponse]) -> None:
        self._handler = handler
        self.calls: list[RecordedCall] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        self.calls.append(RecordedCall(method=method, url=url, headers=dict(headers), body=body))
        return self._handler(method, url, headers, body)


def _json_resp(status: int, payload: Any, headers: Mapping[str, str] | None = None) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers=dict(headers or {}),
        body=json.dumps(payload).encode("utf-8"),
    )


def _make_policy() -> GitHubScopePolicy:
    return GitHubScopePolicy(
        owner="2199209986",
        repo="DouyinAIStudio",
        allowed_read_branches=frozenset({"main", "feat/dy-auto-001"}),
        allowed_write_branches=frozenset({"test/dy-auto-001-03-probe"}),
        allowed_write_prefixes=("11_Tests/sandbox_probes/",),
    )


def _file_payload(path: str, raw: bytes) -> dict[str, Any]:
    return {
        "type": "file",
        "path": path,
        "sha": compute_git_blob_sha(raw),
        "size": len(raw),
        "encoding": "base64",
        "content": base64.b64encode(raw).decode("ascii"),
    }


def _commit_payload(
    sha: str,
    message: str,
    *,
    parents: list[str] | None = None,
    tree_sha: str = TREE_ROOT,
    login: str | None = "2199209986",
    verified: bool = True,
    reason: str = "valid",
) -> dict[str, Any]:
    return {
        "sha": sha,
        "commit": {
            "message": message,
            "tree": {"sha": tree_sha},
            "author": {"name": "Raw Name", "email": "raw@example.com"},
            "verification": {"verified": verified, "reason": reason},
        },
        "parents": [{"sha": p} for p in (parents or [])],
        "author": {"login": login} if login else None,
        "committer": {"login": login} if login else None,
    }


# =====================================================================
# Preserved original 18 Stage 3 tests (upgraded to atomic GraphQL & R1)
# =====================================================================


def test_normal_http_reads_fixed_commit_and_headers() -> None:
    content = b"# DY-DEV-001-03 test content\n"

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        assert headers["Accept"] == GITHUB_ACCEPT_HEADER
        assert headers["X-GitHub-Api-Version"] == GITHUB_API_VERSION
        if url.endswith("/git/ref/heads/feat/dy-auto-001"):
            return _json_resp(200, {"ref": "refs/heads/feat/dy-auto-001", "object": {"sha": COMMIT_A, "type": "commit"}})
        if url.endswith(f"/commits/{COMMIT_A}"):
            return _json_resp(200, _commit_payload(COMMIT_A, "test commit", parents=[COMMIT_C]))
        if f"/contents/04_Production_Tasks/DY-DEV-001-03-V1.0.md?ref={COMMIT_A}" in url:
            return _json_resp(200, _file_payload("04_Production_Tasks/DY-DEV-001-03-V1.0.md", content))
        return _json_resp(404, {"message": "Not Found"})

    transport = FakeTransport(handler)
    adapter = GitHubAdapter(_make_policy(), transport=transport)

    ref = adapter.get_ref("feat/dy-auto-001")
    assert ref.commit_sha == COMMIT_A

    commit = adapter.get_commit(COMMIT_A)
    assert commit.github_author_login == "2199209986"
    assert commit.signature_verified is True

    f = adapter.get_file("04_Production_Tasks/DY-DEV-001-03-V1.0.md", ref=COMMIT_A)
    assert f.content_bytes == content
    assert f.blob_sha == compute_git_blob_sha(content)
    assert f.content_sha256 == compute_sha256(content)


@pytest.mark.parametrize(
    ("status", "headers", "body", "expected_exc"),
    [
        (404, {}, {"message": "Not Found"}, GitHubNotFoundError),
        (401, {}, {"message": "Bad credentials"}, GitHubAuthenticationError),
        (403, {"X-RateLimit-Remaining": "50"}, {"message": "Resource not accessible by integration"}, GitHubPermissionError),
        (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1900000000"}, {"message": "API rate limit exceeded"}, GitHubRateLimitError),
        (429, {"Retry-After": "60"}, {"message": "Secondary rate limit"}, GitHubRateLimitError),
        (409, {}, {"message": "sha does not match"}, GitHubConflictError),
        (502, {}, {"message": "Bad Gateway"}, GitHubServerError),
        (503, {}, {"message": "Service Unavailable"}, GitHubServerError),
    ],
)
def test_http_error_classification(
    status: int,
    headers: dict[str, str],
    body: dict[str, Any],
    expected_exc: type[Exception],
) -> None:
    transport = FakeTransport(lambda m, u, h, b: _json_resp(status, body, headers))
    adapter = GitHubAdapter(_make_policy(), transport=transport)
    with pytest.raises(expected_exc) as exc_info:
        adapter.get_ref("main")
    if expected_exc is GitHubRateLimitError and status == 429:
        assert exc_info.value.retry_after_seconds == 60  # type: ignore[attr-defined]


def test_timeout_and_network_errors() -> None:
    def raise_timeout(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        raise GitHubTimeoutError("timed out")

    def raise_net(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        raise GitHubNetworkError("connection reset")

    with pytest.raises(GitHubTimeoutError):
        GitHubAdapter(_make_policy(), transport=FakeTransport(raise_timeout)).get_ref("main")
    with pytest.raises(GitHubNetworkError):
        GitHubAdapter(_make_policy(), transport=FakeTransport(raise_net)).get_ref("main")


def test_pagination_follows_link_next_and_blocks_cross_host_hijack() -> None:
    base = "https://api.github.com/repos/2199209986/DouyinAIStudio/contents/04_Production_Tasks"
    page2_url = f"{base}?ref={COMMIT_A}&per_page=2&page=2"

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        if "page=1" in url:
            return _json_resp(
                200,
                [
                    {"name": "t1.md", "path": "04_Production_Tasks/t1.md", "sha": COMMIT_A, "type": "file", "size": 10},
                    {"name": "t2.md", "path": "04_Production_Tasks/t2.md", "sha": COMMIT_B, "type": "file", "size": 20},
                ],
                headers={"Link": f'<{page2_url}>; rel="next", <{page2_url}>; rel="last"'},
            )
        if "page=2" in url:
            return _json_resp(
                200,
                [{"name": "t3.md", "path": "04_Production_Tasks/t3.md", "sha": COMMIT_C, "type": "file", "size": 30}],
            )
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(_make_policy(), transport=FakeTransport(handler))
    res = adapter.list_tasks_paginated("04_Production_Tasks", ref=COMMIT_A, per_page=2)
    assert res.pages_fetched == 2
    assert res.truncated is False
    assert res.completeness_verified is True
    assert [e.name for e in res.entries] == ["t1.md", "t2.md", "t3.md"]

    # Cross-host Link header hijack MUST be rejected
    evil_transport = FakeTransport(
        lambda m, u, h, b: _json_resp(
            200,
            [],
            headers={"Link": '<https://evil.example.com/steal?page=2>; rel="next"'},
        )
    )
    evil_adapter = GitHubAdapter(_make_policy(), transport=evil_transport)
    with pytest.raises(ScopeViolationError):
        evil_adapter.list_tasks_paginated("04_Production_Tasks", ref=COMMIT_A)


def test_scope_policy_blocks_out_of_scope_paths_traversal_and_protected_writes() -> None:
    with pytest.raises(BranchWriteForbiddenError):
        GitHubScopePolicy(owner="2199209986", repo="DouyinAIStudio", allowed_write_branches=frozenset({"main"}))
    with pytest.raises(PathOutOfScopeError):
        GitHubScopePolicy(
            owner="2199209986",
            repo="DouyinAIStudio",
            allowed_write_branches=frozenset({"test/probe"}),
            allowed_write_prefixes=("04_Production_Tasks/",),
        )

    adapter = GitHubAdapter(_make_policy(), token_provider=StaticTokenProvider(FAKE_SECRET))

    for bad_path in (
        "../secrets.txt",
        "04_Production_Tasks/../../.env",
        "04_Production_Tasks/%2e%2e/README.md",
        "/etc/passwd",
        "04_Production_Tasks\\task.md",
        "05_Assets/private.png",
    ):
        with pytest.raises(PathOutOfScopeError):
            adapter.get_file(bad_path, ref=COMMIT_A)

    with pytest.raises(BranchWriteForbiddenError):
        adapter.controlled_write_file(
            branch="main",
            path="11_Tests/sandbox_probes/a.txt",
            content_bytes=b"x",
            commit_message="nope",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
        )
    with pytest.raises(BranchWriteForbiddenError):
        adapter.controlled_write_file(
            branch="feat/dy-auto-001",
            path="11_Tests/sandbox_probes/a.txt",
            content_bytes=b"x",
            commit_message="nope",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
        )

    for bad_write in ("04_Production_Tasks/DY-DEV-001-03-V1.0.md", "07_Quality_Review/rev.json", "11_Tests/other.md"):
        with pytest.raises(PathOutOfScopeError):
            adapter.controlled_write_file(
                branch="test/dy-auto-001-03-probe",
                path=bad_write,
                content_bytes=b"x",
                commit_message="nope",
                expected_branch_sha=COMMIT_A,
                expected_file_sha=None,
            )


def test_controlled_write_optimistic_concurrency_duplicate_and_readback_verify() -> None:
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/probe.txt"
    payload_bytes = b"harmless probe line\n"
    blob_sha = compute_git_blob_sha(payload_bytes)
    state: dict[str, Any] = {"head": COMMIT_A, "files": {}, "messages": {}}

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        if method == "GET" and url.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": state["head"], "type": "commit"}})
        if method == "GET" and f"/contents/{path}" in url:
            if f"ref={COMMIT_B}" in url and path in state["files"]:
                return _json_resp(200, _file_payload(path, state["files"][path]))
            return _json_resp(404, {"message": "Not Found"})
        if method == "GET" and url.endswith(f"/commits/{COMMIT_B}"):
            return _json_resp(200, _commit_payload(COMMIT_B, state["messages"][COMMIT_B], parents=[COMMIT_A]))
        if method == "POST" and url.endswith("/graphql"):
            assert headers.get("Authorization") == f"Bearer {FAKE_SECRET}"
            req = json.loads((body or b"{}").decode("utf-8"))
            inp = req["variables"]["input"]
            if inp["expectedHeadOid"] != state["head"]:
                return _json_resp(
                    200,
                    {"errors": [{"message": f"Expected branch to point to {inp['expectedHeadOid']} but did not."}]},
                )
            add = inp["fileChanges"]["additions"][0]
            state["head"] = COMMIT_B
            state["files"][add["path"]] = base64.b64decode(add["contents"])
            msg = f"{inp['message']['headline']}\n\n{inp['message']['body']}"
            state["messages"][COMMIT_B] = msg
            return _json_resp(200, {"data": {"createCommitOnBranch": {"commit": {"oid": COMMIT_B, "message": msg}}}})
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(handler),
    )

    with pytest.raises(GitHubConflictError):
        adapter.controlled_write_file(
            branch=branch,
            path=path,
            content_bytes=payload_bytes,
            commit_message="stale branch",
            expected_branch_sha=COMMIT_C,
            expected_file_sha=None,
        )

    res = adapter.controlled_write_file(
        branch=branch,
        path=path,
        content_bytes=payload_bytes,
        commit_message="probe create",
        expected_branch_sha=COMMIT_A,
        expected_file_sha=None,
        operation_id="op-probe-atomic-01",
    )
    assert res.commit_sha == COMMIT_B
    assert res.blob_sha == blob_sha
    assert res.operation_id == "op-probe-atomic-01"
    assert res.atomic_expected_head_oid is True
    assert res.readback_verified is True

    with pytest.raises(GitHubConflictError):
        adapter.controlled_write_file(
            branch=branch,
            path=path,
            content_bytes=payload_bytes,
            commit_message="duplicate",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
        )


def test_readback_mismatch_raises_error() -> None:
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/mismatch.txt"
    written = b"expected bytes\n"
    corrupted = b"tampered bytes\n"

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        if method == "GET" and url.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_A, "type": "commit"}})
        if method == "GET" and f"ref={COMMIT_A}" in url:
            return _json_resp(404, {"message": "Not Found"})
        if method == "POST" and url.endswith("/graphql"):
            return _json_resp(200, {"data": {"createCommitOnBranch": {"commit": {"oid": COMMIT_B, "message": "probe\n\nOperation-Id: op-mismatch-001"}}}})
        if method == "GET" and f"ref={COMMIT_B}" in url:
            return _json_resp(200, _file_payload(path, corrupted))
        if method == "GET" and url.endswith(f"/commits/{COMMIT_B}"):
            return _json_resp(200, _commit_payload(COMMIT_B, "probe\n\nOperation-Id: op-mismatch-001", parents=[COMMIT_A]))
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(handler),
    )
    with pytest.raises(GitHubReadbackMismatchError):
        adapter.controlled_write_file(
            branch=branch,
            path=path,
            content_bytes=written,
            commit_message="probe mismatch",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
            operation_id="op-mismatch-001",
        )


def test_unknown_write_timeout_reconciliation_queries_first() -> None:
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/timeout_probe.txt"
    content = b"timeout probe\n"
    expected_sha256 = compute_sha256(content)
    op_id = "op-timeout-verify-01"

    # Case 1: Remote commit carries exact Operation-Id + parent + content SHA-256 -> APPLIED_VERIFIED_BY_OP_ID
    def handler_applied(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_B, "type": "commit"}})
        if f"/contents/{path}?ref={COMMIT_B}" in u:
            return _json_resp(200, _file_payload(path, content))
        if u.endswith(f"/commits/{COMMIT_B}"):
            return _json_resp(
                200,
                _commit_payload(COMMIT_B, f"probe\n\nOperation-Id: {op_id}", parents=[COMMIT_A]),
            )
        return _json_resp(404, {"message": "Not Found"})

    rec1 = GitHubAdapter(_make_policy(), transport=FakeTransport(handler_applied)).reconcile_unknown_write(
        branch=branch,
        path=path,
        expected_branch_sha=COMMIT_A,
        expected_content_sha256=expected_sha256,
        operation_id=op_id,
    )
    assert rec1.outcome == "APPLIED_VERIFIED_BY_OP_ID"
    assert rec1.matched_commit_sha == COMMIT_B
    assert rec1.auto_retry_allowed is False


def test_credential_redaction_and_missing_auth_blocked() -> None:
    leaked = f"Authorization: Bearer {FAKE_SECRET} and github_pat_abcdefghijklmnopqrstuvwxyz123456"
    redacted = sanitize_secrets(leaked)
    assert FAKE_SECRET not in redacted
    assert "github_pat_" not in redacted

    transport = FakeTransport(
        lambda m, u, h, b: _json_resp(401, {"message": f"Invalid token {FAKE_SECRET}"})
    )
    adapter = GitHubAdapter(_make_policy(), token_provider=StaticTokenProvider(FAKE_SECRET), transport=transport)
    assert FAKE_SECRET not in repr(adapter)
    with pytest.raises(GitHubAuthenticationError) as exc_info:
        adapter.get_ref("main")
    assert FAKE_SECRET not in str(exc_info.value)

    no_auth = GitHubAdapter(
        _make_policy(),
        transport=FakeTransport(
            lambda m, u, h, b: (
                _json_resp(200, {"object": {"sha": COMMIT_A, "type": "commit"}})
                if "/git/ref/" in u
                else _json_resp(404, {"message": "Not Found"})
            )
        ),
    )
    with pytest.raises(GitHubAuthenticationError):
        no_auth.controlled_write_file(
            branch="test/dy-auto-001-03-probe",
            path="11_Tests/sandbox_probes/unauth.txt",
            content_bytes=b"hello",
            commit_message="no token",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
        )


def test_provenance_rejects_forged_author_unsigned_readonly_and_local_objects() -> None:
    sm = TaskStateMachine("DY-DEV-001-03", TaskKind.ENGINEERING)
    for local_obj in (
        "ChatGPT",
        ActorRole.OPERATIONS_REVIEWER,
        BlockContext(prior_status=TaskStatus.PRODUCING, trusted=True),
        {"status": "APPROVED", "reviewer": "ChatGPT"},
        sm,
    ):
        with pytest.raises(GitHubUntrustedSourceError):
            GitHubAdapter.reject_untrusted_local_credential(local_obj)

    forged_transport = FakeTransport(
        lambda m, u, h, b: _json_resp(
            200,
            _commit_payload(COMMIT_A, "fake", login=None, verified=False, reason="unsigned"),
        )
    )
    forged = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=forged_transport,
    ).verify_commit_provenance(commit_sha=COMMIT_A, trusted_logins=["2199209986"])
    assert forged.remote_authorized is False
    assert forged.evidence_complete is False

    # Even a signed + admin + allowlisted commit remains remote_authorized=False in Stage 3 (evidence-only!)
    def trusted_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if f"/commits/{COMMIT_A}" in u:
            return _json_resp(200, _commit_payload(COMMIT_A, "verified commit", login="2199209986", verified=True))
        if "/collaborators/2199209986/permission" in u:
            return _json_resp(200, {"permission": "admin"})
        return _json_resp(404, {"message": "Not Found"})

    ev_res = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(trusted_handler),
    ).verify_commit_provenance(commit_sha=COMMIT_A, trusted_logins=["2199209986"])
    assert ev_res.evidence_complete is True
    assert ev_res.repo_permission == "admin"
    assert ev_res.signature_verified is True
    assert ev_res.remote_authorized is False


def test_gh_cli_api_transport_parses_http_include_output() -> None:
    raw = (
        b"HTTP/2.0 200 OK\r\n"
        b"X-Github-Api-Version-Selected: 2022-11-28\r\n"
        b"X-RateLimit-Remaining: 4999\r\n"
        b"\r\n"
        b'{"ok": true}'
    )
    resp = GhCliApiTransport.parse_http_include_output(raw)
    assert resp.status_code == 200
    assert resp.header("x-github-api-version-selected") == "2022-11-28"
    assert resp.json() == {"ok": True}


# =====================================================================
# DY-DEV-001-03-R1 Dedicated Negative, Concurrency & Completeness Tests
# =====================================================================


def test_r1_p0_01_race_window_concurrent_branch_change_between_check_and_write_rejected() -> None:
    """Branch HEAD changes AFTER pre-flight GET ref and BEFORE GraphQL createCommitOnBranch."""
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/race.txt"
    state = {"head": COMMIT_A, "ref_reads": 0}

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        if method == "GET" and url.endswith(f"/git/ref/heads/{branch}"):
            state["ref_reads"] += 1
            return _json_resp(200, {"object": {"sha": COMMIT_A, "type": "commit"}})
        if method == "GET" and f"/contents/{path}" in url:
            # Simulate another actor pushing an UNRELATED file onto the branch right here!
            state["head"] = COMMIT_C
            return _json_resp(404, {"message": "Not Found"})
        if method == "POST" and url.endswith("/graphql"):
            req = json.loads((body or b"{}").decode("utf-8"))
            expected = req["variables"]["input"]["expectedHeadOid"]
            if expected != state["head"]:
                return _json_resp(
                    200,
                    {
                        "errors": [
                            {
                                "type": "UNPROCESSABLE",
                                "message": f"Expected branch to point to {expected} but actual head is {state['head']}.",
                            }
                        ]
                    },
                )
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(handler),
    )
    with pytest.raises(GitHubConflictError, match="expectedHeadOid"):
        adapter.controlled_write_file(
            branch=branch,
            path=path,
            content_bytes=b"race payload\n",
            commit_message="atomic race test",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
        )


def test_r1_p0_01_two_executors_concurrent_write_only_first_wins() -> None:
    """Two independent executors read COMMIT_A and both attempt atomic writes; second MUST fail."""
    branch = "test/dy-auto-001-03-probe"
    shared: dict[str, Any] = {"head": COMMIT_A, "files": {}, "messages": {}}

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        if method == "GET" and url.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": shared["head"], "type": "commit"}})
        if method == "GET" and "/contents/" in url:
            if f"ref={COMMIT_B}" in url:
                for p, raw in shared["files"].items():
                    if p in url:
                        return _json_resp(200, _file_payload(p, raw))
            return _json_resp(404, {"message": "Not Found"})
        if method == "GET" and url.endswith(f"/commits/{COMMIT_B}"):
            return _json_resp(200, _commit_payload(COMMIT_B, shared["messages"][COMMIT_B], parents=[COMMIT_A]))
        if method == "POST" and url.endswith("/graphql"):
            req = json.loads((body or b"{}").decode("utf-8"))
            inp = req["variables"]["input"]
            if inp["expectedHeadOid"] != shared["head"]:
                return _json_resp(200, {"errors": [{"message": "Expected branch to point to stale OID"}]})
            add = inp["fileChanges"]["additions"][0]
            shared["head"] = COMMIT_B
            shared["files"][add["path"]] = base64.b64decode(add["contents"])
            msg = f"{inp['message']['headline']}\n\n{inp['message']['body']}"
            shared["messages"][COMMIT_B] = msg
            return _json_resp(200, {"data": {"createCommitOnBranch": {"commit": {"oid": COMMIT_B, "message": msg}}}})
        return _json_resp(404, {"message": "Not Found"})

    transport = FakeTransport(handler)
    exec1 = GitHubAdapter(_make_policy(), token_provider=StaticTokenProvider(FAKE_SECRET), transport=transport)
    exec2 = GitHubAdapter(_make_policy(), token_provider=StaticTokenProvider(FAKE_SECRET), transport=transport)

    # Executor 1 writes file_1 atomically from COMMIT_A -> COMMIT_B
    res1 = exec1.controlled_write_file(
        branch=branch,
        path="11_Tests/sandbox_probes/exec1.txt",
        content_bytes=b"executor 1\n",
        commit_message="exec1",
        expected_branch_sha=COMMIT_A,
        expected_file_sha=None,
        operation_id="op-exec-1-00001",
    )
    assert res1.commit_sha == COMMIT_B

    # Executor 2 still targeting COMMIT_A on a DIFFERENT file MUST fail with GitHubConflictError
    with pytest.raises(GitHubConflictError):
        exec2.controlled_write_file(
            branch=branch,
            path="11_Tests/sandbox_probes/exec2.txt",
            content_bytes=b"executor 2\n",
            commit_message="exec2",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
            operation_id="op-exec-2-00002",
        )


def test_r1_p0_02_unsigned_commit_denied_and_disabling_signature_raises_untrusted_error() -> None:
    def unsigned_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if f"/commits/{COMMIT_A}" in u:
            return _json_resp(
                200,
                _commit_payload(COMMIT_A, "unsigned official task", login="2199209986", verified=False, reason="unsigned"),
            )
        if "/collaborators/2199209986/permission" in u:
            return _json_resp(200, {"permission": "admin"})
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(unsigned_handler),
    )

    # Unsigned commit MUST NOT obtain remote authorization
    res = adapter.verify_commit_provenance(commit_sha=COMMIT_A, trusted_logins=["2199209986"])
    assert res.remote_authorized is False
    assert res.signature_verified is False
    assert res.signature_reason == "unsigned"
    assert any("unsigned" in r.lower() for r in res.denial_reasons)

    # Attempting to bypass signature verification via require_signature=False MUST raise
    with pytest.raises(GitHubUntrustedSourceError):
        adapter.verify_commit_provenance(
            commit_sha=COMMIT_A,
            trusted_logins=["2199209986"],
            require_signature=False,
        )


def test_r1_p1_03_same_content_by_other_actor_and_inflight_timeout_never_misclassified() -> None:
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/reconcile.txt"
    same_bytes = b"identical content\n"
    same_sha256 = compute_sha256(same_bytes)

    # Scenario A: Another actor committed identical content with a DIFFERENT Operation-Id
    def other_actor_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_B, "type": "commit"}})
        if f"/contents/{path}?ref={COMMIT_B}" in u:
            return _json_resp(200, _file_payload(path, same_bytes))
        if u.endswith(f"/commits/{COMMIT_B}"):
            return _json_resp(
                200,
                _commit_payload(COMMIT_B, "other actor write\n\nOperation-Id: op-other-actor-999", parents=[COMMIT_A]),
            )
        return _json_resp(404, {"message": "Not Found"})

    rec_other = GitHubAdapter(_make_policy(), transport=FakeTransport(other_actor_handler)).reconcile_unknown_write(
        branch=branch,
        path=path,
        expected_branch_sha=COMMIT_A,
        expected_content_sha256=same_sha256,
        operation_id="op-my-op-000001",
    )
    assert rec_other.outcome == "CONFLICT_OTHER_ACTOR_SAME_CONTENT"
    assert rec_other.matched_commit_sha is None
    assert rec_other.auto_retry_allowed is False

    # Scenario B: Timeout occurred and branch HEAD has not moved yet -> may still be IN-FLIGHT!
    def inflight_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_A, "type": "commit"}})
        return _json_resp(404, {"message": "Not Found"})

    rec_inflight = GitHubAdapter(_make_policy(), transport=FakeTransport(inflight_handler)).reconcile_unknown_write(
        branch=branch,
        path=path,
        expected_branch_sha=COMMIT_A,
        expected_content_sha256=same_sha256,
        operation_id="op-my-op-000001",
    )
    assert rec_inflight.outcome == "UNKNOWN_IN_FLIGHT_OR_UNAPPLIED"
    assert rec_inflight.auto_retry_allowed is False


def test_r1_p1_04_pagination_rejects_directory_switch_ref_switch_and_incomplete_lists() -> None:
    # 1. Link rel="next" switches directory -> ScopeViolationError
    dir_switch_url = (
        f"https://api.github.com/repos/2199209986/DouyinAIStudio/contents/07_Quality_Review?ref={COMMIT_A}&page=2"
    )
    t_dir = FakeTransport(
        lambda m, u, h, b: _json_resp(200, [], headers={"Link": f'<{dir_switch_url}>; rel="next"'})
    )
    with pytest.raises(ScopeViolationError, match="switched endpoint/directory"):
        GitHubAdapter(_make_policy(), transport=t_dir).list_tasks_paginated("04_Production_Tasks", ref=COMMIT_A)

    # 2. Link rel="next" switches commit/branch ref -> ScopeViolationError
    ref_switch_url = (
        f"https://api.github.com/repos/2199209986/DouyinAIStudio/contents/04_Production_Tasks?ref={COMMIT_B}&page=2"
    )
    t_ref = FakeTransport(
        lambda m, u, h, b: _json_resp(200, [], headers={"Link": f'<{ref_switch_url}>; rel="next"'})
    )
    with pytest.raises(ScopeViolationError, match="switched or dropped fixed ref"):
        GitHubAdapter(_make_policy(), transport=t_ref).list_tasks_paginated("04_Production_Tasks", ref=COMMIT_A)

    # 3. Contents API reaches 1000-entry ceiling -> GitHubIncompleteListingError
    thousand_items = [
        {"name": f"t{i}.md", "path": f"04_Production_Tasks/t{i}.md", "sha": COMMIT_A, "type": "file", "size": 1}
        for i in range(CONTENTS_API_MAX_ENTRIES)
    ]
    t_1000 = FakeTransport(lambda m, u, h, b: _json_resp(200, thousand_items))
    with pytest.raises(GitHubIncompleteListingError):
        GitHubAdapter(_make_policy(), transport=t_1000).list_tasks_paginated("04_Production_Tasks", ref=COMMIT_A)

    # 4. max_pages exhausted while rel="next" still present -> GitHubIncompleteListingError (never silent partial)
    page2_same = (
        f"https://api.github.com/repos/2199209986/DouyinAIStudio/contents/04_Production_Tasks?ref={COMMIT_A}&page=2"
    )
    t_trunc_pages = FakeTransport(
        lambda m, u, h, b: _json_resp(
            200,
            [{"name": "t1.md", "path": "04_Production_Tasks/t1.md", "sha": COMMIT_A, "type": "file", "size": 5}],
            headers={"Link": f'<{page2_same}>; rel="next"'},
        )
    )
    with pytest.raises(GitHubIncompleteListingError):
        GitHubAdapter(_make_policy(), transport=t_trunc_pages).list_tasks_paginated(
            "04_Production_Tasks", ref=COMMIT_A, max_pages=1
        )


def test_r1_p1_04_git_trees_complete_listing_and_truncated_rejection() -> None:
    def ok_tree_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/commits/{COMMIT_A}"):
            return _json_resp(200, _commit_payload(COMMIT_A, "head", tree_sha=TREE_ROOT))
        if u.endswith(f"/git/trees/{TREE_ROOT}"):
            return _json_resp(
                200,
                {
                    "sha": TREE_ROOT,
                    "truncated": False,
                    "tree": [{"path": "04_Production_Tasks", "type": "tree", "sha": TREE_DIR}],
                },
            )
        if u.endswith(f"/git/trees/{TREE_DIR}"):
            return _json_resp(
                200,
                {
                    "sha": TREE_DIR,
                    "truncated": False,
                    "tree": [
                        {"path": "DY-DEV-001-03-R1-V1.0.md", "type": "blob", "sha": COMMIT_B, "size": 1200},
                    ],
                },
            )
        return _json_resp(404, {"message": "Not Found"})

    res = GitHubAdapter(_make_policy(), transport=FakeTransport(ok_tree_handler)).list_directory_complete(
        "04_Production_Tasks", ref=COMMIT_A
    )
    assert res.completeness_verified is True
    assert res.truncated is False
    assert [e.name for e in res.entries] == ["DY-DEV-001-03-R1-V1.0.md"]

    # Truncated Git Tree MUST raise GitHubIncompleteListingError (refuse incomplete task list!)
    def truncated_tree_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/commits/{COMMIT_A}"):
            return _json_resp(200, _commit_payload(COMMIT_A, "head", tree_sha=TREE_ROOT))
        if u.endswith(f"/git/trees/{TREE_ROOT}"):
            return _json_resp(
                200,
                {
                    "sha": TREE_ROOT,
                    "truncated": False,
                    "tree": [{"path": "04_Production_Tasks", "type": "tree", "sha": TREE_DIR}],
                },
            )
        if u.endswith(f"/git/trees/{TREE_DIR}"):
            return _json_resp(200, {"sha": TREE_DIR, "truncated": True, "tree": []})
        return _json_resp(404, {"message": "Not Found"})

    with pytest.raises(GitHubIncompleteListingError, match="truncated=True"):
        GitHubAdapter(_make_policy(), transport=FakeTransport(truncated_tree_handler)).list_directory_complete(
            "04_Production_Tasks", ref=COMMIT_A
        )


# =====================================================================
# DY-DEV-001-04 Stage 3 Residual Hardening Tests
# =====================================================================


def test_stage4_residual_exact_operation_id_rejects_prefix_inline_and_duplicates() -> None:
    from adapters.github_adapter import match_exact_operation_id

    target = "op-exact-12345678"
    # Exact standalone line passes
    assert match_exact_operation_id(f"headline\n\nOperation-Id: {target}", target) == (
        True,
        "EXACT_UNIQUE_MATCH",
    )
    # Prefix match MUST be rejected
    assert match_exact_operation_id(f"headline\n\nOperation-Id: {target}999", target) == (
        False,
        "MISMATCH",
    )
    # Non-standalone / inline text MUST be rejected
    assert match_exact_operation_id(f"headline\n\nprefix Operation-Id: {target}", target) == (
        False,
        "MALFORMED_OR_NON_STANDALONE",
    )
    assert match_exact_operation_id(f"headline\n\nOperation-Id: {target} trailing", target) == (
        False,
        "MALFORMED_OR_NON_STANDALONE",
    )
    # Duplicate / multiple Operation-Id lines MUST be rejected even when one matches
    dup_msg = f"headline\n\nOperation-Id: op-spoof-00000001\nOperation-Id: {target}"
    assert match_exact_operation_id(dup_msg, target) == (False, "DUPLICATE_OR_AMBIGUOUS")

    # Verify reconcile_unknown_write rejects duplicate Operation-Id lines and stays UNKNOWN
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/dup_op.txt"
    payload = b"same bytes\n"
    sha256 = compute_sha256(payload)

    def dup_marker_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_B, "type": "commit"}})
        if f"/contents/{path}?ref={COMMIT_B}" in u:
            return _json_resp(200, _file_payload(path, payload))
        if u.endswith(f"/commits/{COMMIT_B}"):
            return _json_resp(200, _commit_payload(COMMIT_B, dup_msg, parents=[COMMIT_A]))
        return _json_resp(404, {"message": "Not Found"})

    rec = GitHubAdapter(_make_policy(), transport=FakeTransport(dup_marker_handler)).reconcile_unknown_write(
        branch=branch,
        path=path,
        expected_branch_sha=COMMIT_A,
        expected_content_sha256=sha256,
        operation_id=target,
    )
    assert rec.outcome == "UNKNOWN_AMBIGUOUS_OP_ID"
    assert rec.matched_commit_sha is None
    assert rec.auto_retry_allowed is False


def test_stage4_residual_operation_id_persisted_before_request_and_preserved_on_timeout() -> None:
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/timeout_intent.txt"
    payload = b"before-send persistence\n"
    events: list[str] = []

    def timeout_on_gql(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if m == "GET" and u.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_A, "type": "commit"}})
        if m == "GET" and f"/contents/{path}" in u:
            return _json_resp(404, {"message": "Not Found"})
        if m == "POST" and u.endswith("/graphql"):
            events.append("network_send")
            raise GitHubTimeoutError("Simulated GraphQL timeout")
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(timeout_on_gql),
    )

    with pytest.raises(GitHubTimeoutError) as exc_info:
        adapter.controlled_write_file(
            branch=branch,
            path=path,
            content_bytes=payload,
            commit_message="test timeout intent",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
            on_before_send=lambda intent: events.append(f"persisted:{intent.operation_id}"),
        )

    assert len(events) == 2
    assert events[0].startswith("persisted:op-")
    assert events[1] == "network_send"
    saved_op_id = exc_info.value.operation_id
    assert saved_op_id is not None
    assert exc_info.value.expected_branch_sha == COMMIT_A
    intent = adapter.get_pending_operation(saved_op_id)
    assert intent is not None
    assert intent.operation_id == saved_op_id
    assert intent.content_sha256 == compute_sha256(payload)


@pytest.mark.parametrize("perm_level", ["read", "triage", "none"])
def test_stage4_residual_readonly_account_permission_negative(perm_level: str) -> None:
    def readonly_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if f"/commits/{COMMIT_A}" in u:
            return _json_resp(
                200,
                _commit_payload(COMMIT_A, "signed commit", login="readonly-user", verified=True, reason="valid"),
            )
        if "/collaborators/readonly-user/permission" in u:
            return _json_resp(200, {"permission": perm_level})
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(readonly_handler),
    )
    res = adapter.verify_commit_provenance(commit_sha=COMMIT_A, trusted_logins=["readonly-user"])
    assert res.repo_permission == perm_level
    assert res.remote_authorized is False
    assert any("insufficient repository permission" in r.lower() for r in res.denial_reasons)


@pytest.mark.parametrize("bad_truncated_payload", [{}, {"truncated": None}, {"truncated": "false"}, {"truncated": 0}])
def test_stage4_residual_missing_or_nonbool_truncated_field_rejected(
    bad_truncated_payload: dict[str, Any],
) -> None:
    def missing_flag_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/commits/{COMMIT_A}"):
            return _json_resp(200, _commit_payload(COMMIT_A, "head", tree_sha=TREE_ROOT))
        if u.endswith(f"/git/trees/{TREE_ROOT}"):
            return _json_resp(
                200,
                {
                    "sha": TREE_ROOT,
                    "truncated": False,
                    "tree": [{"path": "04_Production_Tasks", "type": "tree", "sha": TREE_DIR}],
                },
            )
        if u.endswith(f"/git/trees/{TREE_DIR}"):
            body = {"sha": TREE_DIR, "tree": []}
            body.update(bad_truncated_payload)
            return _json_resp(200, body)
        return _json_resp(404, {"message": "Not Found"})

    with pytest.raises(GitHubIncompleteListingError, match="missing boolean 'truncated'"):
        GitHubAdapter(_make_policy(), transport=FakeTransport(missing_flag_handler)).list_directory_complete(
            "04_Production_Tasks", ref=COMMIT_A
        )


def test_stage4_simultaneous_graphql_ref_cas_error_maps_to_conflict() -> None:
    """Verify GitHub's live concurrent ref-update message ('is at <sha> but expected <sha>') maps to GitHubConflictError."""
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/live_cas_format.txt"

    def ref_cas_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if m == "GET" and u.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_A, "type": "commit"}})
        if m == "GET" and f"/contents/{path}" in u:
            return _json_resp(404, {"message": "Not Found"})
        if m == "POST" and u.endswith("/graphql"):
            return _json_resp(
                200,
                {
                    "data": None,
                    "errors": [
                        {
                            "message": f"is at {COMMIT_B} but expected {COMMIT_A}",
                        }
                    ],
                },
            )
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(ref_cas_handler),
    )
    with pytest.raises(GitHubConflictError, match="but expected"):
        adapter.controlled_write_file(
            branch=branch,
            path=path,
            content_bytes=b"concurrent ref cas\n",
            commit_message="test live ref cas error mapping",
            expected_branch_sha=COMMIT_A,
            expected_file_sha=None,
            operation_id="op-live-ref-cas-0001",
        )

