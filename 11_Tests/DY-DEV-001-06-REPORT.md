# DY-DEV-001-06 V1.0 ChatGPT 自动调用与事件触发最小可行性验证报告

## 1. 任务基线与核心结论摘要

- **项目仓库**：`2199209986/DouyinAIStudio`（公开仓库 `visibility: public`，默认分支 `main`）
- **研发分支**：`feat/dy-auto-001`
- **正式任务文件**：`04_Production_Tasks/DY-DEV-001-06-V1.0.md`（任务发布提交：`e4c419edc29eb32c62770586b45ac9b2c15c99e0`）
- **核心可行性结论（严格区分产品边界，不夸大、不冒充）**：
  1. **外部事件能否直接唤醒当前正在进行的 ChatGPT 网页对话（「ChatGPT 首席运营师」当前会话）并继承其私密上下文、记忆与连接器权限？**
     - **结论：不可行（官方产品架构不支持）。** OpenAI 不提供面向外部 Webhook 的通用端点来唤醒既有 ChatGPT 网页会话或向其注入任意 GitHub `push` 载荷。
  2. **能否通过官方原生程序化接口由 GitHub 交付事件触发「独立审核智能体」输出结构化审核结果？**
     - **结论：技术路线可行，但当前本机零额外费用实测处于 `BLOCKED` 状态。**
     - 已实测核实本机已安装官方 `codex-cli 0.179.0` 且已通过 ChatGPT 订阅登录（`Logged in using ChatGPT`），在剥离 `OPENAI_API_KEY`（确保零付费 API 调用）的情况下可直连 OpenAI 官方后端执行 `codex exec -s read-only --ephemeral --output-schema`，但本次实测命中账户额度上限（`You’ve hit your usage limit... try again at Dec 27th, 2026 9:03 AM`），按失败关闭原则返回 `BLOCKED_BACKEND`，**未写入任何模拟回执，严禁以离线单测冒充真实远程调用成功**。
     - 环境变量中检测到存在 `OPENAI_API_KEY`，但按「不得产生未经授权的 API 费用、不得读取/输出密钥」红线，本阶段**全程未读取其值，亦未发起任何付费 API 调用**。

---

## 2. 官方联网专项研究记录（阅读日期：`2026-12-25`）

严格区分 **ChatGPT 消费/企业网页产品**、**ChatGPT 原生 Scheduled Tasks**、**OpenAI Platform API（Responses API / Agents SDK）**、**OpenAI Codex CLI / GitHub Action** 及 **GitHub 原生事件机制**：

