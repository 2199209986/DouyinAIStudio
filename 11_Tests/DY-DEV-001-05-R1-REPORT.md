# DY-DEV-001-05-R1 V1.0 持久化租约与并发控制安全专项返工报告

## 1. 任务基线与返工范围

- **项目仓库**：`2199209986/DouyinAIStudio`
- **研发分支**：`feat/dy-auto-001`
- **正式返工任务**：`04_Production_Tasks/DY-DEV-001-05-R1-V1.0.md`（任务发布提交：`516ce00ec6c8c095580e09f4a292d63be59ecd6f`）
- **上轮审核基线**：第五阶段提交 `4ad9398b82755a89d0d1986b7711b28e3f6274c0`、隔离验证提交 `3a73c968bc0ff33c172b41fd8ccf4de03b4b8fb7`（结论：`REVISION_REQUIRED`，暂不授权进入第六阶段）
- **阶段红线**：仅对第五阶段隔离租约、受保护产物写入与故障恢复机制进行专项安全返工；保留原六份作品 Schema V1.0、四项安全开关默认 `false`、发布硬锁与正式远程授权硬拒绝；禁止提前开发 ChatGPT/Antigravity 自动调用、Python Worker、自动调度及抖音真实发布。

---

## 2. 四项专项安全修复详情（`P0-01` 至 `P1-04`）

### 2.1 `P0-01`：受保护产物写入持久日志与统一任务级未决冻结

- **修改位置**：`10_Automation/core/claim_manager.py`、`10_Automation/core/lease_manager.py`。
- **核心修复**：
  - **统一任务级未决作用域**：`ClaimAttemptJournal` 将 `claim`、`lease`（创建/续期/释放/接管）与 `artifact`（受保护产物写入）统一映射到 `unified_task_key = "<task_id>@r<revision>"`；`check_and_record_pending()` 与 `has_frozen_attempt()` 在单一锁临界区内跨全部三类操作检查未决意图（`PENDING_BEFORE_SEND` / `UNKNOWN_FROZEN`），彻底消除同任务跨作用域并发绕过冻结。
  - **受保护写入全链路持久化与冻结**：`fenced_isolated_write()` 在发送 GraphQL `createCommitOnBranch` 前强制原子登记 `PendingClaimAttempt(op_scope="artifact", ...)`，完整绑定目标路径、内容 SHA-256、`task_commit_sha`、`epoch`、`fencing_token`、`owner_id`、`expected_branch_sha` 与 `operation_id`。
  - 写后强制回读核验；任何不确定异常（网络超时、网络错误、HTTP 5xx、写后回读失败、冲突后查询失败、同 `operation_id` 证据不足）均自动冻结为 `UNKNOWN_FROZEN` 并持久化至日志，`auto_retry_allowed=False`。
  - 新增 `reconcile_frozen_artifact_write(operation_id)` 支持进程重启后核查受保护产物写入归属。

### 2.2 `P0-02`：租约接管证据安全边界（严格隔离模拟、拒绝真实执行自动接管）

- **修改位置**：`10_Automation/core/claim_manager.py`、`10_Automation/core/lease_manager.py`。
- **核心修复**：
  - 显式声明 `STAGE_5_REAL_EXECUTION_TAKEOVER_HARD_DENY = True`，明确当前仅支持隔离模拟测试接管入口 `takeover_lease_simulated()`；真实跨机执行器停止状态与未决操作无法证明时默认拒绝自动接管。
  - 废止并拒绝原始调用者布尔值/非空字符串（`PriorHolderStatusCheck` 传入 `takeover_lease()` 一律返回 `TAKEOVER_DENIED_UNSAFE` 且 `frozen=True`）。
  - 建立严格 `SimulatedTakeoverEvidence`：强制要求 `evidence_mode == "SIMULATED_ISOLATED_TEST_ONLY"`，绑定 `task_id`、`revision`、`prior_lease_id`、`prior_owner_id`、`prior_epoch`、`fixed_head_oid`、`evidence_source`、`issued_at`、`expires_at` 及一次性防重放标识 `evidence_id`（`^ev-...`）。
  - **一次性证据防重放**：`ClaimAttemptJournal` 在受 `journal_sha256` 校验保护的持久化封包内新增 `consumed_evidence` 映射，在单锁原子登记 `PENDING_BEFORE_SEND` 时一并消费 `evidence_id`；过期、错绑、未来签发或跨重启重放的证据全部拒绝。

