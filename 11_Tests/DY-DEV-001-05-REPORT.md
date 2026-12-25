# DY-DEV-001-05 V1.0 持久化租约与并发控制系统（隔离研发）报告

## 1. 任务基线与研发边界

- **项目仓库**：`2199209986/DouyinAIStudio`
- **研发分支**：`feat/dy-auto-001`
- **正式任务文件**：`04_Production_Tasks/DY-DEV-001-05-V1.0.md`（任务发布提交：`1fc69839ea58ba846341d9f6f50af3079a02be2e`）
- **上阶段复审基线**：`DY-DEV-001-04-R1` 提交 `4135f47bd2123f474e01d69ddc3d2aa817268aa4`、隔离验证提交 `86927271c362cb7e85066b381485a057bb78f1ea`（限定第四阶段隔离原型 PASS，授权进入第五阶段隔离研发）
- **阶段红线**：仅在隔离分支与测试目录实现十项前置加固、独立租约 Schema、租约状态机及隔离租约管理器原型；保留原六份作品 Schema V1.0、四项安全开关默认 `false`、发布硬锁与正式远程授权硬拒绝；严禁开发 ChatGPT/Antigravity 自动调用、Python Worker、自动调度及抖音真实发布。

---

## 2. 联网研究记录（与实际测试结果严格区分）

以下资料仅作为分布式并发控制架构设计依据，**不冒充本项目的实际运行测试结果**：

1. **Martin Kleppmann — *How to do distributed locking*（Fencing Token 与时钟偏差分析）**：
   - 仅依赖租约 TTL 无法在正确性敏感场景防止「僵尸持有者（Zombie Client）」：若原持有者发生 GC STW 暂停、进程挂起或网络分区，租约过期后新持有者接管；原持有者恢复后若直接写入存储，仍会覆盖新持有者数据。
   - **Fencing Token（单调递增隔离令牌）**：协调层每次颁发/接管租约时单调递增整型令牌（如 `epoch = 1 -> 2 -> 3`），受保护存储/写入边界核验请求携带的令牌不得低于当前最高令牌，从而彻底拒绝旧持有者写入。
   - **时钟漂移与单调时钟局限**：NTP 校时可导致墙钟回拨或跳变；即使单机使用单调时钟，不同机器间的时钟速率仍会漂移，因此不能仅凭本地时间或心跳缺失断言旧持有者已停止工作，必须叠加时钟偏差安全裕度与执行状态核查。
2. **GitHub GraphQL `createCommitOnBranch`（`expectedHeadOid`）作为隔离共享协调层的适用条件与限制**：
   - 端点：`POST https://api.github.com/graphql`（REST 版本基线 `X-GitHub-Api-Version: 2022-11-28`）。
   - 服务端对分支 HEAD 执行单提交原子 CAS（顺序过期返回 `STALE_DATA`，毫秒级同刻碰撞返回 `is at <new> but expected <old>`），可作为隔离原型共享协调源。
   - **技术限制**：GraphQL Mutation 存在主/次级速率限制（单次 Mutation 计 5 点，官方建议写间隔 ≥ 1 秒、避免高频盲目并发重试）；仅适合低频任务协调与原型验证，不提供跨机内存态冻结或严格 Exactly-Once 副作用执行保证。

---

## 3. 十项强制前置安全加固清单（`10_Automation/core/claim_manager.py`）

在将领取模块接入租约管理器前，已逐项完成全部十项前置加固：

