"""Controlled GitHub REST & GraphQL API communication adapter (DY-DEV-001-03-R1 V1.0).

Official interface baseline:
- GitHub REST API version: 2022-11-28 (X-GitHub-Api-Version: 2022-11-28)
- GitHub GraphQL API: POST https://api.github.com/graphql (`createCommitOnBranch` with atomic `expectedHeadOid`)
- Git Trees API: GET /repos/{owner}/{repo}/git/trees/{tree_sha} (explicit `truncated` completeness flag)
- Transport: zero-token-exposure `GhCliApiTransport` (official `gh api`) or stdlib `UrllibHttpTransport`

R1 Security & distributed-systems guarantees:
- P0-01: Controlled writes use official GraphQL `createCommitOnBranch` with atomic server-side
  `expectedHeadOid` (closing the GET-HEAD -> PUT-contents TOCTOU race window). Any concurrent
  commit on the branch (even to another file) is atomically rejected with GitHubConflictError.
- P0-02: Stage 3 outputs verifiable GitHub provenance evidence ONLY (`remote_authorized` is
  hard-denied `False` in Stage 3). Disabling signature verification (`require_signature=False`)
  is strictly rejected with GitHubUntrustedSourceError.
- P1-03: Every write embeds a unique verifiable `Operation-Id: <op_id>` trailer in the commit
  message. Unknown-outcome reconciliation (`reconcile_unknown_write`) NEVER assumes success from
  identical content alone (catches same-content writes by another actor) and NEVER assumes
  not-applied from unchanged HEAD alone (accounts for in-flight requests); `auto_retry_allowed`
  is always False.
- P1-04: Complete task directory listing uses the Git Trees API with fail-closed `truncated`
  checking (`list_directory_complete`). Paginated Contents listing (`list_tasks_paginated`)
  strictly verifies `Link rel="next"` preserves exact host, endpoint, directory, and fixed `ref`,
  and raises `GitHubIncompleteListingError` on `>= 1000` entries or incomplete pagination.
- Stage 3 stop gate: no lease locks, no Worker, no scheduler, no event wakeup, no publishing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

GITHUB_API_BASE_URL = "https://api.github.com"
GITHUB_GRAPHQL_URL = f"{GITHUB_API_BASE_URL}/graphql"
GITHUB_API_VERSION = "2022-11-28"
GITHUB_ACCEPT_HEADER = "application/vnd.github+json"

STAGE_3_REMOTE_AUTH_HARD_DENY: bool = True
CONTENTS_API_MAX_ENTRIES: int = 1000
GIT_TREE_MAX_ENTRIES: int = 100000

SHA40_PATTERN = re.compile(r"^[a-f0-9]{40}$")
OPERATION_ID_PATTERN = re.compile(r"^op-[A-Za-z0-9][A-Za-z0-9._-]{7,63}$")
OPERATION_ID_STRICT_LINE_PATTERN = re.compile(
    r"^Operation-Id: (op-[A-Za-z0-9][A-Za-z0-9._-]{7,63})$"
)
OPERATION_ID_ANY_MARKER_PATTERN = re.compile(r"(?i)operation-id\s*:")
LINK_NEXT_PATTERN = re.compile(r'<([^>]+)>;\s*rel="next"')

# Secret redaction patterns applied unconditionally to all error strings and diagnostics
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(Authorization\s*:\s*)(?:Bearer|token)\s+\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(Bearer|token)\s+[A-Za-z0-9_\-]{12,}"), r"\1 [REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GH_PAT]"),
)

# Formal directories and branches permanently blocked from adapter writes in Stage 3
FORBIDDEN_WRITE_BRANCHES: frozenset[str] = frozenset({"main", "master"})
PROTECTED_WRITE_PREFIXES: tuple[str, ...] = (
    "00_Project_Management/",
    "04_Production_Tasks/",
    "07_Quality_Review/",
    "08_Publishing/",
    ".github/",
)
PROTECTED_WRITE_EXACT_FILES: frozenset[str] = frozenset({"AGENTS.md", "README.md", ".gitignore"})

# Repository permission levels with write capability
WRITE_CAPABLE_PERMISSIONS: frozenset[str] = frozenset({"admin", "maintain", "write"})

CREATE_COMMIT_ON_BRANCH_MUTATION = """
mutation CreateCommitOnBranch($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) {
    commit {
      oid
      message
      url
    }
  }
}
""".strip()


def sanitize_secrets(text: str) -> str:
    """Scrub GitHub tokens and Authorization headers from any string."""
    cleaned = str(text)
    for pat, repl in _SECRET_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def compute_git_blob_sha(raw_bytes: bytes) -> str:
    """Compute exact Git blob SHA-1 (`blob <len>\\0<data>`) for integrity verification."""
    header = f"blob {len(raw_bytes)}\0".encode("ascii")
    return hashlib.sha1(header + raw_bytes).hexdigest()


def compute_sha256(raw_bytes: bytes) -> str:
    """Compute lowercase 64-hex SHA-256 of raw file content."""
    return hashlib.sha256(raw_bytes).hexdigest()


def generate_operation_id() -> str:
    """Generate a unique verifiable operation ID embedded in commit trailers."""
    return f"op-{uuid.uuid4().hex[:16]}"


def match_exact_operation_id(commit_message: str, expected_operation_id: str) -> tuple[bool, str]:
    """Verify exact standalone-line `Operation-Id: <id>` match in a commit message.

    Stage 4 / R1 residual guarantees:
    - Exact standalone line match only (`^Operation-Id: <exact_id>$`); prefix matches
      (e.g., `op-abc12345` matching `op-abc123456789`) and inline text are rejected.
    - Duplicate or multiple `Operation-Id:` markers anywhere in the commit message are
      rejected as `DUPLICATE_OR_AMBIGUOUS` to prevent spoofed/repeated marker attribution.
    """
    if not isinstance(commit_message, str) or not OPERATION_ID_PATTERN.fullmatch(
        expected_operation_id
    ):
        return False, "INVALID_INPUT"

    lines = [line.rstrip("\r") for line in commit_message.splitlines()]
    marker_lines = [
        line for line in lines if OPERATION_ID_ANY_MARKER_PATTERN.search(line)
    ]
    if not marker_lines:
        return False, "MISSING"
    if len(marker_lines) > 1:
        return False, "DUPLICATE_OR_AMBIGUOUS"

    only_line = marker_lines[0]
    m = OPERATION_ID_STRICT_LINE_PATTERN.fullmatch(only_line)
    if not m:
        return False, "MALFORMED_OR_NON_STANDALONE"
    if m.group(1) != expected_operation_id:
        return False, "MISMATCH"
    return True, "EXACT_UNIQUE_MATCH"


# =====================================================================
# Typed Error Hierarchy (all messages automatically secret-sanitized)
# =====================================================================


class GitHubAdapterError(RuntimeError):
    """Base error for GitHub adapter failures. Always sanitizes secret patterns."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(sanitize_secrets(message))


class ScopeViolationError(GitHubAdapterError):
    """Raised when repository, branch, path, or pagination scope policy is violated."""


class PathOutOfScopeError(ScopeViolationError):
    """Raised when a path contains traversal or falls outside allowed prefixes."""


class BranchWriteForbiddenError(ScopeViolationError):
    """Raised when attempting to write to main/master or a non-whitelisted branch."""