| # | 研究主题 | 官方文档来源 | 核心事实、适用条件与硬限制 |
|---|---|---|---|
| 1 | ChatGPT 原生自动化与外部事件触发 | `https://help.openai.com/`（Scheduled Tasks / Event-triggered tasks & GitHub Connector 文档） | ChatGPT Scheduled Tasks 支持基于内置连接器的事件触发任务（如 GitHub 连接器支持已授权仓库的 Pull Request 活动），但**无通用 Webhook URL**，不能接收任意 `push` 分支或自定义载荷，不能在同一任务中混用定时与事件触发，按套餐限制活跃任务数（Free/Go 3、Plus 5、Business/Edu 10、Pro/Enterprise 15），且后台遇安全审批检查点会暂停等待人工确认。 |
| 2 | OpenAI 官方 API 与 Agents SDK | `https://platform.openai.com/docs/guides/responses`、`https://platform.openai.com/docs/guides/agents-sdk` | **Responses API** 是官方核心代理接口，支持内置工具与 `previous_response_id` 多轮状态管理；**Agents SDK** 提供编排、护栏与追踪。属于**独立 API 智能体**，完全独立于 ChatGPT 网页端，**无法唤醒既有 ChatGPT 对话，也无法继承网页端记忆、订阅额度与网页连接器权限**。 |
| 3 | OpenAI 异步任务与 Webhooks | `https://platform.openai.com/docs/guides/background`、`https://platform.openai.com/docs/guides/webhooks` | Responses API 支持 `background=True` 异步模式（`soonest` 原价、`2h` 7 折、`8h` 6 折）配合官方 **Webhooks**（如 `response.completed`）回调自建服务端，提供 Webhook 签名验证与重试幂等建议。需自建公网 HTTPS 接收端（或结合 GitHub Actions 轮询）并按 API Token 付费。 |
| 4 | Codex CLI 与 SDK / GitHub Action | `https://developers.openai.com/codex/noninteractive`、`https://developers.openai.com/codex/github-action` | 官方 `codex exec` 支持非対话运行、默认 `-s read-only` 沙盒、`--ephemeral`、`--json` 及 `--output-schema <file>` / `-o <file>` 严格结构化 JSON 输出。官方 `openai/codex-action@v1` 封装了安全 Responses 代理与沙盒策略，适合在 GitHub Actions 中作为只读审核器运行。支持 API Key 计费（团队/CI 推荐）或既有 ChatGPT 订阅登录（受订阅额度上限约束）。 |
| 5 | GitHub Webhook 与 GitHub Actions | `https://docs.github.com/en/actions/using-workflows/events-that-trigger-workflows`、`https://docs.github.com/en/billing/managing-billing-for-products/about-billing-for-github-actions` | 原生支持 `push`（按分支/路径过滤）、`pull_request`、`workflow_dispatch`（手动/API）、`repository_dispatch`（外部自定义事件）。速率上限：每仓库每 10 秒 1,500 事件 / 500 队列运行；`GITHUB_TOKEN` 每仓库每小时 1,000 次 API 请求。费用：**公开仓库标准托管 Runner 免费不限量**；私有仓库按月度包含额度计费（Free 约 2,000 Linux 分钟/月，超额约 `$0.006/min`）。 |
| 6 | ChatGPT 连接 GitHub 能力边界 | `https://help.openai.com/`（GitHub Connector） | 严格受限于已授权仓库与工作区角色；仅能在 ChatGPT 产品内按其内置连接器规则读取/响应受支持事件，无法替代版本化的签名回执与严格 CAS 门禁。 |
| 7 | 外部事件唤醒当前 ChatGPT 对话 | 同 1、2、4 | **明确不支持。** 任何官方 API、Codex CLI 或 GitHub Action 均启动独立会话/推理实例，不会把外部推送注入用户当前打开的 ChatGPT 网页聊天窗口。 |
| 8 | 上下文、规范与工具权限继承 | 同 2、4 | **不会自动继承网页会话记忆或订阅插件权限。** 独立审核智能体必须通过版本化仓库文件显式加载上下文（如 `AGENTS.md`、`00_Project_Management/INDEX.md`、固定 Commit Diff 及任务/报告文件）——这反而在工程审计上更可复现、更可追溯。 |
| 9 | 结构化审核输出能力 | `https://platform.openai.com/docs/guides/structured-outputs`、`codex exec --output-schema` | Responses API（`text.format`）与 `codex exec --output-schema` 均原生支持 JSON Schema 约束输出，但**服务端代码仍必须执行本地 Draft 2020-12 二次校验与字段绑定核验**，绝不信任模型原始输出跳过权限边界。 |
| 10 | 认证、费用、速率限制与权限要求 | 同 2、3、4、5 | OpenAI API：需有效 `OPENAI_API_KEY` + 独立 API 账单按 Token 计费（受 RPM/TPM 及 Background 队列限额控制）；Codex ChatGPT 订阅登录：无需额外 API 账单，但受 ChatGPT 订阅用量配额窗口限制（本次实测即触及该配额上限）；GitHub Actions：公开仓库 Runner 免费，仅需最小权限 `contents: read`（若写隔离回执另需受限范围 `contents: write` 或独立机器人凭据）。 |

---

## 3. 本机能力只读核查记录（零密钥输出、零全局安装、零付费）

### 3.1 实际执行命令与脱敏输出