1. **单锁原子检查与登记**：新增 `ClaimAttemptJournal.check_and_record_pending(attempt, enforce_unfrozen_key=True)`，在同一个锁临界区内完成磁盘重载、重复 `operation_id` 检查、同 `claim_key` 未决状态检查（`PENDING_BEFORE_SEND` / `UNKNOWN_FROZEN`）与原子落盘，彻底消除 `has_frozen_attempt` 与 `record_new` 之间的竞争窗口。
2. **防止异 `operation_id` 绕过冻结**：按 `claim_key` 维度跨所有 `operation_id` 实施冻结拦截，双进程使用不同 `operation_id` 竞争同一 `claim_key` 时仅首个成功，第二个立即抛出 `ClaimFrozenError`。
3. **真实双进程共享日志竞争测试**：在 `test_lease_manager.py::test_pre_01_dual_process_shared_journal_race_blocks_different_op_ids` 中启动两个真实 OS Python 子进程并发写同一 `journal_path`，实测仅一个进程成功登记，另一个被原子阻塞。
4. **崩溃残留锁文件安全阻塞与可审计恢复**：锁文件写入 `pid`、`hostname`、`acquired_at`、`token` JSON 元数据；锁超时抛出 `ClaimJournalLockError` 拒绝盲删；新增 `recover_stale_lock(force_reason=..., allow_corrupt_lock=False)`，严格拒绝存活 PID、异主机锁或无审计理由删除，仅在确认本机 PID 已死亡后先向 `<journal>.lock_recovery.log` 写入持久化审计记录再移除死锁文件。
5. **严禁盲目删除锁文件**：`_locked()` 释放锁前亦校验 `lock_token` 归属，绝不误删他者持有的锁文件。
6. **同 `operation_id` 归属证据不足保持 `UNKNOWN`**：修复 `claim_task()` 冲突后重读路径——当远端记录包含相同 `operation_id` 但 `reconcile_unknown_write` 未达 `APPLIED_VERIFIED_BY_OP_ID` 时，强制冻结为 `UNKNOWN_FROZEN`（绝不误判为 `LOST_RACE`）。
7. **固定权威任务目录、领取目录与协调分支**：`IsolatedClaimManager` 与 `IsolatedLeaseManager` 在构造期即固化权威 `task_directory`、唯一 `claim_directory`、唯一 `lease_directory`（三者严格互斥且禁止重叠）与协调分支，彻底取消从候选路径动态推导任务目录。
8. **防跨目录重复领取与恢复绑定校验**：入口重验与 `get_existing_claim()` / `recover_all_claims()` 均强制断言 `task_path` 位于固定 `task_directory` 下，拦截跨子目录绕过。
9. **非 mock 传输默认强制持久日志**：改为默认 `must_be_durable = not bool(getattr(transport, "is_in_memory_test_mock", False) is True)`，不再仅识别 `GhCliApiTransport` 与 `UrllibHttpTransport` 两个具体类；任何自定义真实传输均自动强制要求持久文件日志。
10. **明确本地日志能力边界**：代码与报告均明确声明本地文件日志仅覆盖单进程重启及同机共享同一 `journal_path` 的进程，**不具备跨机器全局冻结能力**。

---

## 4. 第五阶段租约系统实现（`lease_record_schema.json` + `lease_manager.py`）

- **独立严格 Schema**：`10_Automation/core/lease_record_schema.json`（Draft 2020-12 + `FormatChecker` + `additionalProperties: false`），强制绑定全部字段：`repo`、`task_id`、`task_kind`、`revision`、`task_path`、`task_commit_sha`、`task_blob_sha`、`task_content_sha256`、`claim_commit_sha`、`claim_blob_sha`、`owner_id`、`lease_id`、`epoch`、`fencing_token`（恒等于 `epoch`）、`status`、`issued_at`、`last_heartbeat_at`、`expires_at`、`heartbeat_interval_seconds`、`lease_ttl_seconds`、`operation_id`、`previous_lease_id`、`previous_epoch`、`audit_trail`、`formal_execution_authorized=false`。
- **租约状态机与隔离令牌**：
  - 状态集：`ACTIVE`、`RELEASED`（终态，拒绝重复释放）、`SUPERSEDED`、`FROZEN_UNKNOWN`。
  - 全部创建、续期、释放、接管均通过 GraphQL `createCommitOnBranch(expectedHeadOid=...)` 与 `expected_file_sha` 执行原子 CAS，同时严禁修改原有 `.claim.json` 领取历史。
  - **单调递增 Fencing Token**：每次安全接管严格递增 `epoch = prior_epoch + 1`、`fencing_token = epoch`；`verify_fenced_write_authority()` 与 `fenced_isolated_write()` 拒绝任何旧令牌（`StaleFencingTokenError`）或非持有者（`LeaseOwnershipError`）写入。
  - **候选隔离测试参数（非生产承诺）**：心跳间隔 `60s`、租约有效期 `300s`、保守时钟偏差安全裕度 `30s`，支持注入可控模拟时钟验证边界与时钟回拨单调性。
  - **保守接管门禁**：不仅要求超过 `expires_at + clock_skew_margin`，还必须提供显式 `PriorHolderStatusCheck`（确认原执行已停止且无未决操作）且本地持久日志无未决意图，否则返回 `TAKEOVER_DENIED_UNSAFE`（`frozen=True`）等待人工核查。

