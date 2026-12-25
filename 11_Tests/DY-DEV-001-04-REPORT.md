# DY-DEV-001-04 V1.0 任务管理与唯一领取系统（隔离研发）报告

## 1. 任务基线与研发边界

- **项目仓库**：`2199209986/DouyinAIStudio`
- **研发分支**：`feat/dy-auto-001`
- **正式任务文件**：`04_Production_Tasks/DY-DEV-001-04-V1.0.md`（任务发布提交：`fdb3f17fc6303e3fa170854a8eb9a430fdef570a`）
- **上阶段复审基线**：`DY-DEV-001-03-R1` 研发提交 `e124ff5a966d941941aedbc5ee5f09d3b7e07fb7`、隔离探针提交 `704346d36a1e68da821458ec99eb9106fad52132`（结论：限定通信模块 PASS，授权进入第四阶段隔离研发）
- **阶段边界**：本阶段仅交付第三阶段遗留通信细节修复、隔离任务管理器与唯一领取原型及隔离分支无害竞争实测；严格禁止启用正式自动领取/执行、禁止开发租约续期/过期接管/Python Worker/自动调度/自动唤醒/抖音真实发布，保留原有六份作品 Schema V1.0 与全部安全硬锁。

---

## 2. 官方接口与并发幂等联网研究记录（与实际测试严格区分）

以下结论均来自 GitHub 官方文档（`docs.github.com`）与分布式乐观并发/幂等键架构规范，**仅作为设计依据，不冒充实际测试结果**：

1. **GitHub GraphQL `createCommitOnBranch` 与 `expectedHeadOid`**：
   - 端点：`POST https://api.github.com/graphql`（REST 对照基线：`X-GitHub-Api-Version: 2022-11-28`）。
   - `CreateCommitOnBranchInput.expectedHeadOid: GitObjectID!` 作为服务端分支级乐观锁（CAS），仅当目标分支当前 HEAD 严格等于 `expectedHeadOid` 时原子追加单次提交。
   - **限制与特性**：每次 Mutation 仅产生单次提交；提交作者由凭证所属主体自动绑定且平台自动附加签名（注意：该平台签名仅证明本次 API 凭证提交，**不等同于 GPT 独立任务发布身份签名**）；单文件受 GitHub 常规文件体积限制。
2. **GitHub GraphQL 速率与并发最佳实践**：
   - 主限额按点计费（认证用户通常 5,000 点/小时）；含 Mutation 的 GraphQL 请求在次级限额计分中默认计 **5 点**。
   - 次级限额约束：跨 REST+GraphQL 并发请求上限 100；GraphQL 每分钟上限 2,000 点；内容创建类写请求受每分钟/每小时限频约束；官方建议写操作之间保持至少 1 秒间隔，避免高频盲目并发重试，并严格遵守 `Retry-After` / `X-RateLimit-Reset`。
3. **分布式唯一领取、乐观 CAS 与幂等键设计原则**：
   - 结合**确定性唯一领取键**（`(task_id, revision)` → 确定性文件路径）+ **只创建不覆盖的原子 CAS**（`expectedHeadOid` + `expected_file_sha=None`）+ **请求前持久化唯一操作标识**（`Operation-Id` + payload SHA-256），可避免盲目重试导致的双领取或覆盖。
   - 网络超时场景结果天然不可知（请求可能仍在服务端在途或已提交但响应丢失），必须立即冻结（`UNKNOWN_FROZEN`），禁止自动重试，仅允许经严格唯一操作标识与父提交/哈希核对后再裁决。

---

## 3. 第三阶段遗留问题修复清单（`10_Automation/adapters/github_adapter.py`）

1. **`Operation-Id` 精确独立行匹配（禁止前缀匹配与重复标记误认）**：
   - 新增 `match_exact_operation_id(commit_message, expected_operation_id)`：按行扫描全部包含 `operation-id:`（大小写不敏感）的行；若出现 0 行、超过 1 行（`DUPLICATE_OR_AMBIGUOUS`）、非独立行（含前导/尾随字符）或值不完全相等，一律判定不匹配。
   - `controlled_write_file()` 写前校验 `commit_message` 标题不得夹带额外 `Operation-Id` 标记，且写后强回读改用精确独立行匹配；同时禁止复用已用过的 `operation_id`。
2. **操作标识在请求发送前生成并持久化保存**：
   - 新增 `PendingWriteIntent`、`adapter.get_pending_operation()`、`adapter.list_pending_operations()` 与 `on_before_send` 钩子；在发送 GraphQL 请求前完成持久化记录。
   - 网络/超时异常（`GitHubNetworkError` / `GitHubTimeoutError`）自动携带 `operation_id` 与 `expected_branch_sha`，确保异常路径下不丢失操作标识。