class GitHubNotFoundError(GitHubAdapterError):
    """Raised on HTTP 404 Not Found."""


class GitHubAuthenticationError(GitHubAdapterError):
    """Raised on HTTP 401 Unauthorized or missing required credentials."""


class GitHubPermissionError(GitHubAdapterError):
    """Raised on HTTP 403 Forbidden (permission denied, not rate limit)."""


class GitHubRateLimitError(GitHubAdapterError):
    """Raised on HTTP 429 or HTTP 403 rate limit exhaustion."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 429,
        retry_after_seconds: int | None = None,
        reset_epoch: int | None = None,
    ) -> None:
        self.retry_after_seconds = retry_after_seconds
        self.reset_epoch = reset_epoch
        super().__init__(message, status_code=status_code)


class GitHubConflictError(GitHubAdapterError):
    """Raised on atomic expectedHeadOid mismatch, HTTP 409/422 conflict, or duplicate write."""


class GitHubServerError(GitHubAdapterError):
    """Raised on HTTP 5xx server-side errors."""


class GitHubNetworkError(GitHubAdapterError):
    """Raised on transport/network connectivity errors."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        operation_id: str | None = None,
        expected_branch_sha: str | None = None,
    ) -> None:
        self.operation_id = operation_id
        self.expected_branch_sha = expected_branch_sha
        super().__init__(message, status_code=status_code)


class GitHubTimeoutError(GitHubNetworkError):
    """Raised when a request times out; write outcome is UNKNOWN and must NEVER be blindly retried."""


class GitHubReadbackMismatchError(GitHubAdapterError):
    """Raised when mandatory post-write read-back fails blob SHA, content SHA-256, or op-id match."""


class GitHubIncompleteListingError(GitHubAdapterError):
    """Raised when directory listing hits API truncation/entry limits and completeness cannot be guaranteed."""


class GitHubUntrustedSourceError(PermissionError):
    """Raised when untrusted local credentials or lowered signature standards are attempted."""


# =====================================================================
# Scope Policy & Path Sanitization
# =====================================================================


def normalize_repo_path(raw_path: str) -> str:
    """Strictly normalize and validate a repository-relative POSIX path."""
    if not isinstance(raw_path, str) or not raw_path or raw_path.strip() != raw_path:
        raise PathOutOfScopeError("Repository path must be a non-empty trimmed string.")
    if "\\" in raw_path or "\x00" in raw_path or raw_path.startswith("/"):
        raise PathOutOfScopeError(f"Illegal path format rejected: '{raw_path}'.")
    decoded = urllib.parse.unquote(raw_path)
    if "\\" in decoded or "\x00" in decoded or decoded.startswith("/") or "//" in decoded:
        raise PathOutOfScopeError(f"Encoded path traversal or double slash rejected: '{raw_path}'.")
    parts = decoded.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise PathOutOfScopeError(f"Path traversal segment rejected: '{raw_path}'.")
    return "/".join(parts)


@dataclass(frozen=True)
class GitHubScopePolicy:
    """Hard scope boundaries restricting repo, branch, and directory access."""

    owner: str
    repo: str
    allowed_read_branches: frozenset[str] = field(
        default_factory=lambda: frozenset({"main", "feat/dy-auto-001"})
    )
    allowed_read_prefixes: tuple[str, ...] = (
        "00_Project_Management/",
        "04_Production_Tasks/",
        "06_Deliverables/",
        "07_Quality_Review/",
        "10_Automation/",
        "11_Tests/",
        "AGENTS.md",
    )
    allowed_write_branches: frozenset[str] = field(default_factory=frozenset)
    allowed_write_prefixes: tuple[str, ...] = ("11_Tests/sandbox_probes/",)
    api_base_url: str = GITHUB_API_BASE_URL

    def __post_init__(self) -> None:
        if not self.owner or not self.repo:
            raise ScopeViolationError("owner and repo must be non-empty.")
        if not self.api_base_url.startswith("https://"):
            raise ScopeViolationError("api_base_url must use HTTPS.")
        forbidden_branches = self.allowed_write_branches & FORBIDDEN_WRITE_BRANCHES
        if forbidden_branches:
            raise BranchWriteForbiddenError(
                f"Forbidden branch(es) in allowed_write_branches: {sorted(forbidden_branches)}."
            )
        for pref in self.allowed_write_prefixes:
            norm = normalize_repo_path(pref.rstrip("/")) + "/"
            if any(norm.startswith(p) or p.startswith(norm) for p in PROTECTED_WRITE_PREFIXES):
                raise PathOutOfScopeError(
                    f"Protected formal directory cannot be allowed for writes: '{pref}'."
                )

    def assert_read_branch(self, branch: str) -> str:
        if not branch or branch not in (self.allowed_read_branches | self.allowed_write_branches):
            raise ScopeViolationError(f"Branch '{branch}' is outside allowed read branches.")
        return branch

    def assert_read_ref(self, ref: str) -> str:
        """Allow either a fixed 40-char commit SHA or an allowed branch name."""
        if not isinstance(ref, str) or not ref:
            raise ScopeViolationError("ref must be a non-empty string.")
        if SHA40_PATTERN.fullmatch(ref):
            return ref
        return self.assert_read_branch(ref)

    def assert_read_path(self, raw_path: str) -> str:
        norm = normalize_repo_path(raw_path)
        for pref in self.allowed_read_prefixes:
            if pref.endswith("/"):
                if norm.startswith(pref) or norm == pref.rstrip("/"):
                    return norm
            elif norm == pref:
                return norm
        raise PathOutOfScopeError(f"Read path '{norm}' is outside allowed_read_prefixes.")

    def assert_write_target(self, branch: str, raw_path: str) -> tuple[str, str]:
        if not branch or branch in FORBIDDEN_WRITE_BRANCHES:
            raise BranchWriteForbiddenError(f"Writing to protected branch '{branch}' is forbidden.")
        if branch not in self.allowed_write_branches:
            raise BranchWriteForbiddenError(
                f"Branch '{branch}' is not in allowed_write_branches."
            )
        norm = normalize_repo_path(raw_path)
        if norm in PROTECTED_WRITE_EXACT_FILES or any(
            norm.startswith(p) for p in PROTECTED_WRITE_PREFIXES
        ):
            raise PathOutOfScopeError(f"Writing to protected formal path '{norm}' is forbidden.")
        if not any(norm.startswith(pref) for pref in self.allowed_write_prefixes):
            raise PathOutOfScopeError(
                f"Write path '{norm}' is outside allowed_write_prefixes."
            )
        return branch, norm


# =====================================================================
# Credential Providers & Injectable HTTP Transports
# =====================================================================


class TokenProvider(Protocol):
    """Provides a GitHub token strictly on demand without persisting or logging it."""

    def get_token(self) -> str | None: ...


class NullTokenProvider:
    """Explicit unauthenticated provider (for read-only public tests)."""

    def get_token(self) -> str | None:
        return None


class EnvTokenProvider:
    """Reads token from an authorized environment variable without storing it on self."""

    def __init__(self, env_var: str = "GITHUB_TOKEN") -> None:
        self._env_var = env_var

    def get_token(self) -> str | None:
        val = os.environ.get(self._env_var)
        return val.strip() if val and val.strip() else None