```text
$ foreach ($cmd in @('codex','openai','chatgpt','gh','git','node','npm','npx','python','uv','docker')) { ... }
TOOL_PRESENT:codex=YES
TOOL_PRESENT:openai=NO
TOOL_PRESENT:chatgpt=NO
TOOL_PRESENT:gh=YES
TOOL_PRESENT:git=YES
TOOL_PRESENT:node=YES
TOOL_PRESENT:npm=YES
TOOL_PRESENT:npx=YES
TOOL_PRESENT:python=YES
TOOL_PRESENT:uv=YES
TOOL_PRESENT:docker=YES

$ # 仅探测环境变量是否存在（布尔值，严禁读取或打印任何密钥值）
ENV_PRESENT:OPENAI_API_KEY=True
ENV_PRESENT:OPENAI_ORG_ID=False
ENV_PRESENT:OPENAI_PROJECT_ID=False
ENV_PRESENT:CODEX_API_KEY=False
ENV_PRESENT:GITHUB_TOKEN=False
ENV_PRESENT:GH_TOKEN=False

$ codex --version ; codex login status
codex-cli 0.179.0
Logged in using ChatGPT

$ gh --version
gh version 2.103.3 (2026-10-26)

$ gh api /repos/2199209986/DouyinAIStudio --jq '{full_name, private, visibility, default_branch}'
{"default_branch":"main","full_name":"2199209986/DouyinAIStudio","private":false,"visibility":"public"}

$ gh api /repos/2199209986/DouyinAIStudio/actions/permissions
{"enabled":true,"allowed_actions":"all","sha_pinning_required":false}

$ gh api /repos/2199209986/DouyinAIStudio/actions/workflows
{"total_count":0,"workflows":[]}
```

---

## 4. 最小真实验证结果（隔离分支探针 + 诚实 `BLOCKED` 报告）

### 4.1 正式派发提交溯源（阻塞持续保留）

- 提交 `e4c419edc29eb32c62770586b45ac9b2c15c99e0`：`signature_verified=false`（`unsigned`）、`remote_authorized=false`。

### 4.2 真实隔离交付事件探针与 `codex exec` 实测

- **隔离测试分支**：`test/dy-auto-001-03-probe`（`main` 零写入）
- **合成无害交付事件文件**：`11_Tests/sandbox_probes/dy_dev_001_06_review_probe/events/ev-dy-dev-001-06-probe01.event.json`
- **真实探针 Commit SHA**：`efa2e10d372955e9086c050aabcb831daa88afa7`（blob SHA：`071b4fe189729e4f9d8f1cb189c509b4e79595f0`，SHA-256：`9e1f3c3e5de6aaa40a124bbbc550e610e63e25834217edb658a28ab3f62505ee`）
- **真实官方 CLI 调用命令（脱敏）**：
  - 通过 `CodexCliReviewerBackend` 剥离 `OPENAI_API_KEY` / `CODEX_API_KEY`（确保零付费 API 计费），以只读沙盒执行：
    `codex exec -s read-only --ephemeral --skip-git-repo-check -C <TEMP_DIR> --output-schema <SCHEMA_FILE> -o <OUT_FILE> <SYNTHETIC_PROMPT>`
- **真实运行结果（诚实失败关闭，未伪造回执）**：
  - `outcome`: **`BLOCKED_BACKEND`**
  - `receipt_written`: **`false`**
  - `branch_head_unchanged_fail_closed`: **`true`**（分支 HEAD 严格维持 `efa2e10d372955e9086c050aabcb831daa88afa7`）
  - `formal_execution_authorized`: **`false`**，`formal_publish_authorized`: **`false`**
  - 真实脱敏返回原因：`ERROR: You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 27th, 2026 9:03 AM.`

### 4.3 离线契约测试与 128 项历史回归（共 138 项通过）

> **明确区分**：以下新增 10 项 `test_review_bridge.py` 测试使用本地注入桩验证事件去重、超时失败关闭、限额 `BLOCKED` 失败关闭、伪造回执与权限升级拦截、版本/Commit/SHA-256 失配拦截及停止门禁，**绝不代表真实 ChatGPT/Codex 远端审核已成功跑通**。

```text
$ <VENV_PYTHON> -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -q
........................................................................ [ 52%]
..................................................................       [100%]
138 passed in 6.57s
```

- `test_github_adapter.py`：34 项 PASS（Stage 3/3-R1/4 回归）
- `test_schema_validator.py`：22 项 PASS（Stage 2 回归）
- `test_state_machine.py`：17 项 PASS（Stage 2 回归）
- `test_task_and_claim_manager.py`：28 项 PASS（Stage 4/4-R1 回归）
- `test_lease_manager.py`：27 项 PASS（Stage 5/5-R1 回归）
- `test_review_bridge.py`：10 项 PASS（Stage 6 离线契约与失败关闭测试）

---

## 5. 六条技术路线能力对比矩阵与最小推荐架构

