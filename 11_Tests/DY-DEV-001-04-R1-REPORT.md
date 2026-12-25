# DY-DEV-001-04-R1 V1.0 任务领取安全专项返工报告

## 1. 任务基线与返工范围

- **项目仓库**：`2199209986/DouyinAIStudio`
- **研发分支**：`feat/dy-auto-001`
- **正式返工任务**：`04_Production_Tasks/DY-DEV-001-04-R1-V1.0.md`（任务发布提交：`7e6d52206f279f5294e95b78615cbfb96d7b2e79`）
- **上轮审核基线**：第四阶段提交 `549cfdb657e4756dcc7082fbc39174ceb20c23c8`、隔离验证提交 `d11be7080201ad196f4d50a8360ae9c54864fc5a`（结论：`REVISION_REQUIRED`，不授权进入第五阶段）
- **阶段红线**：仅对第四阶段隔离任务管理与唯一领取原型执行安全专项加固；保留原六份作品 Schema V1.0、四项安全开关默认关闭、发布硬锁与正式远程授权硬拒绝；严禁开发租约续期、过期接管、Python Worker、自动调度、自动唤醒及抖音真实发布。

---

## 2. 四项专项安全修复详情（`P0-01` 至 `P1-04`）

### 2.1 `P0-01`：强制任务领取入口重新验证（彻底移除绕过路径）

- **修改位置**：`10_Automation/core/claim_manager.py`（`IsolatedClaimManager._reverify_candidate_authoritatively`、`claim_task`）。
- **核心修复**：
  - 彻底删除 `claim_task()` 中的可选参数 `verify_task_snapshot`（传入将直接抛出 `TypeError`，不存在任何跳过入口校验的开关）。
  - `IsolatedClaimManager` 内部强制持有与同一 `GitHubAdapter` 绑定的权威 `TaskManager` 实例。
  - 每次 `claim_task(candidate, ...)` 入口**无条件**通过 `TaskManager.load_and_bind_task(..., namespace=TaskNamespace.SIMULATED, strict_schema=True)` 从固定 Commit SHA 重新读取真实远端任务文件，重新校验：仓库归属、隔离模拟路径与命名空间、Draft 2020-12 Schema 与 `FormatChecker`、初始可领取状态（`PENDING`/`READY`）、`task_id` 与 `revision`、Commit/Blob SHA、内容 SHA-256、授权范围及重新验证后的 `isolated_claim_eligible`。
  - 后续全部版本核验、重复检查及 `ClaimRecord` 构造严格使用重新验证返回的 `reverified` 对象，绝不信任调用者构造的 `BoundTaskCandidate` 字段。

### 2.2 `P0-02`：原子持久化操作日志与未决/不确定异常默认冻结

- **修改位置**：`10_Automation/core/claim_manager.py`（`ClaimAttemptJournal`、`IsolatedClaimManager.__init__`、`claim_task`、`reconcile_frozen_claim`）。
- **核心修复**：
  - **真实远程写入强制持久日志**：当 `GitHubAdapter` 使用真实传输（`GhCliApiTransport` / `UrllibHttpTransport`）时，未提供文件型 `ClaimAttemptJournal(journal_path=...)` 立即抛出 `ClaimJournalError`，禁止内存日志用于真实远端写入。
  - **原子持久化 + 并发锁 + 校验和封包**：`ClaimAttemptJournal` 使用进程内 `RLock` + 跨进程锁文件（`O_CREAT | O_EXCL`），写入采用 `临时文件 -> flush -> fsync -> os.replace` 原子替换，并以 `schema_version` + `journal_sha256` 封包；日志截断、损坏或校验和失配立即抛出 `ClaimJournalCorruptError`（失败关闭，绝不视为空日志）；写盘中断时自动回滚内存并保留原日志文件完好，中止远端请求。
  - **禁止重复 `operation_id` 覆写历史**：`record_new()` 拒绝已存在的 `operation_id`（`DuplicateOperationIdError`）；终态（`CLAIMED` / `LOST_RACE`）禁止篡改。
  - **全部未决意图重启后默认冻结**：`UNRESOLVED_FREEZING_STATES = {"PENDING_BEFORE_SEND", "UNKNOWN_FROZEN"}`；即使进程在写完 `PENDING_BEFORE_SEND` 后、收到响应前崩溃/断电，重启加载日志后 `has_frozen_attempt()` 仍直接冻结该键（抛出 `ClaimFrozenError`），直到显式调用 `reconcile_frozen_claim()` 经严格 `Operation-Id` + 父提交 + SHA-256 核对。
  - **全覆盖不确定异常冻结**：网络超时（`GitHubTimeoutError`）、网络错误（`GitHubNetworkError`）、HTTP 5xx（`GitHubServerError`）、写后回读失败（`GitHubReadbackMismatchError`）、其他不确定适配器错误（`GitHubAdapterError`）以及**冲突后远端查询失败**全部自动冻结为 `UNKNOWN_FROZEN` 并持久化至日志，`auto_retry_allowed=False`。

