"""Controlled GitHub REST API communication adapter (DY-DEV-001-03 V1.0).

Official interface baseline:
- GitHub REST API version: 2022-11-28 (X-GitHub-Api-Version: 2022-11-28)
- Accept header: application/vnd.github+json
- Transport: Python stdlib urllib.request (injectable HttpTransport for deterministic testing)

Security & stage-boundary guarantees:
- Strict repository, branch, and path scope enforcement (main/master and formal task/review
  directories are hard-blocked from writes).
- Credentials are read strictly on-demand from authorized local providers and are NEVER logged,
  serialized, embedded in exceptions, or written to the repository.
- Controlled writes require expected branch SHA + expected file SHA (optimistic concurrency),
  forbid blind retries on unknown network/timeout outcomes (query remote state first), and
  enforce mandatory post-write read-back verification at the returned commit SHA.
- Trusted provenance boundary: raw git author strings, JSON status/reviewer strings, local
  ActorRole enums, BlockContext/trusted flags, and legacy READY mappings are NEVER treated as
  remote authorization. Missing or unverifiable GitHub identity/permission evidence is
  default-denied (remote_authorized=False).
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
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

GITHUB_API_BASE_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
GITHUB_ACCEPT_HEADER = "application/vnd.github+json"

SHA40_PATTERN = re.compile(r"^[a-f0-9]{40}$")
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

# Only repository permission levels that can write/maintain
WRITE_CAPABLE_PERMISSIONS: frozenset[str] = frozenset({"admin", "maintain", "write"})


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


# =====================================================================
# Typed Error Hierarchy (all messages automatically secret-sanitized)
# =====================================================================


class GitHubAdapterError(RuntimeError):
    """Base error for GitHub adapter failures. Always sanitizes secret patterns."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(sanitize_secrets(message))


class ScopeViolationError(GitHubAdapterError):
    """Raised when repository, branch, or path scope policy is violated."""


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
    """Raised on HTTP 409/422 concurrency conflict, SHA mismatch, or duplicate write."""


class GitHubServerError(GitHubAdapterError):
    """Raised on HTTP 5xx server-side errors."""


class GitHubNetworkError(GitHubAdapterError):
    """Raised on transport/network connectivity errors."""


class GitHubTimeoutError(GitHubNetworkError):
    """Raised when a request times out; write outcome must be queried, never blindly retried."""


class GitHubReadbackMismatchError(GitHubAdapterError):
    """Raised when mandatory post-write read-back fails blob SHA or content SHA-256 match."""


class GitHubUntrustedSourceError(PermissionError):
    """Raised when untrusted local strings/enums/objects are passed as remote authorization."""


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
# Credential Providers & Injectable HTTP Transport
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


class GhCliApiTransport:
    """Official GitHub CLI (`gh api`) transport that never exposes raw tokens to Python.

    Auth is handled entirely inside the authorized `gh` CLI process; Python never reads,
    stores, or logs any credential string.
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
    """Minimal injectable HTTP transport interface for unit tests & live REST calls."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse: ...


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
# Domain Records (Immutable, Explicit Provenance Boundaries)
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


@dataclass(frozen=True)
class ControlledWriteResult:
    branch: str
    path: str
    previous_branch_sha: str
    previous_file_sha: str | None
    commit_sha: str
    blob_sha: str
    content_sha256: str
    readback_verified: bool


@dataclass(frozen=True)
class UnknownWriteReconciliation:
    """Result of querying remote GitHub state after a timeout/network-unknown write."""

    branch: str
    path: str
    remote_branch_sha: str
    outcome: str  # "APPLIED_VERIFIED" | "NOT_APPLIED" | "CONFLICT_DIVERGED"
    remote_blob_sha: str | None
    remote_content_sha256: str | None


@dataclass(frozen=True)
class ProvenanceVerificationResult:
    """GitHub identity & permission evidence record.

    remote_authorized is strictly default-denied (False) unless:
    - GitHub API resolved an authenticated login for the commit (raw git strings ignored),
    - collaborator permission API verified write/maintain/admin access on the repo,
    - login is in caller's explicit trusted_logins allowlist,
    - and (when require_signature=True) commit signature is verified by GitHub.
    """

    commit_sha: str
    github_login: str | None
    repo_permission: str | None
    signature_verified: bool
    evidence_complete: bool
    remote_authorized: bool
    denial_reasons: tuple[str, ...] = field(default_factory=tuple)


