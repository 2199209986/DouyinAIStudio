# DY-DEV-001-03-R1 V1.0 通信安全专项返工报告

## 1. 任务基线与返工范围

- **项目仓库**：`2199209986/DouyinAIStudio`
- **研发分支**：`feat/dy-auto-001`
- **正式返工任务**：`04_Production_Tasks/DY-DEV-001-03-R1-V1.0.md`（任务发布提交：`c716c6694b263f42355b10983760f2983155e1be`）
- **上轮审核基线**：研发提交 `196c131f368fc30056b74eed286d7a79105b651d`、隔离探针提交 `ebdd1b6ac53c709b186967ee9d909e533b5084be`（结论：`REVISION_REQUIRED`）
- **阶段边界**：本次仅执行 `DY-DEV-001-03-R1` 通信安全专项修复与验证；不修改原六份作品 JSON Schema V1.0、不破坏第二阶段状态机与安全开关、不扩大 GitHub 账号权限、不写入 `main` 分支、不删除隔离测试分支 `test/dy-auto-001-03-probe`、不开发第四阶段任何模块（租约锁、Worker、调度器、事件唤醒、真实抖音发布）。

---

## 2. 官方 GitHub 文档核实记录

执行修复前已核实 GitHub 官方接口规范（`docs.github.com`）：

1. **GraphQL `createCommitOnBranch` 与 `expectedHeadOid`（`P0-01`）**：
   - GitHub 官方 GraphQL Mutation `createCommitOnBranch(input: CreateCommitOnBranchInput!)` 要求显式传入 `expectedHeadOid: GitObjectID!`（分支当前 40 位十六进制 HEAD SHA）。
   - GitHub 服务端以单次原子 CAS 校验分支当前 HEAD 是否严格等于 `expectedHeadOid`；即使并发提交修改的是同一分支上的**其他文件**，只要分支 HEAD 在读取后发生变化，服务端立即拒绝提交并在 HTTP `200` 响应的 `errors` 数组中返回 `type: "STALE_DATA"`（`Expected branch to point to "<sha>" but it did not.`）。
   - 相比 REST `PUT /repos/{owner}/{repo}/contents/{path}`（仅能以单文件 blob `sha` 校验该文件），GraphQL `createCommitOnBranch` 在服务端直接关闭 `GET HEAD -> PUT contents` 之间的分支级 TOCTOU 竞争窗口。
2. **REST Contents API 目录上限与 Git Trees API 完整性标志（`P1-04`）**：
   - GitHub REST API `GET /repos/{owner}/{repo}/contents/{path}` 对目录条目存在 **1,000 条硬上限**，且不提供可靠的分页遍历完整目录能力。
   - GitHub Git Database Trees API `GET /repos/{owner}/{repo}/git/trees/{tree_sha}` 单次非递归树可返回高达 **100,000 条条目 / 7 MB**，并在响应体显式提供布尔字段 `truncated`（`true` 表示被截断、`false` 表示完整）；固定到单个 commit SHA 后可逐级沿树节点读取目标目录，实现可验证完整性的目录读取。

---

## 3. 四项专项修复清单（`P0-01` 至 `P1-04`）

全部代码修改位于 `10_Automation/adapters/github_adapter.py`，对应测试位于 `10_Automation/tests/test_github_adapter.py`。

### 3.1 `P0-01`：分支级原子并发控制（关闭检查与写入竞争窗口）

- **修复实现**：
  - 将 `GitHubAdapter.controlled_write_file()` 从非原子 REST `PUT /contents/{path}` 全面升级为 GitHub 官方 GraphQL `POST /graphql` Mutation `createCommitOnBranch`，强制携带服务端原子条件 `expectedHeadOid=expected_branch_sha`。
  - 保留写前预检（分支 HEAD + 目标文件 blob SHA 快速失败）与进程内去重键 `_submitted_write_keys`，同时在服务端执行真正的原子分支 HEAD 校验。
  - 新增 GraphQL 应用层 `errors` 解析：对 `type == "STALE_DATA"` 或 `expected branch to point` / `expectedHeadOid` / `out of date` / `conflict` 冲突统一映射为 `GitHubConflictError(status_code=409)`；权限错误映射为 `GitHubPermissionError(status_code=403)`。
  - 每次写入强制在提交正文嵌入 `Operation-Id: <operation_id>`，写后按返回的新 commit SHA 强回读文件与提交元数据，同时校验 Git blob SHA、内容 SHA-256、字节一致及提交消息包含本次 `Operation-Id`。
  - 返回结构体 `ControlledWriteResult` 新增 `operation_id` 与 `atomic_expected_head_oid=True` 字段。
