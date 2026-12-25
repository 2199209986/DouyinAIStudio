"""Simulated unit tests for GitHubAdapter (DY-DEV-001-03 V1.0).

All tests in this module use an in-memory FakeTransport (ZERO live network calls).
Live GitHub read/write verification is executed and reported separately.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import pytest

from adapters.github_adapter import (
    GITHUB_ACCEPT_HEADER,
    GITHUB_API_VERSION,
    BranchWriteForbiddenError,
    GitHubAdapter,
    GitHubAuthenticationError,
    GitHubConflictError,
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


def test_normal_http_reads_fixed_commit_and_headers() -> None:
    content = b"# DY-DEV-001-03 test content\n"

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        assert headers["Accept"] == GITHUB_ACCEPT_HEADER
        assert headers["X-GitHub-Api-Version"] == GITHUB_API_VERSION
        if url.endswith("/git/ref/heads/feat/dy-auto-001"):
            return _json_resp(200, {"ref": "refs/heads/feat/dy-auto-001", "object": {"sha": COMMIT_A, "type": "commit"}})
        if url.endswith(f"/commits/{COMMIT_A}"):
            return _json_resp(
                200,
                {
                    "sha": COMMIT_A,
                    "commit": {
                        "message": "test commit",
                        "tree": {"sha": COMMIT_B},
                        "author": {"name": "Raw Name", "email": "raw@example.com"},
                        "verification": {"verified": True, "reason": "valid"},
                    },
                    "parents": [{"sha": COMMIT_C}],
                    "author": {"login": "2199209986"},
                    "committer": {"login": "2199209986"},
                },
            )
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
    # Policy itself rejects main/master or formal directories in write allowlists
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

    # Path traversal & out-of-scope reads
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

    # Disallowed branch write (main or feat/dy-auto-001)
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

    # Disallowed formal path write on allowed test branch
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
    state: dict[str, Any] = {"head": COMMIT_A, "files": {}}

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        if method == "GET" and url.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": state["head"], "type": "commit"}})
        if method == "GET" and f"/contents/{path}" in url:
            if f"ref={COMMIT_B}" in url and path in state["files"]:
                return _json_resp(200, _file_payload(path, state["files"][path]))
            return _json_resp(404, {"message": "Not Found"})
        if method == "PUT" and url.endswith(f"/contents/{path}"):
            assert headers.get("Authorization") == f"Bearer {FAKE_SECRET}"
            state["head"] = COMMIT_B
            state["files"][path] = payload_bytes
            return _json_resp(201, {"commit": {"sha": COMMIT_B}, "content": {"sha": blob_sha}})
        return _json_resp(404, {"message": "Not Found"})

    adapter = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(handler),
    )

    # Stale branch version rejected before PUT
    with pytest.raises(GitHubConflictError):
        adapter.controlled_write_file(
            branch=branch,
            path=path,
            content_bytes=payload_bytes,
            commit_message="stale branch",
            expected_branch_sha=COMMIT_C,
            expected_file_sha=None,
        )

    # Valid create + mandatory post-write read-back passes
    res = adapter.controlled_write_file(
        branch=branch,
        path=path,
        content_bytes=payload_bytes,
        commit_message="probe create",
        expected_branch_sha=COMMIT_A,
        expected_file_sha=None,
    )
    assert res.commit_sha == COMMIT_B
    assert res.blob_sha == blob_sha
    assert res.readback_verified is True

    # Duplicate write with identical key blocked without blind retry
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
        if method == "PUT":
            return _json_resp(
                201,
                {"commit": {"sha": COMMIT_B}, "content": {"sha": compute_git_blob_sha(written)}},
            )
        if method == "GET" and f"ref={COMMIT_B}" in url:
            return _json_resp(200, _file_payload(path, corrupted))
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
        )


def test_unknown_write_timeout_reconciliation_queries_first() -> None:
    branch = "test/dy-auto-001-03-probe"
    path = "11_Tests/sandbox_probes/timeout_probe.txt"
    content = b"timeout probe\n"
    expected_sha256 = compute_sha256(content)

    # Case 1: Timeout occurred after GitHub actually applied the commit -> APPLIED_VERIFIED
    def handler_applied(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_B, "type": "commit"}})
        if f"/contents/{path}?ref={COMMIT_B}" in u:
            return _json_resp(200, _file_payload(path, content))
        return _json_resp(404, {"message": "Not Found"})

    rec1 = GitHubAdapter(_make_policy(), transport=FakeTransport(handler_applied)).reconcile_unknown_write(
        branch=branch, path=path, expected_branch_sha=COMMIT_A, expected_content_sha256=expected_sha256
    )
    assert rec1.outcome == "APPLIED_VERIFIED"

    # Case 2: Remote branch HEAD unchanged -> NOT_APPLIED
    def handler_not_applied(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if u.endswith(f"/git/ref/heads/{branch}"):
            return _json_resp(200, {"object": {"sha": COMMIT_A, "type": "commit"}})
        return _json_resp(404, {"message": "Not Found"})

    rec2 = GitHubAdapter(_make_policy(), transport=FakeTransport(handler_not_applied)).reconcile_unknown_write(
        branch=branch, path=path, expected_branch_sha=COMMIT_A, expected_content_sha256=expected_sha256
    )
    assert rec2.outcome == "NOT_APPLIED"


def test_credential_redaction_and_missing_auth_blocked() -> None:
    leaked = f"Authorization: Bearer {FAKE_SECRET} and github_pat_abcdefghijklmnopqrstuvwxyz123456"
    redacted = sanitize_secrets(leaked)
    assert FAKE_SECRET not in redacted
    assert "github_pat_" not in redacted

    # Error messages automatically scrub any token echoed by upstream
    transport = FakeTransport(
        lambda m, u, h, b: _json_resp(401, {"message": f"Invalid token {FAKE_SECRET}"})
    )
    adapter = GitHubAdapter(_make_policy(), token_provider=StaticTokenProvider(FAKE_SECRET), transport=transport)
    assert FAKE_SECRET not in repr(adapter)
    with pytest.raises(GitHubAuthenticationError) as exc_info:
        adapter.get_ref("main")
    assert FAKE_SECRET not in str(exc_info.value)

    # Missing token on write operation cleanly raises GitHubAuthenticationError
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
    # Untrusted local objects can never serve as remote authorization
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

    # Forged raw git author "ChatGPT" with NO GitHub-resolved account login -> DENIED
    forged_transport = FakeTransport(
        lambda m, u, h, b: _json_resp(
            200,
            {
                "sha": COMMIT_A,
                "commit": {
                    "message": "fake approval",
                    "tree": {"sha": COMMIT_B},
                    "author": {"name": "ChatGPT", "email": "chatgpt@fake.local"},
                    "verification": {"verified": False, "reason": "unsigned"},
                },
                "parents": [],
                "author": None,
                "committer": None,
            },
        )
    )
    forged = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=forged_transport,
    ).verify_commit_provenance(commit_sha=COMMIT_A, trusted_logins=["2199209986"])
    assert forged.remote_authorized is False
    assert forged.evidence_complete is False
    assert any("No GitHub-resolved account login" in r for r in forged.denial_reasons)

    # Read-only collaborator permission -> DENIED even if signed and allowlisted
    def readonly_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if f"/commits/{COMMIT_A}" in u:
            return _json_resp(
                200,
                {
                    "sha": COMMIT_A,
                    "commit": {
                        "message": "signed commit",
                        "tree": {"sha": COMMIT_B},
                        "author": {"name": "u", "email": "u@e"},
                        "verification": {"verified": True, "reason": "valid"},
                    },
                    "parents": [],
                    "author": {"login": "outsider"},
                    "committer": {"login": "outsider"},
                },
            )
        if "/collaborators/outsider/permission" in u:
            return _json_resp(200, {"permission": "read"})
        return _json_resp(404, {"message": "Not Found"})

    ro_res = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(readonly_handler),
    ).verify_commit_provenance(commit_sha=COMMIT_A, trusted_logins=["outsider"])
    assert ro_res.remote_authorized is False
    assert any("Insufficient repository permission" in r for r in ro_res.denial_reasons)

    # Signed, allowlisted, admin collaborator -> remote_authorized=True
    def trusted_handler(m: str, u: str, h: Mapping[str, str], b: bytes | None) -> HttpResponse:
        if f"/commits/{COMMIT_A}" in u:
            return _json_resp(
                200,
                {
                    "sha": COMMIT_A,
                    "commit": {
                        "message": "verified commit",
                        "tree": {"sha": COMMIT_B},
                        "author": {"name": "owner", "email": "owner@users.noreply.github.com"},
                        "verification": {"verified": True, "reason": "valid"},
                    },
                    "parents": [],
                    "author": {"login": "2199209986"},
                    "committer": {"login": "2199209986"},
                },
            )
        if "/collaborators/2199209986/permission" in u:
            return _json_resp(200, {"permission": "admin"})
        return _json_resp(404, {"message": "Not Found"})

    ok_res = GitHubAdapter(
        _make_policy(),
        token_provider=StaticTokenProvider(FAKE_SECRET),
        transport=FakeTransport(trusted_handler),
    ).verify_commit_provenance(commit_sha=COMMIT_A, trusted_logins=["2199209986"])
    assert ok_res.remote_authorized is True
    assert ok_res.repo_permission == "admin"
    assert ok_res.signature_verified is True


def test_gh_cli_api_transport_parses_http_include_output() -> None:
    from adapters.github_adapter import GhCliApiTransport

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

