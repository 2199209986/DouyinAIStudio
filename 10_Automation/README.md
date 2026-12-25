# 10_Automation

抖音 AI 自动化底座核心目录（当前已完成阶段：`DY-DEV-001-02-R1` 协议与状态机 + `DY-DEV-001-03-R1` GitHub 通信安全加固 + `DY-DEV-001-04-R1` 隔离任务管理与唯一领取安全加固原型）。

## 当前已实现模块（严格限定 Stage 2–4 授权范围）

- `core/safety.py`：四项运行安全开关严格布尔校验（默认全部 `false`）与发布硬锁。
- `core/schema_validator.py`：JSON Schema Draft 2020-12 校验器（启用 `FormatChecker`），兼容原六份作品 Schema V1.0 与独立工程任务 Schema。
- `core/state_machine.py`：规范化状态机、只读旧协议兼容层、本地角色权限矩阵、返工版本递增与旧审核失效、模拟/正式审核彻底隔离、阻塞可信上下文恢复及历史快照只读边界。
- `adapters/github_adapter.py`：基于官方 GitHub REST API（`2022-11-28`）、GitHub GraphQL `createCommitOnBranch`（服务端原子 `expectedHeadOid` 并发控制，兼容 `STALE_DATA` 与实时 ref CAS `is at <sha> but expected <sha>` 冲突映射）、Git Trees API（固定 Commit 完整目录读取 `list_directory_complete`）与零明文凭据暴露 `GhCliApiTransport` / 可注入 `UrllibHttpTransport` 的受控通信适配器。
- `core/task_manager.py`：隔离任务管理器（固定 Commit Git Trees 候选发现、工程/作品 JSON Draft 2020-12 校验、Markdown 只读发现且永不自动授权、仓库/ID/Revision/Commit/Blob/SHA-256 绑定、`FORMAL` 只读与 `SIMULATED` 独立命名空间隔离、绑定同一 CAS 前置条件的权威最新版本核验 `verify_authoritative_task_version`、正式执行授权硬拒绝）。
- `core/claim_manager.py` 与 `core/claim_record_schema.json`：隔离唯一领取安全加固原型：
  - `P0-01` 领取入口强制重新加载固定版本任务并校验路径/命名空间/Schema/状态/ID/Revision/哈希/资格，彻底移除 `verify_task_snapshot` 绕过参数；
  - `P0-02` 真实远程传输强制使用原子持久化、带锁与 SHA-256 校验的 `ClaimAttemptJournal`，禁止 `operation_id` 覆写历史，所有未决意图（`PENDING_BEFORE_SEND` / `UNKNOWN_FROZEN`）与不确定异常（超时、网络、5xx、回读失败、冲突后查询失败）默认冻结；
  - `P1-03` 绑定同一 `expectedHeadOid` 权威任务目录检查，拒绝已发布但未领取高版本下的旧版本领取，拒绝同键异内容冲突；
  - `P1-04` 领取记录严格按 Draft 2020-12 `claim_record_schema.json` + `FormatChecker` 及仓库/路径/文件名绑定校验，批量恢复遇损坏记录失败关闭。
- `COMPATIBILITY.md`、`requirements.txt`、`config.example.json`、`pytest.ini`。
- `tests/`：`test_schema_validator.py`、`test_state_machine.py`、`test_github_adapter.py`、`test_task_and_claim_manager.py`（全量 101 项模拟单测、回归与故障注入测试，零实时外网依赖）。

## 尚未授权/未实现模块（严禁越界）

以下模块不在 `DY-DEV-001-04-R1` 授权范围内，当前未开发：
- 正式自动领取与执行启用
- 持久化租约续期与租约过期接管
- Python Worker 与任务执行器
- 自动调度器与 GPT/Antigravity 自动唤醒
- 抖音真实发布接口

## 本地隔离环境运行测试

```bash
# 在项目隔离虚拟环境中安装锁定依赖（Python 3.12）
uv venv --python 3.12 10_Automation/.venv
uv pip install --python 10_Automation/.venv/Scripts/python.exe -r 10_Automation/requirements.txt

# 运行全量模拟单元测试、回归与故障注入测试（101 项）
10_Automation/.venv/Scripts/python.exe -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
```