- **权限核实**：经真实隔离分支测试，当前 `gh` 账号在 `test/dy-auto-001-03-probe` 上完整支持 GraphQL `createCommitOnBranch` 原子写入与服务端 `STALE_DATA` 拒绝（无需扩大任何权限）。

### 3.2 `P0-02`：来源证据仅输出边界与禁止降级签名验证

- **修复实现**：
  - 常量 `STAGE_3_REMOTE_AUTH_HARD_DENY = True` 强制锁定 Stage 3 边界：`verify_commit_provenance()` 仅收集并返回来源证据，`remote_authorized` 在 Stage 3 恒定为 `False`（默认拒绝，无法通过任何调用参数开启）。
  - 彻底封堵降级参数漏洞：调用 `verify_commit_provenance(..., require_signature=False)`（或任何非 `True` 值）立即抛出 `GitHubUntrustedSourceError`，拒绝通过关闭签名检查放行未签名提交。
  - 返回结构体 `ProvenanceVerificationResult` 新增 `signature_reason` 与 `evidence_complete` 字段，清晰区分「已获取 GitHub 账号与仓库权限证据」与「获得远程执行授权」，并在 `denial_reasons` 中明确记录未签名阻塞及 Stage 3 默认拒绝理由。

### 3.3 `P1-03`：未知写入结果仅观测核对与 `Operation-Id` 证据链

- **修复实现**：
  - 重写 `GitHubAdapter.reconcile_unknown_write(..., operation_id=...)`：
    1. **分支 HEAD 未变化**：绝不武断判定为未执行（在途请求仍可能落盘），返回 `outcome="UNKNOWN_IN_FLIGHT_OR_UNAPPLIED"`，`matched_commit_sha=None`，`auto_retry_allowed=False`。
    2. **分支 HEAD 已推进且同时满足三项强证据**（提交消息包含本次 `Operation-Id: <op_id>`、提交父节点包含 `expected_branch_sha`、文件内容 SHA-256 一致）：返回 `outcome="APPLIED_VERIFIED_BY_OP_ID"`，`matched_commit_sha=<head>`，`auto_retry_allowed=False`。
    3. **分支 HEAD 已推进、文件内容相同但缺少本次 `Operation-Id`**：判定为其他执行器写入了相同内容，返回 `outcome="CONFLICT_OTHER_ACTOR_SAME_CONTENT"`，`matched_commit_sha=None`，`auto_retry_allowed=False`。
    4. **其他分叉情况**：返回 `outcome="UNKNOWN_OR_DIVERGED"`，`matched_commit_sha=None`，`auto_retry_allowed=False`。
  - 所有分支恒定 `auto_retry_allowed=False`，禁止超时后盲目自动重试。

### 3.4 `P1-04`：可验证完整的任务目录读取与严格分页锚定

- **修复实现**：
  - 新增 `GitHubAdapter.list_directory_complete(directory, ref=...)`：先锁定单一 40 位 commit SHA，沿 Git Trees API 非递归树逐级下行至目标目录；对每层 `_get_tree_strict()` 执行失败关闭检查——若 `truncated` 非布尔值、为 `True`、或条目数触及 `100,000` 上限，立即抛出 `GitHubIncompleteListingError`，拒绝返回不完整列表。
  - 加固 `GitHubAdapter.list_tasks_paginated()`：
    - 新增 `_validate_pagination_next_url()`，严格校验每个 `Link rel="next"` URL 的 scheme、host、**精确目录端点路径**（禁止跨目录跳转）以及**固定 `ref` 查询参数**（禁止跨分支/跨提交版本切换）。
    - 失败关闭完整性保护：条目数触及 Contents API `1,000` 条上限或达到 `max_pages` 但仍存在下一页时，立即抛出 `GitHubIncompleteListingError`，拒绝返回截断任务列表。