### 2.3 `P1-03`：权威任务版本/领取绑定复验与固定任务级产物隔离

- **修改位置**：`10_Automation/core/lease_manager.py`。
- **核心修复**：
  - 新增 `_verify_task_and_claim_binding_at_head(rec, head_sha)`，在 `renew_lease()`、`takeover_lease_simulated()` 与 `fenced_isolated_write()` 的同一 CAS `expected_branch_sha` 上强制复验：
    1. 原 `.claim.json` 仍存在且 `blob_sha`、`task_commit_sha`、`task_blob_sha`、`task_content_sha256`、`task_path` 未发生篡改或漂移；
    2. 权威任务目录中该任务内容未漂移且不存在更高已发布 Revision（否则抛出 `TaskVersionConflictError` 拒绝续期、接管与写入）。
  - **旧版本受控停止与释放**：`release_lease()` 在复验领取记录完整性的前提下，允许已过时 Revision 的租约持有者执行受控停止释放，并自动在 `audit_trail` 末条追加 `[obsolete_revision_superseded_by_r<latest>]` 审计原因。
  - **固定产物目录与按任务键隔离**：`IsolatedLeaseManager` 固化与 `task_directory`/`claim_directory`/`lease_directory` 严格互斥的 `artifact_directory`；每次 `fenced_isolated_write()` 强制要求目标路径位于 `<artifact_directory>/<task_id>__rev<revision>/` 下，拒绝跨任务产物覆盖与越界目录写入。

### 2.4 `P1-04`：并发锁恢复、时钟回拨失败关闭、深度语义历史校验与祖先提交核查

- **修改位置**：`10_Automation/core/claim_manager.py`、`10_Automation/core/lease_manager.py`、`10_Automation/adapters/github_adapter.py`。
- **核心修复**：
  - **残留锁并发安全恢复**：`ClaimAttemptJournal.recover_stale_lock()` 引入独立恢复互斥锁 `<journal>.recovery.lock`，并在隔离重命名（`os.rename` 至 `.lock.dead.<uuid>`）前二次核验原始锁文件内容与 `token` 一致；若并发期间已被新活锁替换，立即抛出 `ClaimJournalLockError` 中止，绝不误删新活锁。
  - **时钟回拨失败关闭**：新增 `ClockRollbackError`，当本机时钟早于租约已记录的 `last_heartbeat_at` 或 `issued_at` 时，`renew_lease`、`release_lease`、`takeover_lease_simulated` 与 `verify_fenced_write_authority` 一律失败关闭，不再静默钳位掩盖时钟异常。
  - **深度语义 `audit_trail` 校验**：`LeaseRecord.from_json_bytes()` 除 Draft 2020-12 Schema 外，额外校验：首条必为 `CREATE`（`epoch=1`）、全部 `operation_id` 唯一、时间戳单调非递减、终态 `RELEASE`/`FREEZE` 后禁止追加、`RENEW`/`RELEASE` 不得变动 `epoch`/`lease_id`/`owner_id`、`TAKEOVER` 必须精确 `+1` 递增 `epoch` 并更换 `lease_id`、`previous_lease_id` 精确匹配 `epoch - 1` 记录、顶层 `status`/`owner_id`/`epoch`/`issued_at`/`last_heartbeat_at` 与历史轨迹完全一致。
  - **有界祖先提交链核查**：`GitHubAdapter.reconcile_unknown_write()` 从 `remote_branch_sha` 沿第一父提交链回溯至 `expected_branch_sha`（上限 `max_ancestor_depth=20`），定位唯一精确独立行 `Operation-Id` 匹配提交 `M`，并在 `ref=M` 核对文件 SHA-256 与父提交，从而在后续出现合法新提交推进 HEAD 后仍能精准归属旧操作，且绝不误认他人提交或超深度历史（无法确认保持 `UNKNOWN`）。