# =====================================================================
# Controlled GitHub REST API Adapter
# =====================================================================


class GitHubAdapter:
    """Scoped, auditable GitHub REST API (2022-11-28) communication adapter."""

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

    def __repr__(self) -> str:
        return (
            f"GitHubAdapter(repo='{self.policy.owner}/{self.policy.repo}', "
            f"api_version='{GITHUB_API_VERSION}')"
        )

    def _build_headers(self, *, require_auth: bool = False) -> dict[str, str]:
        headers = {
            "Accept": GITHUB_ACCEPT_HEADER,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "DouyinAIStudio-GitHubAdapter/DY-DEV-001-03",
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
    # Read APIs (scoped repository, branch, fixed-commit, paginated)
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

    def list_tasks_paginated(
        self,
        directory: str,
        *,
        ref: str,
        per_page: int = 30,
        max_pages: int = 20,
    ) -> PaginatedTaskList:
        """List files under an allowed directory following official Link rel='next' pagination.

        Validates that every Link next URL remains strictly inside the scoped repository API prefix
        to prevent cross-host or cross-repo pagination hijacking.
        """
        checked_ref = self.policy.assert_read_ref(ref)
        checked_dir = self.policy.assert_read_path(directory.rstrip("/"))
        if per_page < 1 or per_page > 100:
            raise ValueError("per_page must be between 1 and 100.")
        if max_pages < 1:
            raise ValueError("max_pages must be >= 1.")

        quoted_dir = urllib.parse.quote(checked_dir, safe="/")
        quoted_ref = urllib.parse.quote(checked_ref, safe="")
        allowed_prefix = self._repo_url("/")
        next_url: str | None = (
            self._repo_url(
                f"/contents/{quoted_dir}?ref={quoted_ref}&per_page={per_page}&page=1"
            )
        )

        entries: list[TaskListEntry] = []
        pages_fetched = 0
        truncated = False
        seen_urls: set[str] = set()

        while next_url is not None:
            if pages_fetched >= max_pages:
                truncated = True
                break
            if not next_url.startswith(allowed_prefix):
                raise ScopeViolationError(
                    "Pagination Link URL escaped scoped repository API boundary."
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
            truncated=truncated,
        )

    # -----------------------------------------------------------------
    # Controlled Write Interface (Isolated Test Branch Only + Read-Back)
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
    ) -> ControlledWriteResult:
        """Perform an optimistic-concurrency, read-back-verified write to an isolated test branch.

        Guards:
        1. Branch must be in allowed_write_branches (main/master permanently forbidden).
        2. Path must be under allowed_write_prefixes (formal dirs permanently forbidden).
        3. Remote branch HEAD must exactly match expected_branch_sha (stale version -> Conflict).
        4. Expected file SHA verified against remote (create fails if exists; update fails if stale).
        5. Duplicate write requests with identical idempotency tuple rejected without blind retry.
        6. Post-write read-back at the returned commit SHA verifies blob SHA and content SHA-256.
        """
        checked_branch, checked_path = self.policy.assert_write_target(branch, path)
        if not SHA40_PATTERN.fullmatch(expected_branch_sha):
            raise ScopeViolationError("expected_branch_sha must be a 40-hex commit SHA.")
        if expected_file_sha is not None and not SHA40_PATTERN.fullmatch(expected_file_sha):
            raise ScopeViolationError("expected_file_sha must be None or a 40-hex blob SHA.")
        if not commit_message or not commit_message.strip():
            raise ValueError("commit_message must be non-empty.")

        content_sha256 = compute_sha256(content_bytes)
        write_key = (checked_branch, checked_path, expected_branch_sha, content_sha256)
        if write_key in self._submitted_write_keys:
            raise GitHubConflictError(
                "Duplicate write request blocked; query remote state instead of blind retry."
            )

        # Pre-flight branch head check (reject stale branch version)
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

        # Record submission key before network call to prevent blind duplicate retries
        self._submitted_write_keys.add(write_key)

        payload: dict[str, Any] = {
            "message": commit_message.strip(),
            "content": base64.b64encode(content_bytes).decode("ascii"),
            "branch": checked_branch,
        }
        if expected_file_sha is not None:
            payload["sha"] = expected_file_sha

        quoted_path = urllib.parse.quote(checked_path, safe="/")
        data, _ = self._request_json(
            "PUT",
            self._repo_url(f"/contents/{quoted_path}"),
            context=f"write:{checked_branch}:{checked_path}",
            require_auth=True,
            json_body=payload,
        )

        new_commit_sha = str((data.get("commit") or {}).get("sha", ""))
        new_blob_sha = str((data.get("content") or {}).get("sha", ""))
        if not SHA40_PATTERN.fullmatch(new_commit_sha) or not SHA40_PATTERN.fullmatch(new_blob_sha):
            raise GitHubReadbackMismatchError(
                "Write response missing valid commit SHA or content blob SHA."
            )

        # Mandatory post-write read-back at the exact returned commit SHA
        readback = self.get_file(checked_path, ref=new_commit_sha)
        expected_blob = compute_git_blob_sha(content_bytes)
        if (
            readback.blob_sha != new_blob_sha
            or readback.blob_sha != expected_blob
            or readback.content_sha256 != content_sha256
            or readback.content_bytes != content_bytes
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
            blob_sha=new_blob_sha,
            content_sha256=content_sha256,
            readback_verified=True,
        )

    def reconcile_unknown_write(
        self,
        *,
        branch: str,
        path: str,
        expected_branch_sha: str,
        expected_content_sha256: str,
    ) -> UnknownWriteReconciliation:
        """Query-first reconciliation after a timeout/network error during write.

        Never retries blindly; inspects remote branch HEAD and file SHA-256 to classify outcome.
        """
        checked_branch, checked_path = self.policy.assert_write_target(branch, path)
        remote_ref = self.get_ref(checked_branch)
        try:
            remote_file = self.get_file(checked_path, ref=remote_ref.commit_sha)
            r_blob = remote_file.blob_sha
            r_sha256 = remote_file.content_sha256
        except GitHubNotFoundError:
            r_blob = None
            r_sha256 = None

        if remote_ref.commit_sha == expected_branch_sha:
            outcome = "NOT_APPLIED"
        elif r_sha256 == expected_content_sha256:
            outcome = "APPLIED_VERIFIED"
        else:
            outcome = "CONFLICT_DIVERGED"

        return UnknownWriteReconciliation(
            branch=checked_branch,
            path=checked_path,
            remote_branch_sha=remote_ref.commit_sha,
            outcome=outcome,
            remote_blob_sha=r_blob,
            remote_content_sha256=r_sha256,
        )

    # -----------------------------------------------------------------
    # Trusted Source / Provenance Verification Boundary (Default-Deny)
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
        """Verify commit provenance strictly from GitHub API identity & collaborator permission.

        - Ignores raw git commit author name/email strings completely.
        - Queries GitHub-resolved login and repository collaborator permission API.
        - Defaults to remote_authorized=False whenever any evidence is missing or unverified.
        """
        denial_reasons: list[str] = []
        commit = self.get_commit(commit_sha)

        # Only GitHub-resolved account login is considered (NEVER untrusted git author strings)
        login = commit.github_author_login or commit.github_committer_login
        if not login:
            denial_reasons.append(
                "No GitHub-resolved account login on commit (raw git author strings are untrusted)."
            )

        if require_signature and not commit.signature_verified:
            denial_reasons.append(
                f"Commit signature not verified by GitHub (reason={commit.signature_reason})."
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

        evidence_complete = bool(login is not None and repo_permission is not None)
        remote_authorized = bool(evidence_complete and len(denial_reasons) == 0)

        return ProvenanceVerificationResult(
            commit_sha=commit.commit_sha,
            github_login=login,
            repo_permission=repo_permission,
            signature_verified=commit.signature_verified,
            evidence_complete=evidence_complete,
            remote_authorized=remote_authorized,
            denial_reasons=tuple(denial_reasons),
        )