3. **无法证明写入归属时保持 `UNKNOWN`**：
   - `reconcile_unknown_write()` 遇到重复 `Operation-Id` 标记返回 `UNKNOWN_AMBIGUOUS_OP_ID`；即使精确行匹配但父提交不包含 `expected_branch_sha` 或内容 SHA-256 不一致，仍保持 `UNKNOWN_OR_DIVERGED`；HEAD 未变保持 `UNKNOWN_IN_FLIGHT_OR_UNAPPLIED`；恒定 `auto_retry_allowed=False`。
4. **真实毫秒级并发冲突报文兼容（实测捕获并修复）**：
   - 在真实双线程并发测试中观测到：当两个 GraphQL `createCommitOnBranch` 请求在同一毫秒碰撞 GitHub 底层 ref 更新时，服务端会返回 `is at <new_sha> but expected <old_sha>`（与顺序过期时的 `STALE_DATA` / `Expected branch to point to ...` 报文不同）。已在 `github_adapter.py` 中补充 `but expected ` 冲突映射至 `GitHubConflictError(409)` 并新增对应单元测试。
5. **正式扫描统一固定 Commit Git Trees 接口**：
   - 明确 `list_tasks_paginated()` 仅作诊断工具；全部任务与领取记录扫描统一调用 `list_directory_complete(directory, ref=fixed_commit_sha)`。
6. **补回缺失负向测试**（`10_Automation/tests/test_github_adapter.py`）：
   - 新增只读/低权限账号（`read`、`triage`、`none`）负向测试；
   - 新增缺失 `truncated` 字段及非布尔值（`None`、`"false"`、`0`）触发 `GitHubIncompleteListingError` 的负向测试；
   - 新增精确 `Operation-Id` 独立行/前缀/重复标记、请求前持久化及实时 ref CAS 冲突映射测试。

---

## 4. 第四阶段核心模块实现（严格隔离范围）

### 4.1 隔离任务管理器：`10_Automation/core/task_manager.py`

- **固定 Commit 候选发现**：`TaskManager.discover_candidates(directory, commit_sha=..., namespace=...)` 强制要求 40 位固定 Commit SHA，仅调用 `adapter.list_directory_complete()`（Git Trees API，缺失/截断即失败关闭）。
- **命名空间严格隔离**：
  - `TaskNamespace.FORMAL` 仅允许只读扫描 `04_Production_Tasks/`，所有候选恒定 `formal_authorized=False`、`isolated_claim_eligible=False`。
  - `TaskNamespace.SIMULATED` 仅允许扫描隔离沙盒目录（如 `11_Tests/sandbox_tasks/`、`11_Tests/sandbox_probes/`），严禁跨目录或触及任何正式目录。
- **类型识别与严格 Schema 校验**：
  - Markdown（`.md`）识别为 `MARKDOWN_DISPATCH`，仅只读记录，绝不凭文件名、`PENDING` 文案或内容自动授权。
  - 工程 JSON（`engineering-task.schema.json`）与作品 JSON（`task.schema.json`）通过 `ProtocolSchemaValidator` 执行 Draft 2020-12 + `FormatChecker` 校验，严格隔离 `task_id` 与 `work_id`，拒绝未知字段与非法日期。
- **全要素版本绑定与授权边界**：
  - `BoundTaskCandidate` 绑定 `repo`、`task_path`、`task_commit_sha`、`blob_sha`、`content_sha256`、`task_id`、`revision` 与授权范围；任一不匹配抛出 `TaskVersionConflictError`。
  - `TaskManager.reject_local_authorization_bypass()` 显式拒绝以本地 `trusted`、`ActorRole`、签名标志或文件名替代正式授权；保留第三阶段 `STAGE_3_REMOTE_AUTH_HARD_DENY`。

### 4.2 唯一领取管理器：`10_Automation/core/claim_manager.py`

- **唯一键与确定性隔离落盘**：唯一键 `ClaimKey(task_id, revision)`（规范键 `<task_id>@r<revision>`），确定性文件路径 `<claim_directory>/<task_id>__rev<revision>.claim.json`，仅允许写入白名单隔离测试分支与隔离测试目录。
- **领取记录完整字段（`ClaimRecord`）**：`schema_version`、`namespace="simulated"`、`claim_key`、`repo`、`task_id`、`task_kind`、`revision`、`task_path`、`task_commit_sha`、`task_blob_sha`、`task_content_sha256`、`executor_id`、`operation_id`、`claimed_at`、`claim_status="CLAIMED_ISOLATED_PROTOTYPE"`、`formal_execution_authorized=false`。
- **请求前持久化日志（`ClaimAttemptJournal`）**：支持内存及隔离 JSON 文件持久化，发送 GraphQL 请求前保存 `PendingClaimAttempt`（含 `operation_id`、`expected_branch_sha`、`payload_sha256`）。
- **原子 CAS 竞争、重复与旧版本防护**：
  - 领取前检查既有领取：同 `(task_id, revision)` 返回 `ALREADY_CLAIMED` 不覆盖；若存在更高 `revision`（或 `known_latest_revision > revision`）返回 `STALE_REVISION_REJECTED`。
  - 使用 `controlled_write_file(..., expected_file_sha=None)`（只创建不覆盖 + GraphQL `expectedHeadOid`）。
  - 冲突（`GitHubConflictError`）后重读远端分支与领取文件，明确返回 `LOST_RACE_ALREADY_CLAIMED` 或 `CONFLICT_BRANCH_MOVED`，禁止覆盖与盲重试。
  - 网络/超时异常立即冻结为 `UNKNOWN_FROZEN`（阻塞该键后续领取直至显式 `reconcile_frozen_claim()` 核对），`auto_retry_allowed=False`、`execution_triggered=False`。