---

## 3. 全量模拟、双进程与故障注入测试输出（128 项全部通过）

完整保留原 113 项覆盖，新增 15 项 `DY-DEV-001-05-R1` 故障注入与负向测试，总计 **128 项全部通过**（零实时外网依赖）：

```text
$ <VENV_PYTHON> -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
============================= test session starts =============================
platform win32 -- Python 3.12.12, pytest-9.2.0, pluggy-1.7.0 -- <VENV_PYTHON>
rootdir: <REPO_ROOT>/10_Automation
configfile: pytest.ini
collecting ... collected 128 items

10_Automation/tests/test_github_adapter.py (34 tests) PASSED
10_Automation/tests/test_schema_validator.py (22 tests) PASSED
10_Automation/tests/test_state_machine.py (17 tests) PASSED
10_Automation/tests/test_task_and_claim_manager.py (28 tests) PASSED
10_Automation/tests/test_lease_manager.py (27 tests: 12 Stage 5 + 15 R1 security & fault injection) PASSED:
  - test_r1_p0_01_artifact_write_timeout_freeze_blocks_all_task_ops_and_reconciles PASSED
  - test_r1_p0_01_artifact_crash_before_send_after_send_and_readback_failure PASSED
  - test_r1_p0_02_takeover_evidence_raw_bool_expired_mismatched_and_replay_rejected PASSED
  - test_r1_p1_03_higher_revision_blocks_renew_takeover_and_write_but_allows_controlled_release PASSED
  - test_r1_p1_03_cross_task_artifact_overwrite_and_claim_mutation_rejected PASSED
  - test_r1_p1_04_concurrent_stale_lock_recovery_never_deletes_new_live_lock PASSED
  - test_r1_p1_04_clock_rollback_rejected_across_all_lease_ops PASSED
  - test_r1_p1_04_semantic_lease_audit_trail_corruption_rejected[7 semantic corruption cases] PASSED
  - test_r1_p1_04_unknown_operation_reconciles_after_subsequent_legitimate_update PASSED

============================= 128 passed in 6.82s =============================
```

---

## 4. 真实 GitHub 隔离分支验证证据（零明文凭据暴露）

在已有权限内，仅针对隔离分支 `test/dy-auto-001-03-probe` 的 `11_Tests/sandbox_probes/` 子目录执行无害验证（`main` 零写入，未扩大权限）：

1. **正式返工提交溯源（阻塞持续保留）**：`516ce00ec6c8c095580e09f4a292d63be59ecd6f` 实测 `signature_verified=false`（`unsigned`）、`remote_authorized=false`。
2. **真实祖先提交链核查（`P1-04`）**：在远端 HEAD 为 `3a73c968bc0ff33c172b41fd8ccf4de03b4b8fb7`（落后 5 个提交）时，调用 `reconcile_unknown_write` 核查历史操作 `op-dy-dev-001-05-lease-create1`，精准匹配回溯提交 `8dffc77fd3abbb132af3531e64ed2af1285d411d`（`outcome="APPLIED_VERIFIED_BY_OP_ID"`，`auto_retry_allowed=false`）。
3. **既有租约语义审计核验**：`DY-DEV-904-03@r2` 顺利通过深度语义 `audit_trail` 恢复验证。
4. **Epoch 1 创建、跨任务拒绝与持久化受保护写入（`P0-01`、`P1-03`）**：
   - 为 `DY-DEV-904-02@r1`（领取提交 `d11be708...`）创建 Epoch 1 租约（`lease-23a0442faf894652`）→ Commit `d8db609706b9b55c82cb248a27873c9f12395551`。
   - 尝试跨任务写入 `.../DY-DEV-904-03__rev2/cross.txt` → 抛出 `TaskNamespaceViolationError`（零远端写入）。
   - 向任务绑定路径 `11_Tests/sandbox_probes/dy_dev_001_05_artifacts/DY-DEV-904-02__rev1/probe_r1.txt` 执行持久化受保护写入 → Commit `d92cac9084b901b452d92735deeb7fbf6410a9c7`（blob `e6fd7d8b89c799db6c1bc4a7c9095a4af1dfb7e7`），持久日志记录 `op_scope="artifact"`、`fencing_token=1`、`state="CLAIMED"`。
