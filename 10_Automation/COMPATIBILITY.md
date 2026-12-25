# 协议兼容与状态机实现说明（DY-DEV-001-02 V1.0）

本文档说明 `10_Automation/core/schema_validator.py` 与 `10_Automation/core/state_machine.py` 对既有六份作品协议（V1.0）与 `DY-COMPATIBILITY-001` / `DY-DEV-001-02` 策划裁定的兼容实现边界。

## 1. 既有六份作品 Schema V1.0 原样保留

以下六份位于 `00_Project_Management/Protocols/` 的作品协议保持零修改，均由 `ProtocolSchemaValidator` 以 **JSON Schema Draft 2020-12 + `FormatChecker`** 严格校验：
- `task.schema.json`
- `delivery.schema.json`
- `review.schema.json`
- `publish.schema.json`
- `publish-result.schema.json`
- `analytics.schema.json`

## 2. 独立工程任务 Schema 与 ID 命名空间隔离

- 新增 `00_Project_Management/Protocols/engineering-task.schema.json`（Draft 2020-12，`additionalProperties: false`）。
- 工程任务使用独立 `task_id`（`^DY-(DEV|INIT|INFRA|OPS|TECH)-[0-9]{3}(-[0-9]{2})?$`，支持 `DY-DEV-001-02`、`DY-INIT-004` 等）与 `task_kind: "engineering"`；`revision` 与 `schema_version` 独立定义；不含任何视频评分字段。
- 作品生产流继续使用 `work_id`（`^DY-WORK-[0-9]{4,}$`）。校验器与状态机严禁将 `work_id` 强行转换为工程 `task_id`，反之亦然。

## 3. 新旧状态与审核结论只读兼容映射

| 旧状态 / 审核结论 | 新规范目标状态 | 兼容层行为与安全限制 |
|---|---|---|
| `READY` | `PENDING` | 仅做只读兼容摄入，`grants_authority = False` |
| `DELIVERED` | `TECH_QA` | 对应“待技术审核”，不跳过技术质检与独立审核 |
| `REVIEWING` | `REVIEW_PENDING` | 等待独立审核结论 |
| `ARCHIVED` | `COMPLETED` | 归档终态映射 |
| `REVISE` | `REVISION_REQUIRED` | 必须递增 `revision` 后才允许返工 |
| `UNKNOWN` | `PUBLISH_UNKNOWN` | 发布结果未知，严禁自动重发或视作成功 |
| `PLANNING` | **拒绝作为可执行状态** | 准备阶段，不得静默映射为 `PENDING` |
| `PUBLISHING` / `PLATFORM_REVIEW` | **拒绝映射为成功** | 发布子流程，不得映射为 `PUBLISHED` |
| 审核 `PASS` | `APPROVED` | 仅翻译结论；不自动授予 `PUBLISH_READY` 或发布权 |
| 审核 `REVISE` | `REVISION_REQUIRED` | 触发返工门禁 |
| 审核 `REJECT` | `REJECTED` | **严格拒绝终态**，禁止任何出边跳转；重新立项需新授权任务 |
| 审核 `BLOCKED` | `BLOCKED` | 阻塞后仅允许恢复至合法前序非批准状态 |
| 未知或含歧义值 | **拒绝** | 抛出 `CompatibilityError` |

## 4. 关键门禁与安全隔离

1. **格式校验 != 业务授权**：`ValidationResult.business_authorized` 恒为 `False`。
2. **返工版本递增与旧审核失效**：`REVISION_REQUIRED -> PRODUCING` 强制要求 `new_revision == revision + 1`，并立即将所有旧版本审核记录移入 `invalidated_reviews`；旧版本审核无法用于新版本。
3. **模拟审核与正式审核严格隔离**：`ReviewNamespace.SIMULATED`（`sim:*`）与 `ReviewNamespace.FORMAL`（`formal:*`）命名空间隔离；模拟审核默认禁止授予 `APPROVED`，且无论任何模式均永不满足正式完成或发布门禁。
4. **本地角色校验边界说明**：状态机禁止执行角色（`Antigravity`）自批，仅允许独立审核角色（`ChatGPT`）提交审核结论；该检查明确标注为**本地状态机逻辑校验**（`remote_identity_verified = False`），不冒充可信远程 GitHub 身份与权限核验。
5. **四项安全开关默认关闭与 Stage 2 发布硬锁**：`production_enabled`、`review_enabled`、`publishing_enabled`、`analytics_enabled` 默认均为 `False`；本阶段所有发布状态转换（含 `APPROVED -> PUBLISH_READY`）全部硬禁用。