### 2.3 `P1-03`：绑定同一 CAS 前置条件的权威任务版本识别

- **修改位置**：`10_Automation/core/task_manager.py`（`TaskManager.verify_authoritative_task_version`、`AuthoritativeVersionCheck`）及 `10_Automation/core/claim_manager.py`。
- **核心修复**：
  - 在 `claim_task()` 解析 `expected_branch_sha` 后，立即在同一 `expected_branch_sha`（即 GraphQL `createCommitOnBranch` 的 `expectedHeadOid` 前置条件）上经 Git Trees 完整目录接口扫描隔离任务目录。
  - **已发布但未领取的高版本拦截**：即使更高 `revision` 尚未被任何人领取且调用者未传入 `known_latest_revision`，也直接返回 `STALE_REVISION_REJECTED`（零远端写入）。
  - **同 `(task_id, revision)` 异内容冲突拦截**：若目录中存在同 `task_id` 与同 `revision` 但 `blob_sha` / `content_sha256` 不同的多份文件，或候选文件内容与权威快照漂移，立即抛出 `TaskVersionConflictError`。
  - **无法确认最新版本默认拒绝**：权威目录不可读、被截断或包含任何损坏/不可解析的 `.json` 任务文件时，一律抛出 `TaskVersionConflictError`（失败关闭）。

### 2.4 `P1-04`：领取记录 Draft 2020-12 严格 Schema 与绑定校验（失败关闭）

- **新增文件**：`10_Automation/core/claim_record_schema.json`。
- **修改位置**：`10_Automation/core/claim_manager.py`（`ClaimRecord.from_json_bytes`、`get_existing_claim`、`recover_all_claims`）。
- **核心修复**：
  - 使用 `Draft202012Validator` + `FormatChecker` 校验全部 16 项必填字段、严格字段类型、`additionalProperties: false`（拒绝任何未知字段）、RFC 3339 `claimed_at`、40 位 Commit/Blob SHA、64 位 SHA-256、`claim_status == "CLAIMED_ISOLATED_PROTOTYPE"`、`formal_execution_authorized === false`、严防 Python `bool` 强转 `int`（`type(revision) is int`）。
  - 严格绑定检查：`task_kind` ↔ `task_id` 命名空间一致性、`claim_key` 一致性、`repo` 归属一致性、隔离模拟 `task_path` 归属与规范化校验、以及远端文件名与记录键严格一致（`<task_id>__rev<revision>.claim.json`）。
  - **批量恢复失败关闭**：`recover_all_claims()` 及 `claim_task()` 发现任何损坏、伪造、文件名不匹配或重复 `claim_key` 的记录时立即抛出 `ClaimRecordCorruptError` 并停止领取流程，绝不忽略或当作不存在。

---

## 3. 恢复能力边界与已知限制（明确区分，不夸大范围）

| 故障/部署范围 | 实际保护机制 | 明确边界与限制 |
|---|---|---|
| **单进程重启（同一持久日志）** | 本地原子 `ClaimAttemptJournal`（临时文件 + `fsync` + `os.replace` + `journal_sha256`）在重启后默认冻结所有 `PENDING_BEFORE_SEND` 与 `UNKNOWN_FROZEN` 意图。 | 仅保护该日志记录的未决操作；磁盘彻底损坏时需人工依据远端 Git 提交核查。 |
| **同机跨进程（共享同一 `journal_path`）** | 通过 `O_CREAT \| O_EXCL` 锁文件串行化读写并在每次读写前重新加载磁盘最新状态，同机共享日志进程可见未决冻结。 | 若同机进程未配置共享同一 `journal_path`，彼此无法看到对方的本地未决意图。 |
| **跨机器 / 独立日志执行器** | 依赖 GitHub 服务端 GraphQL `createCommitOnBranch(expectedHeadOid)` 原子 CAS 与已落盘远端领取记录防止双领取或覆盖。 | **本地文件日志不等于全局分布式冻结**：机器 A 在途/未落盘的 `PENDING_BEFORE_SEND` 意图无法通过本地文件阻止机器 B；跨机全局租约/协调不在第四阶段范围内。 |
| **正式任务远程授权阻塞** | `STAGE_3_REMOTE_AUTH_HARD_DENY=True`、`STAGE_4_FORMAL_EXECUTION_HARD_DENY=True`。 | GPT 正式任务提交 `7e6d52206f279f5294e95b78615cbfb96d7b2e79` 仍为 `unsigned`，远程正式授权持续保持硬拒绝。 |

---

## 4. 全量测试与故障注入结果（101 项全部通过）

完整保留原有 84 项测试覆盖，新增 17 项 `DY-DEV-001-04-R1` 专项负向与故障注入测试（涵盖候选伪造、正式路径伪装、非初始状态、`verify_task_snapshot=False` 移除、真实传输拒绝内存日志、`PENDING_BEFORE_SEND` 模拟断电崩溃与重启冻结恢复、日志校验和损坏/截断、原子写中断回滚、重复 `operation_id` 拒绝、HTTP 503、回读失败、冲突后查询失败、高版本未领取拒绝、同键异内容冲突、目录含损坏 JSON 失败关闭、10 类伪造/损坏领取记录及错误文件名拦截）：