| 路线 | 方案说明 | 实现难度 | 费用模型 | 稳定性 | 上下文继承 | 权限边界 | 安全性 | 无人值守能力 | 综合判定 |
|---|---|---|---|---|---|---|---|---|---|
| **A. ChatGPT 原生自动化触发** | ChatGPT Scheduled Tasks + 内置 GitHub Connector | 低（界面配置） | 含在 Plus/Pro/Team 订阅内，但受活跃任务上限（5–15）与配额限制 | 中（仅限受支持 PR 事件，遇审批暂停） | 仅限该任务独立线程，**无法唤醒当前人工对话** | 绑定用户完整连接器权限，细粒度差 | 中（不可控回执签名与 CAS） | 弱（仅 PR 事件，不支持自定义分支 `push` 载荷） | 不满足精确 Commit/事件审计要求 |
| **B. 官方 OpenAI API 桥接** | GitHub Actions/轻量服务 → Responses API（Structured Outputs + 可选 Background/Webhook） | 中（轻量 Python 脚本） | 按 Token 付费（Background `2h`/`8h` 享 7/6 折），可控预算上限 | 高（标准 HTTPS API + 签名 Webhook） | 无网页记忆；**显式加载仓库版本化规范与固定 Commit Diff**（可复现） | 独立 API Key + 最小 GitHub 只读/隔离写权限 | 高（支持严格 Schema、固定 Commit 与防重放校验） | 强（全自动事件触发） | **生产长期推荐备选**（需明确 API 预算授权） |
| **C. Codex CLI / `openai/codex-action@v1`** | GitHub Actions 或本机调用官方 `codex exec -s read-only --output-schema` | **极低**（官方原生 CLI/Action） | ChatGPT 订阅（免费但受配额窗限制）或 API Key（按量付费） | 高（官方封装沙盒与 Responses 代理） | 无网页记忆；自动在只读工作区读取版本化仓库文件与规范 | `-s read-only` 只读沙盒 + 独立受控回执写入 | 高（官方沙盒 + 独立回执二次 Schema 校验） | 强（结合 GitHub Actions 可无人值守） | **当前最简可行主推**（待配额恢复或 API Key 授权） |
| **D. GitHub 事件触发（Actions）** | `push`（路径过滤）/ `pull_request` / `workflow_dispatch` 触发器 | 低（单个 YAML） | **公开仓库标准 Runner 免费**；私有仓库 2,000 分钟/月起 | 极高（GitHub 原生基础设施） | 固定 `GITHUB_SHA` 与完整仓库检出 | 细粒度 `permissions: contents: read` | 高（自带 OIDC、提交溯源与审计日志） | 强（原生事件驱动） | **必选触发底座**（与 C 或 B 组合） |
| **E. 定时只读检查** | Cron 定时只读扫描未审核交付 | 低 | 公开 Actions 免费或本机零额外费 | 中（有轮询延迟） | 同仓库固定 Commit | 只读扫描 | 高 | 中（分钟级延迟） | 适合作为 Webhook 漏投保底补偿 |
| **F. 人工触发保底方案** | 研发交付后由项目负责人提交 Commit SHA 给 ChatGPT 首席运营师人工审核 | 极低（当前已运行） | 零额外开发费用 | 最高（人工把关） | **唯一完整继承当前 ChatGPT 网页会话上下文与最高决策权** | 最高人工审批权威 | 最高 | 无（需人工介入） | **正式最终裁决与异常兜底必保留** |

### 最小推荐架构（最简单且真实可行）

采用 **「D（GitHub Actions `push`/`workflow_dispatch` 触发） + C（官方 `openai/codex-action@v1` / `codex exec -s read-only --output-schema` 只读独立预审） + F（ChatGPT 首席运营师人工终审保底）」** 两层架构：
1. **自动预审层（只读、非授权）**：Antigravity 推送研发分支后，由 GitHub Actions（公开仓库免费）按固定 Commit SHA 触发官方只读 Codex 审核，严格输出 Draft 2020-12 模拟/预审回执（`formal_execution_authorized=false`、`formal_publish_authorized=false`），由 `IsolatedReviewBridge` 校验事件去重、版本绑定与防伪造后落盘隔离回执目录。
2. **正式授权层（保持门禁）**：在独立审核身份签名机制建立前，自动预审结果**仅作为辅助初审证据**，正式 `PASS` 授权与下阶段任务派发仍由 ChatGPT 首席运营师（路线 F）确认。

---

## 6. 已实现与未实现清单、权限与费用要求