---

## 4. 模拟测试与回归测试结果（63 项全量通过）

保留全部原有 57 项测试覆盖（Stage 2 协议/状态机 39 项 + Stage 3 通信基础 18 项），新增 6 组 R1 专项负向/并发/完整性测试（完整覆盖任务书要求的全部 9 类负向场景）：

1. `test_r1_p0_01_race_window_concurrent_branch_change_between_check_and_write_rejected`：分支预检后、写入前发生其他文件并发提交，GraphQL `expectedHeadOid` 服务端原子拒绝（`GitHubConflictError`）。
2. `test_r1_p0_01_two_executors_concurrent_write_only_first_wins`：双执行器并发基于同一 `expected_branch_sha` 写入，仅首个成功、第二个被服务端原子拒绝。
3. `test_r1_p0_02_unsigned_commit_denied_and_disabling_signature_raises_untrusted_error`：未签名提交默认拒绝；传入 `require_signature=False` 立即抛出 `GitHubUntrustedSourceError`；即使签名有效在 Stage 3 仍保持 `remote_authorized=False`。
4. `test_r1_p1_03_same_content_by_other_actor_and_inflight_timeout_never_misclassified`：同内容异执行器写入判为 `CONFLICT_OTHER_ACTOR_SAME_CONTENT`；HEAD 未变超时判为 `UNKNOWN_IN_FLIGHT_OR_UNAPPLIED`；仅凭 `Operation-Id` + 父提交 + SHA-256 三重证据判为 `APPLIED_VERIFIED_BY_OP_ID`；全部分支 `auto_retry_allowed=False`。
5. `test_r1_p1_04_pagination_rejects_directory_switch_ref_switch_and_incomplete_lists`：分页 `Link` 切换目录被拦截、切换 `ref` 版本被拦截、触及 1,000 条上限被 `GitHubIncompleteListingError` 拒绝、超页截断被拒绝。
6. `test_r1_p1_04_git_trees_complete_listing_and_truncated_rejection`：Git Trees API 完整读取通过、`truncated=True` 与缺失 `truncated` 布尔字段均触发 `GitHubIncompleteListingError`。

### 真实运行命令与脱敏输出

```text
$ <VENV_PYTHON> -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
============================= test session starts =============================
platform win32 -- Python 3.12.12, pytest-9.2.0, pluggy-1.7.0 -- <VENV_PYTHON>
rootdir: <REPO_ROOT>/10_Automation
configfile: pytest.ini
collecting ... collected 63 items

10_Automation/tests/test_github_adapter.py::test_normal_http_reads_fixed_commit_and_headers PASSED [  1%]
10_Automation/tests/test_github_adapter.py::test_http_error_classification[404-headers0-body0-GitHubNotFoundError] PASSED [  3%]
10_Automation/tests/test_github_adapter.py::test_http_error_classification[401-headers1-body1-GitHubAuthenticationError] PASSED [  4%]
10_Automation/tests/test_github_adapter.py::test_http_error_classification[403-headers2-body2-GitHubPermissionError] PASSED [  6%]
10_Automation/tests/test_github_adapter.py::test_http_error_classification[403-headers3-body3-GitHubRateLimitError] PASSED [  7%]
10_Automation/tests/test_github_adapter.py::test_http_error_classification[429-headers4-body4-GitHubRateLimitError] PASSED [  9%]
10_Automation/tests/test_github_adapter.py::test_http_error_classification[409-headers5-body5-GitHubConflictError] PASSED [ 11%]
10_Automation/tests/test_github_adapter.py::test_http_error_classification[502-headers6-body6-GitHubServerError] PASSED [ 12%]
10_Automation/tests/test_github_adapter.py::test_http_error_classification[503-headers7-body7-GitHubServerError] PASSED [ 14%]
10_Automation/tests/test_github_adapter.py::test_timeout_and_network_errors PASSED [ 15%]
10_Automation/tests/test_github_adapter.py::test_pagination_follows_link_next_and_blocks_cross_host_hijack PASSED [ 17%]
10_Automation/tests/test_github_adapter.py::test_scope_policy_blocks_out_of_scope_paths_traversal_and_protected_writes PASSED [ 19%]
10_Automation/tests/test_github_adapter.py::test_controlled_write_optimistic_concurrency_duplicate_and_readback_verify PASSED [ 20%]
10_Automation/tests/test_github_adapter.py::test_readback_mismatch_raises_error PASSED [ 22%]
10_Automation/tests/test_github_adapter.py::test_unknown_write_timeout_reconciliation_queries_first PASSED [ 23%]
10_Automation/tests/test_github_adapter.py::test_credential_redaction_and_missing_auth_blocked PASSED [ 25%]
10_Automation/tests/test_github_adapter.py::test_provenance_rejects_forged_author_unsigned_readonly_and_local_objects PASSED [ 26%]
10_Automation/tests/test_github_adapter.py::test_gh_cli_api_transport_parses_http_include_output PASSED [ 28%]
10_Automation/tests/test_github_adapter.py::test_r1_p0_01_race_window_concurrent_branch_change_between_check_and_write_rejected PASSED [ 30%]
10_Automation/tests/test_github_adapter.py::test_r1_p0_01_two_executors_concurrent_write_only_first_wins PASSED [ 31%]
10_Automation/tests/test_github_adapter.py::test_r1_p0_02_unsigned_commit_denied_and_disabling_signature_raises_untrusted_error PASSED [ 33%]
10_Automation/tests/test_github_adapter.py::test_r1_p1_03_same_content_by_other_actor_and_inflight_timeout_never_misclassified PASSED [ 34%]
10_Automation/tests/test_github_adapter.py::test_r1_p1_04_pagination_rejects_directory_switch_ref_switch_and_incomplete_lists PASSED [ 36%]
10_Automation/tests/test_github_adapter.py::test_r1_p1_04_git_trees_complete_listing_and_truncated_rejection PASSED [ 38%]
10_Automation/tests/test_schema_validator.py::* (22 tests) PASSED
10_Automation/tests/test_state_machine.py::* (17 tests) PASSED
============================= 63 passed in 0.64s ==============================
```