```text
$ <VENV_PYTHON> -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
============================= test session starts =============================
platform win32 -- Python 3.12.12, pytest-9.2.0, pluggy-1.7.0 -- <VENV_PYTHON>
rootdir: <REPO_ROOT>/10_Automation
configfile: pytest.ini
collecting ... collected 101 items

10_Automation/tests/test_github_adapter.py (34 tests) PASSED
10_Automation/tests/test_schema_validator.py (22 tests) PASSED
10_Automation/tests/test_state_machine.py (17 tests) PASSED
10_Automation/tests/test_task_and_claim_manager.py (28 tests: 11 Stage 4 + 17 R1 hardening & fault injection) PASSED
  - test_r1_p0_01_forged_candidate_formal_disguise_non_initial_status_and_no_bypass PASSED
  - test_r1_p0_02_real_transport_requires_durable_journal PASSED
  - test_r1_p0_02_crash_at_pending_before_send_freezes_after_restart_and_reconciles PASSED
  - test_r1_p0_02_journal_corruption_interrupted_write_and_duplicate_op_id PASSED
  - test_r1_p0_02_http_5xx_readback_mismatch_and_post_conflict_query_failure_all_freeze PASSED
  - test_r1_p1_03_unclaimed_higher_revision_and_same_rev_content_conflict_rejected PASSED
  - test_r1_p1_04_corrupt_or_forged_claim_record_stops_recovery_and_claiming[10 cases] PASSED
  - test_r1_p1_04_mismatched_claim_filename_stops_batch_recovery PASSED

============================= 101 passed in 1.92s =============================
```

---

## 5. 真实 GitHub 隔离分支验证证据（零明文凭据暴露）

在已有权限内，仅针对隔离分支 `test/dy-auto-001-03-probe` 的 `11_Tests/sandbox_probes/` 子目录完成实测（`main` 零写入，未删除隔离分支）：

1. **真实传输拒绝内存日志（`P0-02`）**：使用 `GhCliApiTransport` 初始化 `IsolatedClaimManager` 且未传持久 `journal_path` 时，真实抛出 `ClaimJournalError`。
2. **正式返工提交溯源（阻塞保留）**：`7e6d52206f279f5294e95b78615cbfb96d7b2e79` 实测 `signature_verified=false`（`unsigned`）、`remote_authorized=false`。
3. **既有远端领取记录严格 Schema 核验（`P1-04`）**：在 `d11be7080201ad196f4d50a8360ae9c54864fc5a` 上通过 Draft 2020-12 `claim_record_schema.json` + 文件名/仓库/路径绑定恢复 `DY-DEV-904-01@r1`、`DY-DEV-904-02@r1`。
4. **已发布未领取高版本权威拒绝（`P1-03`）**：
   - 种子提交 `153283e4337355175abfaf7b49355f9a3c8a6314` 在 `11_Tests/sandbox_probes/dy_dev_001_04_tasks/` 同时存在未领取的 `DY-DEV-904-03_r1.task.json` 与 `DY-DEV-904-03_r2.task.json`。
   - 未传 `known_latest_revision` 直接尝试领取 `rev 1`：真实返回 `STALE_REVISION_REJECTED`，远端分支 HEAD 保持 `153283e4337355175abfaf7b49355f9a3c8a6314` 未变（`no_remote_write=true`）。
5. **持久化原子日志领取最新版本与重启恢复**：
   - 使用文件型 `ClaimAttemptJournal` 原子领取 `DY-DEV-904-03@r2`：返回 `CLAIMED`，**隔离验证提交 SHA**：`86927271c362cb7e85066b381485a057bb78f1ea`（blob SHA：`159b7f645317828e1b82370b35a7b103daa62019`，`operation_id="op-dy-dev-001-04-r1-claim-r2"`，`execution_triggered=false`，`formal_execution_authorized=false`）。
   - 重启后新建 `IsolatedClaimManager` 重新加载持久日志并执行 `recover_all_claims()`：日志状态为 `CLAIMED`（未决数 `0`），远端严格恢复 3 条记录（`DY-DEV-904-01@r1`、`DY-DEV-904-02@r1`、`DY-DEV-904-03@r2`）。

---

## 6. 强制停止门禁与工程保护核验

- [x] 原有六份作品 Schema V1.0（`00_Project_Management/Protocols/*.schema.json`）零修改。
- [x] 正式远程授权硬拒绝持续生效，四项安全开关默认 `false`，发布硬锁保持生效。
- [x] 全部 101 项模拟/故障注入测试通过，真实隔离分支验证完成，零本机路径与凭据泄露。
- [x] 未开发任何第五阶段内容（无持久化租约/续期/过期接管、无 Python Worker、无自动调度、无智能体唤醒、无真实抖音发布）。
- [x] 已停止研发，等待 ChatGPT 首席运营师独立复审及正式 `DY-DEV-001-05` 指令。