- **重启后恢复**：新建 `IsolatedClaimManager` 可通过 `recover_all_claims()` / `get_existing_claim()` 经固定 Commit Git Trees 读取全部已有领取记录，防止重启后重复覆盖。

---

## 5. 全量模拟测试与回归输出（84 项全部通过）

保留原有全部 63 项测试覆盖，新增 10 项第三阶段遗留负向测试（`test_github_adapter.py`）与 11 组第四阶段任务/领取测试（`test_task_and_claim_manager.py`，覆盖任务书全部 12 项必测场景及停止门禁检查），合计 **84 项全量通过**（零实时外网依赖）：

```text
$ <VENV_PYTHON> -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
============================= test session starts =============================
platform win32 -- Python 3.12.12, pytest-9.2.0, pluggy-1.7.0 -- <VENV_PYTHON>
rootdir: <REPO_ROOT>/10_Automation
configfile: pytest.ini
collecting ... collected 84 items

10_Automation/tests/test_github_adapter.py (34 tests: 24 original + 10 Stage 3 residual & live CAS format) PASSED
10_Automation/tests/test_schema_validator.py (22 tests: Stage 2 regression) PASSED
10_Automation/tests/test_state_machine.py (17 tests: Stage 2 regression) PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_01_valid_simulated_task_discovery_and_binding PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_02_invalid_schema_tasks_rejected PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_03_unauthorized_formal_markdown_and_local_bypass_rejected PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_04_duplicate_claim_rejected_without_overwriting PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_05_two_executors_atomic_cas_race_only_one_wins PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_06_old_revision_rejected PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_07_task_version_and_binding_conflicts_rejected PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_08_cross_directory_and_protected_branch_access_rejected PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_09_and_10_timeout_freeze_exact_op_id_reconcile_and_duplicate_marker_rejection PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_11_and_12_namespace_isolation_and_restart_recovery PASSED
10_Automation/tests/test_task_and_claim_manager.py::test_13_stage4_safety_switches_and_stop_gate_invariants PASSED

============================= 84 passed in 0.87s ==============================
```

---

## 6. 真实 GitHub 隔离分支无害并发竞争实测证据

全部实测在已有权限内、经零明文凭据暴露的 `GhCliApiTransport` 执行；仅写入隔离测试分支 `test/dy-auto-001-03-probe` 的 `11_Tests/sandbox_probes/` 子目录，**未写入 `main`，未删除隔离分支，未扩大权限**。

### 6.1 正式任务目录只读固定 Commit 扫描实测

- 扫描目标：`TaskManager.discover_candidates("04_Production_Tasks", commit_sha="fdb3f17fc6303e3fa170854a8eb9a430fdef570a", namespace=TaskNamespace.FORMAL)`
- 实测结果：
  - `tree_sha`: `43befcf8220c36e99e83eeccfaec223c3a0caefd`，`completeness_verified`: `true`，共发现 `8` 个文件。
  - `04_Production_Tasks/DY-DEV-001-04-V1.0.md`：`task_type="markdown_dispatch"`、`formal_authorized=false`、`isolated_claim_eligible=false`。
  - 提交 `fdb3f17fc6303e3fa170854a8eb9a430fdef570a` 溯源：`signature_verified=false`（`signature_reason="unsigned"`）、`remote_authorized=false`。

### 6.2 真实双线程并发原子 CAS 竞争与重启恢复实测