---

## 5. 全量模拟、双进程与故障注入测试输出（113 项全部通过）

完整保留原 101 项测试覆盖，新增 12 组第五阶段前置加固与租约并发控制测试（含真实双 OS 进程共享日志竞争），总计 **113 项全部通过**（零实时外网依赖）：

```text
$ <VENV_PYTHON> -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
============================= test session starts =============================
platform win32 -- Python 3.12.12, pytest-9.2.0, pluggy-1.7.0 -- <VENV_PYTHON>
rootdir: <REPO_ROOT>/10_Automation
configfile: pytest.ini
collecting ... collected 113 items

10_Automation/tests/test_github_adapter.py (34 tests) PASSED
10_Automation/tests/test_schema_validator.py (22 tests) PASSED
10_Automation/tests/test_state_machine.py (17 tests) PASSED
10_Automation/tests/test_task_and_claim_manager.py (28 tests) PASSED
10_Automation/tests/test_lease_manager.py (12 tests) PASSED:
  - test_pre_01_dual_process_shared_journal_race_blocks_different_op_ids PASSED
  - test_pre_02_crashed_lockfile_blocks_blind_delete_and_recovers_auditably PASSED
  - test_pre_03_same_op_id_unproven_stays_unknown_not_lost_race PASSED
  - test_pre_04_cross_directory_bypass_and_arbitrary_transport_durable_journal PASSED
  - test_lease_01_create_renew_release_preserves_claim_history PASSED
  - test_lease_02_renewal_cas_conflict_no_overwrite PASSED
  - test_lease_03_expiry_boundary_and_clock_drift_safety_margin PASSED
  - test_lease_04_unsafe_takeover_denied_without_prior_status_or_with_unresolved_ops PASSED
  - test_lease_05_safe_takeover_monotonic_token_and_zombie_holder_rejected PASSED
  - test_lease_06_unknown_commit_freeze_restart_and_reconcile PASSED
  - test_lease_07_corrupt_lease_record_fail_closed_and_restart_recovery PASSED
  - test_lease_08_stage5_stop_gate_invariants PASSED

============================= 113 passed in 4.35s =============================
```

---

## 6. 真实 GitHub 隔离分支租约 CAS 全链路验证证据

在已有权限内，仅针对隔离分支 `test/dy-auto-001-03-probe` 的 `11_Tests/sandbox_probes/` 子目录完成无害模拟全链路验证（使用持久文件日志 + 零明文凭据 `GhCliApiTransport`，`main` 零写入，未调用任何真实研发执行器）：