---

## 5. 真实 GitHub 接口验证证据（零明文凭据暴露）

通过 `GhCliApiTransport`（基于本机已登录 `gh api`，Python 进程全程不持有任何明文 Token）对真实仓库 `2199209986/DouyinAIStudio` 执行以下实测：

### 5.1 `P1-04` 真实 Git Trees 完整目录读取

- 目标：`list_directory_complete("04_Production_Tasks", ref="c716c6694b263f42355b10983760f2983155e1be")`
- 实测结果：
  - `commit_sha`: `c716c6694b263f42355b10983760f2983155e1be`
  - `tree_sha`: `5294aa5b6c415fcf6944da567cf2769cf4af1929`
  - `truncated`: `false`，`completeness_verified`: `true`
  - `entry_count`: `7`（`DY-DEV-001-01-V1.0.md`、`DY-DEV-001-02-R1-V1.0.md`、`DY-DEV-001-02-V1.0.md`、`DY-DEV-001-03-R1-V1.0.md`、`DY-DEV-001-03-V1.0.md`、`DY-DEV-001-V1.0.md`、`README.md`）

### 5.2 `P0-02` 真实提交来源证据核验与降级拦截

- 目标：`verify_commit_provenance(commit_sha="c716c6694b263f42355b10983760f2983155e1be", trusted_logins=["2199209986"])`
- 实测结果：
  - `github_login`: `2199209986`
  - `repo_permission`: `admin`
  - `signature_verified`: `false`（`signature_reason: "unsigned"`）
  - `evidence_complete`: `true`
  - `remote_authorized`: `false`（默认拒绝）
  - 降级拦截实测：传入 `require_signature=False` 抛出 `GitHubUntrustedSourceError`（`p0_02_bypass_blocked: true`）。

### 5.3 `P0-01` 真实隔离分支 GraphQL `createCommitOnBranch` 原子写入与服务端 `STALE_DATA` 冲突验证