- **本阶段已实现**：
  - 官方文档联网核查（10 项全覆盖）与本机只读能力探测。
  - `10_Automation/core/simulated_review_receipt_schema.json`（Draft 2020-12 严格回执 Schema）。
  - `10_Automation/core/review_bridge.py`（最小隔离触发桥接、`CodexCliReviewerBackend` 默认剥离 API Key 防误付费、事件去重、版本/SHA 校验、失败关闭）。
  - `10_Automation/tests/test_review_bridge.py`（10 项离线契约负向测试；全量 138 项回归通过）。
  - 真实隔离分支合成交付事件探针 `efa2e10d372955e9086c050aabcb831daa88afa7` 及真实 `BLOCKED_BACKEND` 失败关闭取证。
- **本阶段明确未实现（严禁越界）**：
  - 真实端到端远程模型返回模拟回执写入（因 ChatGPT 订阅 Codex 配额触顶处于 `BLOCKED`）。
  - GitHub Actions 线上 Workflow 写入（待负责人批准认证/计费路线后再在后续阶段启用）。
  - Antigravity 自动调用、完整 Python Worker、正式自动调度系统、正式自动授权及抖音真实发布。
- **最小权限与费用要求**：
  - 路线 C（订阅额度）：零额外费用，仅需等待配额窗口重置（`2026-12-27 09:03`）或升级 Pro/增购额度；不适合高频无人值守 CI。
  - 路线 B / C（API Key + GitHub Actions）：需项目负责人明确授权启用 OpenAI API 按量付费（建议为专用审核 Key 设置月度硬消费上限，如 `$5–$10/月`）并配置 GitHub Actions Repository Secret；公开仓库 Actions Runner 免费。

---

## 7. 当前阻塞、既有安全限制重申与下一阶段建议

### 7.1 当前真实阻塞与最小解除条件

1. **Codex ChatGPT 订阅用量配额耗尽阻塞（本次实测 `BLOCKED_BACKEND`）**：
   - 最小解除条件二选一：（a）等待配额于 `2026-12-27 09:03` 重置后重跑同一隔离探针验证真实结构化回执落盘；或（b）项目负责人明确书面授权使用 OpenAI API Key（并设消费硬上限）开展隔离验证。
2. **正式任务与审核提交未签名 / 身份绑定阻塞（持续未解除）**：
   - `e4c419edc29eb32c62770586b45ac9b2c15c99e0` 仍为 `unsigned`；正式远程授权继续硬拒绝。
3. **既有原型边界重申（不弱化任何门禁）**：
   - 128 项既有测试覆盖完整保留（当前 138 项全部通过）；
   - `takeover_lease_simulated` / `takeover_lease` 模拟接管入口仍非真实跨机执行授权；
   - `ClockRollbackError` 本地时钟回拨检测不等于分布式可信全局时间；
   - `ClaimAttemptJournal` 本地持久日志不提供跨机器全局冻结。

### 7.2 推荐的下一阶段研发路线（待 `DY-DEV-001-07` 授权）

1. **方案 1（最小验证闭环）**：在配额重置或负责人批准小额 API 上限后，使用既有 `IsolatedReviewBridge` 完成一次真实官方 `codex exec` / Responses API 的隔离合成任务端到端回执落盘与二次回读验证。
2. **方案 2（身份与签名基础建设）**：并行确立正式任务与审核回执的可信签名/身份绑定规范（如独立 GitHub App / OIDC / GPG/SSH 签名验证），作为解除正式远程授权硬锁的前置条件。

---

## 8. 强制停止门禁核验

- [x] 四项安全开关默认全部 `false`，发布硬锁与正式远程授权硬拒绝全部保留。
- [x] 原六份作品 Schema V1.0（`00_Project_Management/Protocols/*.schema.json`）零修改。
- [x] 128 项历史回归全量保留（总计 138 项通过）；未将离线测试冒充真实 ChatGPT/Codex 远端调用成功。
- [x] 未读取/输出任何密钥、未产生未经授权的 API 费用、未安装全局软件、未扩大权限、未使用非官方逆向/Cookie。
- [x] 未开发 Antigravity 自动调用、完整 Python Worker、正式自动调度或抖音真实发布。
- [x] 现已停止研发，等待 ChatGPT 首席运营师独立审核及正式 `DY-DEV-001-07` 授权。