- **正式派发提交溯源（阻塞持续保留）**：`1fc69839ea58ba846341d9f6f50af3079a02be2e` → `signature_verified=false`（`unsigned`）、`remote_authorized=false`。
- **锚定既有领取记录**：`DY-DEV-904-03@r2`（原领取提交 `86927271c362cb7e85066b381485a057bb78f1ea`，blob SHA `159b7f645317828e1b82370b35a7b103daa62019`）。
- **真实隔离分支 CAS 提交链（`test/dy-auto-001-03-probe`）**：
  1. **CREATE Epoch 1**（`lease-932e53aaabbc4927`，`fencing_token=1`，`executor-r1-live`）→ Commit `8dffc77fd3abbb132af3531e64ed2af1285d411d`（blob `2849e622f81b08e836955f7f464bc62b25d1626e`）。
  2. **RENEW Epoch 1**（模拟推进 `+60s` 心跳，`expires_at=2026-12-25T05:06:00Z`）→ Commit `0e75664f65b867ce56ba4f05a615bc7ed9aa4226`。
  3. **UNSAFE TAKEOVER DENIED**（模拟推进 `+360s` 但缺少原执行停止/无未决证据）→ 返回 `TAKEOVER_DENIED_UNSAFE`（`frozen=true`，零远端写入）。
  4. **SAFE TAKEOVER Epoch 1 → 2**（提供确认证据，单调递增 `fencing_token=2`，`executor-r2-takeover`）→ Commit `a70215a0e6680b265970fcf0762252054e79850c`。
  5. **STALE FENCING TOKEN REJECTED**（旧持有者 `executor-r1-live` 持旧令牌 `fencing_token=1` 尝试受保护写入）→ 实测抛出 `StaleFencingTokenError`，零远端写入。
  6. **FENCED ISOLATED WRITE Epoch 2**（新持有者持 `fencing_token=2` 写入无害沙盒探针文件 `11_Tests/sandbox_probes/dy_dev_001_05_artifacts/dy_dev_904_03_rev2_probe.txt`）→ Commit `34113e25131cfd0f3d4abab8fa9aa77985e7550f`（`execution_triggered=false`）。
  7. **SAFE RELEASE Epoch 2**（`status="RELEASED"`，完整 4 条追加审计记录 `CREATE -> RENEW -> TAKEOVER -> RELEASE`）→ **最新隔离验证提交 SHA**：`3a73c968bc0ff33c172b41fd8ccf4de03b4b8fb7`（blob `f6aa400122082e2b58ddaa9b9f731db870ad1080`）。
  8. **重启恢复与原领取历史无损核验**：全新 `IsolatedLeaseManager` 经 Draft 2020-12 严格恢复该释放态 Epoch-2 租约（4 条审计记录完整），且原领取文件 `DY-DEV-904-03__rev2.claim.json` 的 blob SHA 依然精确等于 `159b7f645317828e1b82370b35a7b103daa62019`（未被覆盖）。

---

## 7. 已知限制与不夸大边界声明

1. **不宣称严格 Exactly-Once 执行**：Fencing Token 可在受保护写入边界拦截旧持有者的延迟写入，但无法消除外部不可撤回副作用（如外部 API 调用本身）的至少一次语义。
2. **不宣称跨机器全局冻结**：本地持久文件日志（`ClaimAttemptJournal`）仅对单进程重启及同机共享同一 `journal_path` 的进程提供未决意图冻结；跨机器协调依赖 GitHub 服务端 `expectedHeadOid` CAS 与已提交远端租约记录。
3. **测试时间参数非生产承诺**：`60s` 心跳、`300s` TTL、`30s` 时钟偏差安全裕度仅为隔离测试候选参数，后续接入真实执行器前须结合实测延迟与 GitHub GraphQL 速率限制重新标定。
4. **正式任务未签名阻塞未解除**：`1fc69839ea58ba846341d9f6f50af3079a02be2e` 仍为 `unsigned`，正式远程授权硬锁持续生效。

---

## 8. 强制停止门禁核验

- [x] 原六份作品 Schema V1.0（`00_Project_Management/Protocols/*.schema.json`）零修改。
- [x] 正式远程授权硬拒绝、四项安全开关全 `false`、发布硬锁全部保留。
- [x] 113 项模拟/双进程/故障注入测试全量通过，真实隔离分支 8 步 CAS 验证通过，零本机绝对路径与凭据泄露。
- [x] 未开发 ChatGPT 自动调用、Antigravity 自动调用、Python Worker、自动调度及真实抖音发布。
- [x] 现已停止研发，等待 ChatGPT 首席运营师独立审核及正式 `DY-DEV-001-06` 指令。