5. **接管证据安全边界（`P0-02`）**：
   - 传入原始布尔 `PriorHolderStatusCheck` → 返回 `TAKEOVER_DENIED_UNSAFE`（零远端写入）。
   - 传入绑定一次性证据 `SimulatedTakeoverEvidence(ev-dy-dev-001-05-r1-live01)` → 安全接管 Epoch 2 成功，Commit `6ba6875c21229c57267348cb8e4fa1792353d132`，持久日志确认 `evidence_consumed_in_journal=true`。
6. **高版本发布阻断写入与受控停止释放（`P1-03`）**：
   - 发布 `DY-DEV-904-02_r2.task.json`（Revision 2）→ Commit `46871f00242354f5d21862cf3dc6897f9f4008b4`。
   - 旧 Revision 1 尝试受保护写入 → 抛出 `TaskVersionConflictError`（`superseded by newer published revision 2`），零写入。
   - 执行受控停止释放 → **最新隔离验证提交 SHA**：`0a7d709ba6a20ceb8cfdffb21734d0224342d48f`（`audit_trail` 记录 `Controlled halt & release [obsolete_revision_superseded_by_r2]`），全量恢复校验通过 `["DY-DEV-904-02@r1", "DY-DEV-904-03@r2"]`。

---

## 5. 已知限制与边界声明

1. **模拟接管证据仅限隔离原型**：`SimulatedTakeoverEvidence` 与 `takeover_lease_simulated()` 仅用于第五阶段隔离模拟测试；在建立真实跨机执行器存活证明与集中式未决操作仲裁前，不宣称已实现跨机器安全自动接管。
2. **本地持久日志作用域限制**：`ClaimAttemptJournal` 仅保护单进程重启与同机共享同一 `journal_path` 的进程，不提供跨机器全局未决冻结；跨机冲突防护仍依赖 GitHub 服务端 `expectedHeadOid` 原子 CAS 与已提交记录。
3. **祖先回溯深度上限**：`reconcile_unknown_write` 默认最多回溯 `max_ancestor_depth=20` 个父提交，超出上限无法确认历史时按失败关闭保持 `UNKNOWN`。
4. **正式任务未签名阻塞**：`516ce00ec6c8c095580e09f4a292d63be59ecd6f` 仍为 `unsigned`，正式远程授权硬拒绝继续保留。

---

## 6. 强制停止门禁核验

- [x] 原六份作品 Schema V1.0（`00_Project_Management/Protocols/*.schema.json`）零修改。
- [x] 正式远程授权硬拒绝、四项安全开关全 `false`、发布硬锁全部保留。
- [x] 128 项模拟、双进程及故障注入测试全量通过，真实隔离分支验证完成，零本机绝对路径与凭据泄露。
- [x] 未开发 ChatGPT 自动调用、Antigravity 自动调用、Python Worker、自动调度及抖音真实发布。
- [x] 现已停止研发，等待 ChatGPT 首席运营师独立复审及正式 `DY-DEV-001-06` 指令。