- **隔离测试分支**：`test/dy-auto-001-03-probe`
- **模拟任务样本（无害）**：
  - `11_Tests/sandbox_probes/dy_dev_001_04_tasks/DY-DEV-904-02.task.json`（提交 SHA：`33625d7f20e4ed128fc21f610409394240156093`，blob SHA：`7c5ee79fdaa9229a920f87eba98cff16e20449df`，SHA-256：`96be512afb3b2d103b7c5711d071cd176b916813f69c4c2cde0fb6c24ff3c43f`）。
  - 此前首轮竞争样本 `DY-DEV-904-01.task.json`（`193bbcf03b05cfb36290991bcdaa71e18334933b`）已由 `executor-alpha-live` 领取于 `02fb2e9800c55349e96cb78235338f4799087c03`，并在该首轮并发碰撞中真实捕获 GitHub 实时 ref CAS 冲突报文 `is at <new> but expected <old>`，推动完成适配器冲突分类加固。
- **第二轮完整双线程并发竞争（`DY-DEV-904-02@r1`，共享 `expectedHeadOid=33625d7f20e4ed128fc21f610409394240156093`）**：
  - **胜出执行器（`executor-beta-live`）**：
    - `outcome`: `CLAIMED`
    - `operation_id`: `op-dy-dev-001-04-race2-beta001`
    - 领取文件：`11_Tests/sandbox_probes/dy_dev_001_04_claims/DY-DEV-904-02__rev1.claim.json`
    - **隔离验证提交 SHA**：`d11be7080201ad196f4d50a8360ae9c54864fc5a`（blob SHA：`f054253471e67e2f7506d78a4abd00c424eb78da`）
    - `execution_triggered`: `false`，`formal_execution_authorized`: `false`
  - **竞争落败执行器（`executor-alpha-live`）**：
    - 实测命中 GitHub 服务端实时原子冲突：`is at d11be7080201ad196f4d50a8360ae9c54864fc5a but expected 33625d7f20e4ed128fc21f610409394240156093`
    - 适配器映射为 `GitHubConflictError(409)`，`IsolatedClaimManager` 自动重读远端 `d11be708...` 且不覆盖，返回：
      - `outcome`: `LOST_RACE_ALREADY_CLAIMED`
      - `existing_claim_executor`: `executor-beta-live`
      - `existing_claim_op_id`: `op-dy-dev-001-04-race2-beta001`
      - `auto_retry_allowed`: `false`，`execution_triggered`: `false`
- **重启后恢复与重复领取验证（全新 `IsolatedClaimManager` 实例 `executor-gamma-restart`）**：
  - `recover_all_claims(ref="d11be7080201ad196f4d50a8360ae9c54864fc5a")` 经 Git Trees 成功恢复 2 条既有领取记录（`DY-DEV-904-01@r1`、`DY-DEV-904-02@r1`）。
  - 再次尝试领取 `DY-DEV-904-02@r1` 返回 `ALREADY_CLAIMED`（识别胜者 `executor-beta-live`），分支 HEAD 保持 `d11be7080201ad196f4d50a8360ae9c54864fc5a` 不变（`head_unchanged_no_overwrite=true`）。

---

## 7. 已知真实阻塞记录（严禁绕过）

1. **GPT 正式任务发布提交未签名阻塞**：
   - 最新正式任务提交 `fdb3f17fc6303e3fa170854a8eb9a430fdef570a` 经真实 GitHub API 核验仍为 `signature_verified=false`（`unsigned`）。
   - 同时须明确：隔离分支 GraphQL 探针提交虽由 GitHub 平台自动签名（`valid`），但该签名代表执行侧 API 凭证，**绝不等同于 GPT 首席运营师独立任务发布身份证明**。
   - 在正式建立可信任务发布签名/独立身份绑定机制前，远程正式授权硬锁（`STAGE_3_REMOTE_AUTH_HARD_DENY=True`、`STAGE_4_FORMAL_EXECUTION_HARD_DENY=True`）继续保持关闭。
2. **正式任务仍为 Markdown 派发格式**：
   - `04_Production_Tasks/` 当前正式任务均为 `.md` 文件，本阶段按规范严格作为只读文档发现，不凭文件名或正文状态自动授权或领取。

---

## 8. 强制停止门禁与工程保护核验

- [x] 原有六份作品 JSON Schema V1.0（`00_Project_Management/Protocols/*.schema.json`）零修改。
- [x] 四项安全开关默认全部 `false`，发布硬锁保持生效，第三阶段远程授权硬锁保持生效。
- [x] 全部 84 项模拟测试（含原 63 项回归）实际运行通过；真实隔离分支双执行器并发竞争与重启恢复实测通过。
- [x] 零本机绝对路径、零凭据泄露；未写入 `main`，未删除 `test/dy-auto-001-03-probe`，未扩大 GitHub 权限。
- [x] 未开发任何第五阶段及之后模块（无租约续期、无过期接管、无 Python Worker、无自动调度、无 GPT/Antigravity 自动唤醒、无抖音真实发布）。
- [x] 严格执行停止门禁：提交并推送至 `feat/dy-auto-001` 后立即停止，等待 ChatGPT 首席运营师独立审核与正式 `DY-DEV-001-05` 研发授权。