@dataclass(frozen=True)
class HttpResponse:
    """Normalized HTTP response returned by an HttpTransport."""

    status_code: int
    headers: Mapping[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        target = name.lower()
        for k, v in self.headers.items():
            if k.lower() == target:
                return v
        return None

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


class HttpTransport(Protocol):
    """Minimal injectable HTTP transport interface for unit tests & live API calls."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse: ...


class GhCliApiTransport:
    """Official GitHub CLI (`gh api`) transport that never exposes raw tokens to Python.

    Supports both REST endpoints (`/repos/...`) and GraphQL (`/graphql`).
    Auth is handled entirely inside the authorized `gh` CLI process.
    """

    handles_auth_internally: bool = True

    def __init__(self, proxy_url: str | None = None, gh_executable: str = "gh") -> None:
        self._proxy_url = proxy_url
        self._gh_executable = gh_executable

    @staticmethod
    def parse_http_include_output(raw_bytes: bytes) -> HttpResponse:
        """Parse `gh api --include` raw HTTP status/headers/body output."""
        sep = b"\r\n\r\n" if b"\r\n\r\n" in raw_bytes else b"\n\n"
        if sep not in raw_bytes:
            raise GitHubNetworkError("Malformed response from official gh api transport.")
        head_bytes, body_bytes = raw_bytes.split(sep, 1)
        lines = head_bytes.decode("utf-8", errors="replace").splitlines()
        if not lines or not lines[0].upper().startswith("HTTP/"):
            raise GitHubNetworkError("Missing HTTP status line from official gh api transport.")
        parts = lines[0].split()
        if len(parts) < 2 or not parts[1].isdigit():
            raise GitHubNetworkError(f"Unparseable HTTP status line: '{lines[0]}'.")
        status_code = int(parts[1])
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip()] = v.strip()
        return HttpResponse(status_code=status_code, headers=headers, body=body_bytes)

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        if not url.startswith(GITHUB_API_BASE_URL + "/"):
            raise ScopeViolationError("GhCliApiTransport only permits https://api.github.com/ URLs.")
        endpoint = url[len(GITHUB_API_BASE_URL) :]
        resolved_gh = shutil.which(self._gh_executable) or self._gh_executable
        cmd = [
            resolved_gh,
            "api",
            "--include",
            "--method",
            method,
            "-H",
            f"Accept: {headers.get('Accept', GITHUB_ACCEPT_HEADER)}",
            "-H",
            f"X-GitHub-Api-Version: {headers.get('X-GitHub-Api-Version', GITHUB_API_VERSION)}",
        ]
        if body is not None:
            cmd.extend(["--input", "-"])
        cmd.append(endpoint)

        env = os.environ.copy()
        if self._proxy_url:
            env["HTTP_PROXY"] = self._proxy_url
            env["HTTPS_PROXY"] = self._proxy_url

        try:
            proc = subprocess.run(
                cmd,
                input=body,
                capture_output=True,
                timeout=timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as err:
            raise GitHubTimeoutError(f"gh api request timed out after {timeout}s.") from err
        except OSError as err:
            raise GitHubNetworkError(f"Unable to invoke official gh CLI: {err}") from err

        if proc.stdout and proc.stdout.lstrip().upper().startswith(b"HTTP/"):
            return self.parse_http_include_output(proc.stdout)
        stderr_txt = proc.stderr.decode("utf-8", errors="replace").strip()
        if "not logged" in stderr_txt.lower() or "authentication" in stderr_txt.lower():
            raise GitHubAuthenticationError(
                f"Official gh CLI authentication unavailable: {stderr_txt}"
            )
        raise GitHubNetworkError(f"gh api transport error (rc={proc.returncode}): {stderr_txt}")


class UrllibHttpTransport:
    """Stdlib HTTPS transport honoring explicit proxy_url or environment proxies."""

    def __init__(self, proxy_url: str | None = None) -> None:
        self._proxy_url = proxy_url

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        req = urllib.request.Request(url=url, data=body, headers=dict(headers), method=method)
        handlers: list[Any] = []
        if self._proxy_url:
            handlers.append(
                urllib.request.ProxyHandler({"https": self._proxy_url, "http": self._proxy_url})
            )
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                resp_headers = {k: v for k, v in resp.headers.items()}
                return HttpResponse(
                    status_code=int(resp.status),
                    headers=resp_headers,
                    body=resp.read(),
                )
        except urllib.error.HTTPError as err:
            err_body = err.read() if err.fp is not None else b""
            err_headers = {k: v for k, v in err.headers.items()} if err.headers else {}
            return HttpResponse(
                status_code=int(err.code),
                headers=err_headers,
                body=err_body,
            )
        except (TimeoutError, socket.timeout) as err:
            raise GitHubTimeoutError(f"GitHub HTTP request timed out: {err}") from err
        except urllib.error.URLError as err:
            if isinstance(err.reason, (TimeoutError, socket.timeout)):
                raise GitHubTimeoutError(f"GitHub HTTP request timed out: {err.reason}") from err
            raise GitHubNetworkError(f"GitHub network error: {err.reason}") from err


# =====================================================================
# Domain Records (Immutable, Explicit Provenance & Atomicity Metadata)
# =====================================================================


@dataclass(frozen=True)
class GitRefInfo:
    branch: str
    commit_sha: str
    object_type: str


@dataclass(frozen=True)
class CommitInfo:
    commit_sha: str
    tree_sha: str
    parent_shas: tuple[str, ...]
    message: str
    github_author_login: str | None
    github_committer_login: str | None
    signature_verified: bool
    signature_reason: str
    untrusted_git_author_name: str
    untrusted_git_author_email: str


@dataclass(frozen=True)
class RepoFileContent:
    path: str
    ref: str
    blob_sha: str
    size: int
    content_bytes: bytes
    content_sha256: str

    @property
    def text(self) -> str:
        return self.content_bytes.decode("utf-8")


@dataclass(frozen=True)
class TaskListEntry:
    name: str
    path: str
    blob_sha: str
    entry_type: str
    size: int


@dataclass(frozen=True)
class PaginatedTaskList:
    directory: str
    ref: str
    entries: tuple[TaskListEntry, ...]
    pages_fetched: int
    truncated: bool
    completeness_verified: bool = True


@dataclass(frozen=True)
class CompleteDirectoryList:
    """Verified complete directory listing via Git Trees API (fail-closed on truncated=True)."""

    directory: str
    commit_sha: str
    tree_sha: str
    entries: tuple[TaskListEntry, ...]
    truncated: bool
    completeness_verified: bool


@dataclass(frozen=True)
class PendingWriteIntent:
    """Pre-request operation record persisted BEFORE dispatching a write mutation."""

    operation_id: str
    branch: str
    path: str
    expected_branch_sha: str
    expected_file_sha: str | None
    content_sha256: str


@dataclass(frozen=True)
class ControlledWriteResult:
    branch: str
    path: str
    previous_branch_sha: str
    previous_file_sha: str | None
    commit_sha: str
    blob_sha: str
    content_sha256: str
    operation_id: str
    atomic_expected_head_oid: bool
    readback_verified: bool


@dataclass(frozen=True)
class UnknownWriteReconciliation:
    """Observation-only reconciliation after a timeout/network-unknown write.

    P1-03 guarantees:
    - Never assumes APPLIED solely from identical content (requires exact Operation-Id match
      in commit message + parent chain + matching content SHA-256).
    - Never assumes NOT_APPLIED solely from unchanged HEAD (request may still be in-flight ->
      returns UNKNOWN_IN_FLIGHT_OR_UNAPPLIED).
    - auto_retry_allowed is strictly False; automatic blind retries are forbidden.
    """

    branch: str
    path: str
    operation_id: str
    remote_branch_sha: str
    outcome: str  # "APPLIED_VERIFIED_BY_OP_ID" | "UNKNOWN_IN_FLIGHT_OR_UNAPPLIED" | "CONFLICT_OTHER_ACTOR_SAME_CONTENT" | "UNKNOWN_OR_DIVERGED"
    matched_commit_sha: str | None
    remote_blob_sha: str | None
    remote_content_sha256: str | None
    auto_retry_allowed: bool = False


@dataclass(frozen=True)
class ProvenanceVerificationResult:
    """GitHub identity & permission evidence record (Stage 3: evidence-only, default-deny).

    P0-02 guarantee: remote_authorized is hard-denied (False) in Stage 3 regardless of
    account link or permission; unsigned commits are explicitly flagged as blockers.
    """

    commit_sha: str
    github_login: str | None
    repo_permission: str | None
    signature_verified: bool
    signature_reason: str
    evidence_complete: bool
    remote_authorized: bool
    denial_reasons: tuple[str, ...] = field(default_factory=tuple)


# =====================================================================
# Controlled GitHub REST & GraphQL API Adapter
# =====================================================================


class GitHubAdapter:
    """Scoped, atomic-capable, auditable GitHub API communication adapter."""

    def __init__(
        self,
        policy: GitHubScopePolicy,
        *,
        token_provider: TokenProvider | None = None,
        transport: HttpTransport | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.policy = policy
        self._token_provider: TokenProvider = token_provider or NullTokenProvider()
        self._transport: HttpTransport = transport or UrllibHttpTransport()
        self._timeout_seconds = float(timeout_seconds)
        # In-process idempotency guard against blind duplicate write submissions
        self._submitted_write_keys: set[tuple[str, str, str, str]] = set()
        # Pre-request persisted operation intents & used operation IDs (R1 residual fix)
        self._pending_operations: dict[str, PendingWriteIntent] = {}
        self._used_operation_ids: set[str] = set()

    def get_pending_operation(self, operation_id: str) -> PendingWriteIntent | None:
        """Retrieve a write intent persisted prior to dispatching a GraphQL mutation."""
        return self._pending_operations.get(operation_id)

    def list_pending_operations(self) -> tuple[PendingWriteIntent, ...]:
        """Return all pre-request write intents recorded in this adapter session."""
        return tuple(self._pending_operations.values())

    def __repr__(self) -> str:
        return (
            f"GitHubAdapter(repo='{self.policy.owner}/{self.policy.repo}', "
            f"api_version='{GITHUB_API_VERSION}')"
        )

    def _build_headers(self, *, require_auth: bool = False) -> dict[str, str]:
        headers = {
            "Accept": GITHUB_ACCEPT_HEADER,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "DouyinAIStudio-GitHubAdapter/DY-DEV-001-03-R1",
        }
        if getattr(self._transport, "handles_auth_internally", False):
            return headers
        token = self._token_provider.get_token()
        if require_auth and not token:
            raise GitHubAuthenticationError(
                "Authenticated GitHub token required for this operation (BLOCKED: missing credentials)."
            )
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _repo_url(self, suffix: str) -> str:
        base = self.policy.api_base_url.rstrip("/")
        return f"{base}/repos/{self.policy.owner}/{self.policy.repo}{suffix}"

    def _graphql_url(self) -> str:
        base = self.policy.api_base_url.rstrip("/")
        return f"{base}/graphql"

    def _parse_int_header(self, resp: HttpResponse, name: str) -> int | None:
        raw = resp.header(name)
        if raw is None:
            return None
        try:
            return int(raw.strip())
        except ValueError:
            return None

    def _raise_for_status(self, resp: HttpResponse, context: str) -> None:
        code = resp.status_code
        if 200 <= code < 300:
            return

        detail = ""
        try:
            parsed = resp.json()
            if isinstance(parsed, Mapping) and "message" in parsed:
                detail = str(parsed["message"])
        except Exception:
            detail = resp.body[:200].decode("utf-8", errors="replace")

        if code == 404:
            raise GitHubNotFoundError(
                f"GitHub 404 Not Found ({context}): {detail}", status_code=404
            )
        if code == 401:
            raise GitHubAuthenticationError(
                f"GitHub 401 Unauthorized ({context}): {detail}", status_code=401
            )

        retry_after = self._parse_int_header(resp, "Retry-After")
        remaining = self._parse_int_header(resp, "X-RateLimit-Remaining")
        reset_epoch = self._parse_int_header(resp, "X-RateLimit-Reset")

        if code == 429 or (
            code == 403
            and (
                retry_after is not None
                or remaining == 0
                or "rate limit" in detail.lower()
            )
        ):
            raise GitHubRateLimitError(
                f"GitHub rate limit exceeded ({code}, {context}): {detail}",
                status_code=code,
                retry_after_seconds=retry_after,
                reset_epoch=reset_epoch,
            )

        if code == 403:
            raise GitHubPermissionError(
                f"GitHub 403 Permission Denied ({context}): {detail}", status_code=403
            )
        if code in (409, 422):
            raise GitHubConflictError(
                f"GitHub {code} Conflict/Validation ({context}): {detail}", status_code=code
            )
        if 500 <= code < 600:
            raise GitHubServerError(
                f"GitHub {code} Server Error ({context}): {detail}", status_code=code
            )
        raise GitHubAdapterError(
            f"Unexpected GitHub HTTP {code} ({context}): {detail}", status_code=code
        )

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        context: str,
        require_auth: bool = False,
        json_body: Mapping[str, Any] | None = None,
    ) -> tuple[Any, HttpResponse]:
        headers = self._build_headers(require_auth=require_auth)
        body_bytes: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        resp = self._transport.request(
            method=method,
            url=url,
            headers=headers,
            body=body_bytes,
            timeout=self._timeout_seconds,
        )
        self._raise_for_status(resp, context)
        return resp.json(), resp

    # -----------------------------------------------------------------
    # Read APIs (scoped repository, branch, fixed-commit, Git Trees)
    # -----------------------------------------------------------------

    def get_ref(self, branch: str) -> GitRefInfo:
        """Read current commit SHA of an allowed branch ref."""
        checked_branch = self.policy.assert_read_branch(branch)
        quoted = urllib.parse.quote(checked_branch, safe="/")
        data, _ = self._request_json(
            "GET",
            self._repo_url(f"/git/ref/heads/{quoted}"),
            context=f"get_ref:{checked_branch}",
        )
        obj = data.get("object", {}) if isinstance(data, Mapping) else {}
        sha = str(obj.get("sha", ""))
        if not SHA40_PATTERN.fullmatch(sha):
            raise GitHubAdapterError(f"Invalid commit SHA returned for branch '{checked_branch}'.")
        return GitRefInfo(
            branch=checked_branch,
            commit_sha=sha,
            object_type=str(obj.get("type", "commit")),
        )

    def get_commit(self, commit_sha: str) -> CommitInfo:
        """Read immutable commit metadata at a fixed 40-hex commit SHA."""
        if not isinstance(commit_sha, str) or not SHA40_PATTERN.fullmatch(commit_sha):
            raise ScopeViolationError(
                f"get_commit requires a fixed 40-hex commit SHA; got '{commit_sha}'."
            )
        data, _ = self._request_json(
            "GET",
            self._repo_url(f"/commits/{commit_sha}"),
            context=f"get_commit:{commit_sha[:8]}",
        )
        commit_obj = data.get("commit", {})
        tree_sha = str(commit_obj.get("tree", {}).get("sha", ""))
        parents = tuple(str(p.get("sha", "")) for p in data.get("parents", []))
        gh_author = data.get("author") or {}
        gh_committer = data.get("committer") or {}
        verif = commit_obj.get("verification") or {}
        raw_author = commit_obj.get("author") or {}
        return CommitInfo(
            commit_sha=str(data.get("sha", commit_sha)),
            tree_sha=tree_sha,
            parent_shas=parents,
            message=str(commit_obj.get("message", "")),
            github_author_login=gh_author.get("login") if isinstance(gh_author, Mapping) else None,
            github_committer_login=(
                gh_committer.get("login") if isinstance(gh_committer, Mapping) else None
            ),
            signature_verified=bool(verif.get("verified") is True),
            signature_reason=str(verif.get("reason", "unsigned")),
            untrusted_git_author_name=str(raw_author.get("name", "")),
            untrusted_git_author_email=str(raw_author.get("email", "")),
        )

    def get_file(self, path: str, *, ref: str) -> RepoFileContent:
        """Read a scoped file at a fixed commit SHA or allowed branch, verifying Git blob SHA."""
        checked_ref = self.policy.assert_read_ref(ref)
        checked_path = self.policy.assert_read_path(path)
        quoted_path = urllib.parse.quote(checked_path, safe="/")
        quoted_ref = urllib.parse.quote(checked_ref, safe="")
        data, _ = self._request_json(
            "GET",
            self._repo_url(f"/contents/{quoted_path}?ref={quoted_ref}"),
            context=f"get_file:{checked_path}@{checked_ref[:12]}",
        )
        if not isinstance(data, Mapping) or data.get("type") != "file":
            raise GitHubAdapterError(f"Expected file response for '{checked_path}'.")
        blob_sha = str(data.get("sha", ""))
        if not SHA40_PATTERN.fullmatch(blob_sha):
            raise GitHubAdapterError(f"Invalid blob SHA returned for '{checked_path}'.")
        encoding = data.get("encoding")
        if encoding != "base64" or not isinstance(data.get("content"), str):
            raise GitHubAdapterError(
                f"Unsupported or missing base64 content encoding for '{checked_path}'."
            )
        raw_bytes = base64.b64decode(data["content"])
        computed_blob = compute_git_blob_sha(raw_bytes)
        if computed_blob != blob_sha:
            raise GitHubReadbackMismatchError(
                f"Blob SHA integrity mismatch for '{checked_path}': "
                f"expected {blob_sha}, computed {computed_blob}."
            )
        return RepoFileContent(
            path=checked_path,
            ref=checked_ref,
            blob_sha=blob_sha,
            size=len(raw_bytes),
            content_bytes=raw_bytes,
            content_sha256=compute_sha256(raw_bytes),
        )

    def _get_tree_strict(self, tree_sha: str, *, context: str) -> list[Mapping[str, Any]]:
        """Fetch a single non-recursive Git tree and fail-closed on truncated/missing flag."""
        if not SHA40_PATTERN.fullmatch(tree_sha):
            raise GitHubAdapterError(f"Invalid tree SHA: '{tree_sha}'.")
        data, _ = self._request_json(
            "GET",
            self._repo_url(f"/git/trees/{tree_sha}"),
            context=context,
        )
        if not isinstance(data, Mapping) or not isinstance(data.get("tree"), list):
            raise GitHubAdapterError(f"Malformed Git Trees response ({context}).")
        truncated = data.get("truncated")
        if type(truncated) is not bool:
            raise GitHubIncompleteListingError(
                f"Git Trees response missing boolean 'truncated' completeness flag ({context})."
            )
        if truncated:
            raise GitHubIncompleteListingError(
                f"Git Trees listing truncated=True ({context}); refusing incomplete task list."
            )
        entries = data["tree"]
        if len(entries) >= GIT_TREE_MAX_ENTRIES:
            raise GitHubIncompleteListingError(
                f"Git Trees entry count {len(entries)} reached API ceiling ({GIT_TREE_MAX_ENTRIES}); "
                "completeness cannot be guaranteed."
            )
        return entries

    def list_directory_complete(self, directory: str, *, ref: str) -> CompleteDirectoryList:
        """Verifiably complete directory listing via Git Trees API pinned to a single commit SHA.

        P1-04 guarantee: bypasses the 1,000-entry Contents API cap by walking non-recursive
        Git subtrees from the pinned commit's root tree, and fails closed (`GitHubIncompleteListingError`)
        whenever `truncated=True` or any completeness guarantee cannot be verified.
        """
        checked_ref = self.policy.assert_read_ref(ref)
        checked_dir = self.policy.assert_read_path(directory.rstrip("/"))

        commit_sha = (
            checked_ref if SHA40_PATTERN.fullmatch(checked_ref) else self.get_ref(checked_ref).commit_sha
        )
        commit = self.get_commit(commit_sha)
        cur_tree_sha = commit.tree_sha

        for seg in checked_dir.split("/"):
            tree_items = self._get_tree_strict(cur_tree_sha, context=f"tree_walk:{seg}")
            next_sha: str | None = None
            for item in tree_items:
                if item.get("path") == seg and item.get("type") == "tree":
                    next_sha = str(item.get("sha", ""))
                    break
            if next_sha is None:
                raise GitHubNotFoundError(
                    f"Directory segment '{seg}' not found in tree for '{checked_dir}'@{commit_sha[:8]}.",
                    status_code=404,
                )
            cur_tree_sha = next_sha

        final_items = self._get_tree_strict(cur_tree_sha, context=f"tree_dir:{checked_dir}")
        entries: list[TaskListEntry] = []
        for item in final_items:
            name = str(item.get("path", ""))
            raw_type = str(item.get("type", "blob"))
            entry_type = "file" if raw_type == "blob" else ("dir" if raw_type == "tree" else raw_type)
            entries.append(
                TaskListEntry(
                    name=name,
                    path=f"{checked_dir}/{name}",
                    blob_sha=str(item.get("sha", "")),
                    entry_type=entry_type,
                    size=int(item.get("size", 0) or 0),
                )
            )

        return CompleteDirectoryList(
            directory=checked_dir,
            commit_sha=commit_sha,
            tree_sha=cur_tree_sha,
            entries=tuple(entries),
            truncated=False,
            completeness_verified=True,
        )

    def _validate_pagination_next_url(
        self,
        next_url: str,
        *,
        expected_endpoint_path: str,
        expected_ref: str,
    ) -> None:
        """P1-04 strict Link rel='next' validator: enforces exact host, directory endpoint, and fixed ref."""
        expected_base = urllib.parse.urlparse(self.policy.api_base_url)
        parsed = urllib.parse.urlparse(next_url)
        if parsed.scheme != expected_base.scheme or parsed.netloc != expected_base.netloc:
            raise ScopeViolationError(
                "Pagination Link URL escaped scoped API scheme/host boundary."
            )
        if parsed.path != expected_endpoint_path:
            raise ScopeViolationError(
                f"Pagination Link URL switched endpoint/directory: expected '{expected_endpoint_path}', "
                f"got '{parsed.path}'."
            )
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if qs.get("ref") != [expected_ref]:
            raise ScopeViolationError(
                f"Pagination Link URL switched or dropped fixed ref: expected '{expected_ref}', "
                f"got '{qs.get('ref')}'."
            )

    def list_tasks_paginated(
        self,
        directory: str,
        *,
        ref: str,
        per_page: int = 30,
        max_pages: int = 20,
    ) -> PaginatedTaskList:
        """Diagnostic-only Contents API directory listing with strict Link & ceiling checks.

        IMPORTANT (DY-DEV-001-04): Formal candidate task discovery MUST use
        `list_directory_complete()` pinned to a fixed 40-hex commit SHA via Git Trees API.
        This Contents API helper is retained for diagnostics only and still enforces:
        - Strict `Link rel='next'` host, exact directory endpoint, and fixed `ref` checks.
        - Fail-closed `GitHubIncompleteListingError` on `>= 1000` entries or page exhaustion.
        """
        checked_ref = self.policy.assert_read_ref(ref)
        checked_dir = self.policy.assert_read_path(directory.rstrip("/"))
        if per_page < 1 or per_page > 100:
            raise ValueError("per_page must be between 1 and 100.")
        if max_pages < 1:
            raise ValueError("max_pages must be >= 1.")

        quoted_dir = urllib.parse.quote(checked_dir, safe="/")
        quoted_ref = urllib.parse.quote(checked_ref, safe="")
        expected_endpoint_path = (
            f"/repos/{self.policy.owner}/{self.policy.repo}/contents/{quoted_dir}"
        )
        next_url: str | None = (
            self._repo_url(
                f"/contents/{quoted_dir}?ref={quoted_ref}&per_page={per_page}&page=1"
            )
        )

        entries: list[TaskListEntry] = []
        pages_fetched = 0
        seen_urls: set[str] = set()

        while next_url is not None:
            if pages_fetched >= max_pages:
                raise GitHubIncompleteListingError(
                    f"Pagination exceeded max_pages={max_pages} with remaining next page for "
                    f"'{checked_dir}'; refusing incomplete task list."
                )
            self._validate_pagination_next_url(
                next_url,
                expected_endpoint_path=expected_endpoint_path,
                expected_ref=checked_ref,
            )
            if next_url in seen_urls:
                raise GitHubAdapterError("Pagination loop detected in Link header.")
            seen_urls.add(next_url)

            data, resp = self._request_json(
                "GET", next_url, context=f"list_tasks:{checked_dir}:p{pages_fetched + 1}"
            )
            pages_fetched += 1
            if not isinstance(data, list):
                raise GitHubAdapterError(
                    f"Expected directory listing array for '{checked_dir}'."
                )
            for item in data:
                if not isinstance(item, Mapping):
                    continue
                entries.append(
                    TaskListEntry(
                        name=str(item.get("name", "")),
                        path=str(item.get("path", "")),
                        blob_sha=str(item.get("sha", "")),
                        entry_type=str(item.get("type", "file")),
                        size=int(item.get("size", 0)),
                    )
                )

            if len(entries) >= CONTENTS_API_MAX_ENTRIES:
                raise GitHubIncompleteListingError(
                    f"Contents API listing for '{checked_dir}' reached {len(entries)} entries "
                    f"(limit {CONTENTS_API_MAX_ENTRIES}); completeness not guaranteed — use "
                    "list_directory_complete() via Git Trees API."
                )

            link_hdr = resp.header("Link")
            if link_hdr:
                m = LINK_NEXT_PATTERN.search(link_hdr)
                next_url = m.group(1) if m else None
            else:
                next_url = None

        return PaginatedTaskList(
            directory=checked_dir,
            ref=checked_ref,
            entries=tuple(entries),
            pages_fetched=pages_fetched,
            truncated=False,
            completeness_verified=True,
        )

    # -----------------------------------------------------------------
    # P0-01: Atomic Controlled Write via GraphQL `createCommitOnBranch`
    # -----------------------------------------------------------------

    def controlled_write_file(
        self,
        *,
        branch: str,
        path: str,
        content_bytes: bytes,
        commit_message: str,
        expected_branch_sha: str,
        expected_file_sha: str | None,
        operation_id: str | None = None,
        on_before_send: Callable[[PendingWriteIntent], None] | None = None,
    ) -> ControlledWriteResult:
        """Perform an atomic server-side CAS write on an isolated test branch via GraphQL.

        P0-01 & Stage 4 residual guarantees:
        - Uses GitHub GraphQL `createCommitOnBranch` passing `expectedHeadOid=expected_branch_sha`,
          closing the GET-HEAD -> PUT-contents race window even when concurrent commits modify
          unrelated files on the same branch.
        - Generates and persists `PendingWriteIntent` (with unique `operation_id`) BEFORE
          sending any network request, rejecting duplicate `operation_id` reuse.
        - Embeds `Operation-Id: <operation_id>` as an exact standalone line in the commit body
          and verifies exact standalone-line match on mandatory post-write read-back.
        """
        checked_branch, checked_path = self.policy.assert_write_target(branch, path)
        if not SHA40_PATTERN.fullmatch(expected_branch_sha):
            raise ScopeViolationError("expected_branch_sha must be a 40-hex commit SHA.")
        if expected_file_sha is not None and not SHA40_PATTERN.fullmatch(expected_file_sha):
            raise ScopeViolationError("expected_file_sha must be None or a 40-hex blob SHA.")
        if not commit_message or not commit_message.strip():
            raise ValueError("commit_message must be non-empty.")
        if OPERATION_ID_ANY_MARKER_PATTERN.search(commit_message):
            raise ValueError(
                "commit_message headline must not embed duplicate Operation-Id markers."
            )

        op_id = operation_id or generate_operation_id()
        if not OPERATION_ID_PATTERN.fullmatch(op_id):
            raise ValueError(f"Invalid operation_id format: '{op_id}'.")
        if op_id in self._used_operation_ids:
            raise GitHubConflictError(
                f"Duplicate operation_id '{op_id}' rejected; generate a fresh operation_id after reconciliation."
            )

        content_sha256 = compute_sha256(content_bytes)
        write_key = (checked_branch, checked_path, expected_branch_sha, content_sha256)
        if write_key in self._submitted_write_keys:
            raise GitHubConflictError(
                "Duplicate write request blocked; query remote state instead of blind retry."
            )

        # Pre-flight branch head check (fast-fail before mutation)
        current_ref = self.get_ref(checked_branch)
        if current_ref.commit_sha != expected_branch_sha:
            raise GitHubConflictError(
                f"Stale branch version on '{checked_branch}': expected {expected_branch_sha}, "
                f"remote is {current_ref.commit_sha}."
            )

        # Pre-flight file existence / blob SHA check at expected_branch_sha
        remote_file_sha: str | None = None
        try:
            existing = self.get_file(checked_path, ref=expected_branch_sha)
            remote_file_sha = existing.blob_sha
        except GitHubNotFoundError:
            remote_file_sha = None

        if expected_file_sha is None and remote_file_sha is not None:
            raise GitHubConflictError(
                f"Create conflict: '{checked_path}' already exists with blob SHA {remote_file_sha}."
            )
        if expected_file_sha is not None and remote_file_sha != expected_file_sha:
            raise GitHubConflictError(
                f"Update conflict on '{checked_path}': expected blob SHA {expected_file_sha}, "
                f"remote is {remote_file_sha}."
            )

        # Persist operation intent BEFORE dispatching any write request
        intent = PendingWriteIntent(
            operation_id=op_id,
            branch=checked_branch,
            path=checked_path,
            expected_branch_sha=expected_branch_sha,
            expected_file_sha=expected_file_sha,
            content_sha256=content_sha256,
        )
        self._pending_operations[op_id] = intent
        self._used_operation_ids.add(op_id)
        self._submitted_write_keys.add(write_key)
        if on_before_send is not None:
            on_before_send(intent)

        gql_body = {
            "query": CREATE_COMMIT_ON_BRANCH_MUTATION,
            "variables": {
                "input": {
                    "branch": {
                        "repositoryNameWithOwner": f"{self.policy.owner}/{self.policy.repo}",
                        "branchName": checked_branch,
                    },
                    "expectedHeadOid": expected_branch_sha,
                    "message": {
                        "headline": commit_message.strip(),
                        "body": f"Operation-Id: {op_id}",
                    },
                    "fileChanges": {
                        "additions": [
                            {
                                "path": checked_path,
                                "contents": base64.b64encode(content_bytes).decode("ascii"),
                            }
                        ]
                    },
                }
            },
        }

        try:
            gql_resp, _ = self._request_json(
                "POST",
                self._graphql_url(),
                context=f"graphql_atomic_write:{checked_branch}:{checked_path}",
                require_auth=True,
                json_body=gql_body,
            )
        except GitHubTimeoutError as err:
            raise GitHubTimeoutError(
                str(err),
                status_code=err.status_code,
                operation_id=op_id,
                expected_branch_sha=expected_branch_sha,
            ) from err
        except GitHubNetworkError as err:
            raise GitHubNetworkError(
                str(err),
                status_code=err.status_code,
                operation_id=op_id,
                expected_branch_sha=expected_branch_sha,
            ) from err

        # Parse GraphQL application-level errors (GitHub returns HTTP 200 with "errors" array!)
        if isinstance(gql_resp, Mapping) and gql_resp.get("errors"):
            err_list = gql_resp["errors"]
            messages = "; ".join(
                str(e.get("message", e)) if isinstance(e, Mapping) else str(e)
                for e in err_list
            )
            err_types = {
                str(e.get("type", "")).upper()
                for e in err_list
                if isinstance(e, Mapping)
            }
            low = messages.lower()
            if (
                "STALE_DATA" in err_types
                or "expected branch to point" in low
                or "expectedheadoid" in low
                or "but expected " in low
                or "out of date" in low
                or "not match" in low
                or "conflict" in low
            ):
                raise GitHubConflictError(
                    f"Atomic expectedHeadOid conflict on '{checked_branch}': {messages}",
                    status_code=409,
                )
            if "forbidden" in low or "permission" in low or "not accessible" in low:
                raise GitHubPermissionError(
                    f"GraphQL createCommitOnBranch permission denied: {messages}",
                    status_code=403,
                )
            raise GitHubAdapterError(f"GraphQL createCommitOnBranch failed: {messages}")

        commit_node = (
            ((gql_resp or {}).get("data") or {})
            .get("createCommitOnBranch", {})
            .get("commit", {})
        )
        new_commit_sha = str(commit_node.get("oid", ""))
        if not SHA40_PATTERN.fullmatch(new_commit_sha):
            raise GitHubReadbackMismatchError(
                "GraphQL createCommitOnBranch response missing valid commit OID."
            )

        # Mandatory post-write read-back at the exact returned commit SHA (file + exact standalone Operation-Id)
        readback = self.get_file(checked_path, ref=new_commit_sha)
        readback_commit = self.get_commit(new_commit_sha)
        expected_blob = compute_git_blob_sha(content_bytes)
        op_ok, _ = match_exact_operation_id(readback_commit.message, op_id)
        if (
            readback.blob_sha != expected_blob
            or readback.content_sha256 != content_sha256
            or readback.content_bytes != content_bytes
            or not op_ok
        ):
            raise GitHubReadbackMismatchError(
                f"Post-write read-back verification failed for '{checked_path}'@{new_commit_sha}."
            )

        return ControlledWriteResult(
            branch=checked_branch,
            path=checked_path,
            previous_branch_sha=expected_branch_sha,
            previous_file_sha=expected_file_sha,
            commit_sha=new_commit_sha,
            blob_sha=readback.blob_sha,
            content_sha256=content_sha256,
            operation_id=op_id,
            atomic_expected_head_oid=True,
            readback_verified=True,
        )

    def reconcile_unknown_write(
        self,
        *,
        branch: str,
        path: str,
        expected_branch_sha: str,
        expected_content_sha256: str,
        operation_id: str,
        max_ancestor_depth: int = 20,
    ) -> UnknownWriteReconciliation:
        """P1-03 & DY-DEV-001-05-R1 P1-04 observation-only reconciliation after unknown write.

        - Never claims APPLIED merely from matching file content (requires exact standalone-line
          `Operation-Id: <operation_id>` + expected parent SHA + matching SHA-256 at the exact
          matched commit).
        - Walks the bounded commit history from `remote_branch_sha` back to `expected_branch_sha`
          (up to `max_ancestor_depth`) so a write followed by subsequent legitimate updates can
          still be verified at its exact commit, while never misattributing subsequent updates.
        - Never claims NOT_APPLIED merely from unchanged branch HEAD (request may still be
          in-flight -> returns `UNKNOWN_IN_FLIGHT_OR_UNAPPLIED`).
        - Always sets `auto_retry_allowed=False` to prohibit blind retries.
        """
        checked_branch, checked_path = self.policy.assert_write_target(branch, path)
        if not OPERATION_ID_PATTERN.fullmatch(operation_id):
            raise ValueError(f"Invalid operation_id format: '{operation_id}'.")
        if max_ancestor_depth < 1:
            raise ValueError("max_ancestor_depth must be >= 1.")

        remote_ref = self.get_ref(checked_branch)
        try:
            remote_file = self.get_file(checked_path, ref=remote_ref.commit_sha)
            r_blob = remote_file.blob_sha
            r_sha256 = remote_file.content_sha256
        except GitHubNotFoundError:
            r_blob = None
            r_sha256 = None

        if remote_ref.commit_sha == expected_branch_sha:
            # HEAD has not changed yet — CANNOT rule out an in-flight request!
            return UnknownWriteReconciliation(
                branch=checked_branch,
                path=checked_path,
                operation_id=operation_id,
                remote_branch_sha=remote_ref.commit_sha,
                outcome="UNKNOWN_IN_FLIGHT_OR_UNAPPLIED",
                matched_commit_sha=None,
                remote_blob_sha=r_blob,
                remote_content_sha256=r_sha256,
                auto_retry_allowed=False,
            )

        # Walk bounded first-parent ancestry from remote HEAD back toward expected_branch_sha
        cur_sha: str | None = remote_ref.commit_sha
        visited: set[str] = set()
        matched_commits: list[CommitInfo] = []
        reached_expected_base = False

        for _ in range(max_ancestor_depth):
            if cur_sha is None or cur_sha in visited:
                break
            visited.add(cur_sha)
            commit = self.get_commit(cur_sha)
            op_exact_ok, op_match_status = match_exact_operation_id(
                commit.message, operation_id
            )
            if op_match_status == "DUPLICATE_OR_AMBIGUOUS":
                return UnknownWriteReconciliation(
                    branch=checked_branch,
                    path=checked_path,
                    operation_id=operation_id,
                    remote_branch_sha=remote_ref.commit_sha,
                    outcome="UNKNOWN_AMBIGUOUS_OP_ID",
                    matched_commit_sha=None,
                    remote_blob_sha=r_blob,
                    remote_content_sha256=r_sha256,
                    auto_retry_allowed=False,
                )
            if op_exact_ok:
                matched_commits.append(commit)

            if expected_branch_sha in commit.parent_shas:
                reached_expected_base = True
                break
            cur_sha = commit.parent_shas[0] if commit.parent_shas else None

        if len(matched_commits) > 1:
            return UnknownWriteReconciliation(
                branch=checked_branch,
                path=checked_path,
                operation_id=operation_id,
                remote_branch_sha=remote_ref.commit_sha,
                outcome="UNKNOWN_AMBIGUOUS_OP_ID",
                matched_commit_sha=None,
                remote_blob_sha=r_blob,
                remote_content_sha256=r_sha256,
                auto_retry_allowed=False,
            )

        if len(matched_commits) == 1:
            matched = matched_commits[0]
            if expected_branch_sha in matched.parent_shas:
                try:
                    at_matched = self.get_file(checked_path, ref=matched.commit_sha)
                    m_blob = at_matched.blob_sha
                    m_sha256 = at_matched.content_sha256
                except GitHubNotFoundError:
                    m_blob = None
                    m_sha256 = None
                if m_sha256 == expected_content_sha256:
                    return UnknownWriteReconciliation(
                        branch=checked_branch,
                        path=checked_path,
                        operation_id=operation_id,
                        remote_branch_sha=remote_ref.commit_sha,
                        outcome="APPLIED_VERIFIED_BY_OP_ID",
                        matched_commit_sha=matched.commit_sha,
                        remote_blob_sha=m_blob,
                        remote_content_sha256=m_sha256,
                        auto_retry_allowed=False,
                    )
            # Exact Operation-Id found, but wrong parent or content mismatch -> stay UNKNOWN
            return UnknownWriteReconciliation(
                branch=checked_branch,
                path=checked_path,
                operation_id=operation_id,
                remote_branch_sha=remote_ref.commit_sha,
                outcome="UNKNOWN_OR_DIVERGED",
                matched_commit_sha=None,
                remote_blob_sha=r_blob,
                remote_content_sha256=r_sha256,
                auto_retry_allowed=False,
            )

        # No commit in inspected history carried our Operation-Id
        if reached_expected_base and r_sha256 == expected_content_sha256:
            return UnknownWriteReconciliation(
                branch=checked_branch,
                path=checked_path,
                operation_id=operation_id,
                remote_branch_sha=remote_ref.commit_sha,
                outcome="CONFLICT_OTHER_ACTOR_SAME_CONTENT",
                matched_commit_sha=None,
                remote_blob_sha=r_blob,
                remote_content_sha256=r_sha256,
                auto_retry_allowed=False,
            )

        return UnknownWriteReconciliation(
            branch=checked_branch,
            path=checked_path,
            operation_id=operation_id,
            remote_branch_sha=remote_ref.commit_sha,
            outcome="UNKNOWN_OR_DIVERGED",
            matched_commit_sha=None,
            remote_blob_sha=r_blob,
            remote_content_sha256=r_sha256,
            auto_retry_allowed=False,
        )

    # -----------------------------------------------------------------
    # P0-02: Provenance Evidence Boundary (Stage 3 Hard-Deny Authorization)
    # -----------------------------------------------------------------

    @staticmethod
    def reject_untrusted_local_credential(candidate: Any) -> None:
        """Explicitly reject local strings, enums, state machines, or flags as remote auth."""
        raise GitHubUntrustedSourceError(
            f"Local object of type '{type(candidate).__name__}' (author strings, ActorRole enums, "
            "JSON status/reviewer fields, trusted=True flags, recovery parameters, or mutable "
            "state objects) can NEVER serve as remote GitHub authorization."
        )

    def verify_commit_provenance(
        self,
        *,
        commit_sha: str,
        trusted_logins: Sequence[str],
        require_signature: bool = True,
    ) -> ProvenanceVerificationResult:
        """Collect verifiable GitHub provenance evidence with Stage 3 default-deny authorization.

        P0-02 guarantees:
        - Attempting to lower or disable signature verification (`require_signature=False`) is
          strictly rejected with `GitHubUntrustedSourceError`.
        - Raw git commit author/email strings are ignored; GitHub-linked author login is treated
          as evidence ONLY (never equivalent to cryptographic signer or task publisher authority).
        - `remote_authorized` is permanently `False` in Stage 3 (`STAGE_3_REMOTE_AUTH_HARD_DENY`).
        """
        if require_signature is not True:
            raise GitHubUntrustedSourceError(
                "Disabling or bypassing commit signature verification (require_signature=False) "
                "is strictly forbidden; security standards cannot be lowered to authorize unsigned commits."
            )

        denial_reasons: list[str] = []
        commit = self.get_commit(commit_sha)

        login = commit.github_author_login or commit.github_committer_login
        if not login:
            denial_reasons.append(
                "No GitHub-resolved account login on commit (raw git author strings are untrusted)."
            )

        if not commit.signature_verified:
            denial_reasons.append(
                f"Commit signature not verified by GitHub (reason={commit.signature_reason}); "
                "unsigned commits cannot be authorized."
            )

        trusted_set = frozenset(u.strip() for u in trusted_logins if isinstance(u, str) and u.strip())
        if login and login not in trusted_set:
            denial_reasons.append(f"GitHub login '{login}' is not in trusted_logins allowlist.")

        repo_permission: str | None = None
        if login:
            quoted_login = urllib.parse.quote(login, safe="")
            try:
                perm_data, _ = self._request_json(
                    "GET",
                    self._repo_url(f"/collaborators/{quoted_login}/permission"),
                    context=f"collaborator_permission:{login}",
                    require_auth=True,
                )
                if isinstance(perm_data, Mapping) and isinstance(perm_data.get("permission"), str):
                    repo_permission = perm_data["permission"]
                else:
                    denial_reasons.append("Collaborator permission response missing permission field.")
            except (GitHubAuthenticationError, GitHubPermissionError, GitHubNotFoundError) as err:
                denial_reasons.append(
                    f"Unable to verify collaborator repository permission: {err}"
                )

        if repo_permission is not None and repo_permission not in WRITE_CAPABLE_PERMISSIONS:
            denial_reasons.append(
                f"Insufficient repository permission '{repo_permission}'; requires write/maintain/admin."
            )

        if STAGE_3_REMOTE_AUTH_HARD_DENY:
            denial_reasons.append(
                "Stage 3 outputs provenance evidence only; remote execution/review authorization "
                "remains default-denied until formal identity binding is authorized in a later stage."
            )

        evidence_complete = bool(login is not None and repo_permission is not None)
        return ProvenanceVerificationResult(
            commit_sha=commit.commit_sha,
            github_login=login,
            repo_permission=repo_permission,
            signature_verified=commit.signature_verified,
            signature_reason=commit.signature_reason,
            evidence_complete=evidence_complete,
            remote_authorized=False,
            denial_reasons=tuple(denial_reasons),
        )