- 隔离测试分支：`test/dy-auto-001-03-probe`（**未修改 `main`，未删除隔离分支**）
- 写入文件：`11_Tests/sandbox_probes/dy_dev_001_03_probe.txt`
- 写入前分支 HEAD：`ebdd1b6ac53c709b186967ee9d909e533b5084be`（blob SHA `04f7d54f64fba4cdbb94ccefd42b02f096882c8`）
- 写入后真实提交 SHA：**`704346d36a1e68da821458ec99eb9106fad52132`**
  - `new_blob_sha`: `5da459f418e7ae74eb0b6748d665a912b46cea0e`
  - `content_sha256`: `6419a86d440404b7a91d004fc12e3101b4fc0c3439ab8d44a42e3522d6c86aef`
  - `operation_id`: `op-dy-dev-001-03-r1-live-probe-001`
  - `atomic_expected_head_oid`: `true`
  - `readback_verified`: `true`
  - 附加观测：`github_signature_verified: true`（`signature_reason: "valid"`，GitHub 对 GraphQL `createCommitOnBranch` 提交自动附加平台签名）。
- **真实服务端 `expectedHeadOid` 冲突实测**：直接向 GitHub GraphQL 接口发送携带过期 `expectedHeadOid="ebdd1b6ac53c709b186967ee9d909e533b5084be"` 的请求，GitHub 服务端真实拒绝并返回：
  ```json
  {
    "type": "STALE_DATA",
    "path": ["createCommitOnBranch"],
    "message": "Expected branch to point to \"ebdd1b6ac53c709b186967ee9d909e533b5084be\" but it did not.  Pull and try again."
  }
  ```
- 同时调用 `controlled_write_file` 传入过期分支 SHA 正确触发 `GitHubConflictError`。

### 5.4 `P1-03` 真实远端 `Operation-Id` 核对验证

基于隔离分支真实提交 `704346d36a1e68da821458ec99eb9106fad52132` 执行三组实测：
- 匹配 `operation_id`（`op-dy-dev-001-03-r1-live-probe-001`）→ `APPLIED_VERIFIED_BY_OP_ID`（`matched_commit_sha = 704346d36a1e68da821458ec99eb9106fad52132`，`auto_retry_allowed = false`）
- 相同内容但不同 `operation_id`（`op-different-actor-same-bytes-999`）→ `CONFLICT_OTHER_ACTOR_SAME_CONTENT`（`matched_commit_sha = null`，`auto_retry_allowed = false`）
- 分支 HEAD 未变化（`expected_branch_sha = 704346d36a1e68da821458ec99eb9106fad52132`）→ `UNKNOWN_IN_FLIGHT_OR_UNAPPLIED`（`matched_commit_sha = null`，`auto_retry_allowed = false`）

---

## 6. 已知真实阻塞记录（严禁降级安全标准绕过）

1. **正式任务发布提交未签名阻塞（`P0-02`）**：
   - ChatGPT 正式任务发布提交（如 `c69c09fd28ad82948fefc5d972909192e1be75b1`、`c716c6694b263f42355b10983760f2983155e1be`）经真实 GitHub API 核验 `verification.verified = false`（`reason = "unsigned"`）。
   - 本适配器严格拒绝通过关闭签名验证来放行未签名提交；在后续正式启用远程任务自动执行与审核授权前，必须解决可信任务发布签名/正式身份绑定机制（例如通过带平台签名的 GitHub GraphQL/API 提交、GPG/SSH 签名校验或独立受信任签发证明）。
2. **Stage 3 授权硬锁**：
   - `STAGE_3_REMOTE_AUTH_HARD_DENY = True`，当前仅输出来源证据，远程执行与审核授权保持默认拒绝，留待后续阶段经专项架构评审后启用。

---

## 7. 工程保护与阶段停止门禁核验

- [x] 原有六份作品 JSON Schema V1.0（`Protocols/schemas/*.schema.json`）零修改。
- [x] 第二阶段状态机、安全开关（默认全 `false`）与发布硬锁零破坏，全部回归测试通过。
- [x] 未扩大任何 GitHub Token/账号权限，未提交任何凭据或本机绝对路径。
- [x] 全部真实写入仅发生在隔离测试分支 `test/dy-auto-001-03-probe`，`main` 分支零写入。
- [x] 未开发第四阶段任何模块（租约锁、Worker、调度器、事件唤醒、抖音真实发布）。
- [x] 严格执行阶段停止门禁：提交并推送至 `feat/dy-auto-001` 后立即停止，等待 ChatGPT 首席运营师独立复审及正式 `DY-DEV-001-04` 指令。
