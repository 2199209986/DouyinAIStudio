# 协议兼容与状态机实现说明（DY-DEV-001-02-R1 V1.0）

本文档说明 `10_Automation/core/safety.py`、`10_Automation/core/schema_validator.py` 与 `10_Automation/core/state_machine.py` 对既有六份作品协议（V1.0）及 `DY-COMPATIBILITY-001` / `DY-DEV-001-02` / `DY-DEV-001-02-R1` 策划裁定的实现边界。

## 1. 既有六份作品 Schema V1.0 原样保留

以下六份位于 `00_Project_Management/Protocols/` 的作品协议保持零修改，均由 `ProtocolSchemaValidator` 以 **JSON Schema Draft 2020-12 + `FormatChecker`** 严格校验：
- `task.schema.json`、`delivery.schema.json`、`review.schema.json`、`publish.schema.json`、`publish-result.schema.json`、`analytics.schema.json`。

## 2. 独立工程任务 Schema 与 ID 命名空间隔离

- 新增 `00_Project_Management/Protocols/engineering-task.schema.json`（Draft 2020-12，`additionalProperties: false`）。
- 工程任务采用独立 `task_id`（`^DY-(DEV|INIT|INFRA|OPS|TECH)-[0-9]{3}(-[0-9]{2})?$`）与 `task_kind: "engineering"`，`revision` 与 `schema_version` 独立定义，不含视频评分字段。
- 作品任务继续采用 `work_id`（`^DY-WORK-[0-9]{4,}$`）；两者命名空间严禁强行互转。

## 3. 安全开关严格布尔校验（P0-01）

- 四项运行安全开关（`production_enabled`、`review_enabled`、`publishing_enabled`、`analytics_enabled`）缺省均为 `False`。
- 严格仅接受原生 JSON/Python 布尔值（`type(v) is bool`）；任何字符串（如 `"false"`、`"true"`、`"0"`）、数字（`0`/`1`）、`null`/`None`、容器及未知开关名均直接拒绝（`SafetyConfigError`）。
- Stage 2 发布硬锁（`STAGE_PUBLISHING_HARD_LOCK = True`）保持不变。

## 4. 模拟审核与正式状态彻底隔离（P0-02）

- `apply_review()` **拒绝全部模拟审核**（含 `PASS`、`REVISE`、`REJECT`、`BLOCKED`），抛出 `SimulatedReviewIsolationError`，对正式状态、审核记录与历史零变更。
- 模拟演练必须走纯只读无副作用接口 `simulate_review_preview()`，返回不可变 `SimulatedReviewPreview`（`formal_state_mutated=False`、`grants_authority=False`、`grants_publish_authority=False`），不污染正式对象任何状态。

## 5. 本地角色权限矩阵（P0-03）

- 所有转换均严格校验 `isinstance(actor_role, ActorRole)` 与 `ROLE_TRANSITION_MATRIX[(from_status, to_status)]`，未知角色或越权角色抛出 `UnauthorizedActorError`：
  - 执行链路（`PENDING→CLAIMED→PRODUCING→TECH_QA→REVIEW_PENDING`、`TECH_QA→REVISION_REQUIRED`、`REVISION_REQUIRED→PRODUCING`）：仅 `Antigravity`（`EXECUTOR`）；
  - 工程任务批准完结（`APPROVED→COMPLETED`）、解除阻塞（`BLOCKED→*`）、失败后返工授权（`FAILED→REVISION_REQUIRED`）、取消（`*→CANCELLED`）、`REVIEW_PENDING/APPROVED→BLOCKED`：仅 `ChatGPT`（`OPERATIONS_REVIEWER`）或 `ProjectOwner`；
  - 独立审核结论（`apply_review`）：仅 `ChatGPT`（`OPERATIONS_REVIEWER`），执行器禁止自批。
- 明确边界：上述检查为**本地状态机逻辑权限矩阵**（`remote_identity_verified=False`），不冒充可信远程 GitHub 身份与仓库权限核验。

## 6. 阻塞状态安全恢复与批准后阻塞路径（P1-04）

- 缺少可信 `BlockContext`（`block_context is None` 或 `trusted=False`）时，任何解除阻塞恢复默认拒绝（仅允许运营/负责人取消）。
- 常规前序状态进入 `BLOCKED` 后，仅可由运营/负责人恢复至对应的可信前序状态。
- **`APPROVED → BLOCKED` 安全返工路径**：批准后若因合规/风险阻塞，严禁直接恢复至 `APPROVED` 或 `PUBLISHED`；唯一合法非取消恢复路径为 **`BLOCKED → REVISION_REQUIRED`**，同时立即失效当前版本的已通过审核记录，强制执行 `revision + 1` 返工与新一轮独立正式审核。

## 7. 历史状态只读导入、受控恢复与执行授权边界（P1-05）

- **新建可执行任务（`InstanceMode.LIVE_EXECUTABLE`）**：直接构造 `TaskStateMachine(...)` 仅允许从 `PENDING`（或旧 `READY → PENDING`）起步；直接传入 `APPROVED`/`BLOCKED`/`DELIVERED` 等任意中间态或终态即抛出 `UnauthorizedStateConstructionError`。
- **历史状态只读导入（`InstanceMode.READ_ONLY_IMPORT`）**：通过 `TaskStateMachine.from_historical_snapshot(...)` 读取任意历史或兼容状态，禁止一切状态推进、审核写入与发布请求（抛 `ReadOnlySnapshotError`）。
- **受控恢复执行（`InstanceMode.RECOVERED_AUTHORIZED`）**：必须显式调用 `TaskStateMachine.restore_for_execution(..., recovery_authorized_by=...)`，仅允许 `ChatGPT`/`ProjectOwner` 授权恢复非终态且非发布态任务；恢复为 `APPROVED` 时若未提供对应当前版本的正式 `PASS` 审核记录，仍不具备有效正式批准资格（本阶段不实现远程身份认证）。
