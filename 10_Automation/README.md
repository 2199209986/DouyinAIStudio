# 10_Automation

抖音 AI 自动化底座核心目录（当前已完成阶段：`DY-DEV-001-02-R1` 协议与状态机 + `DY-DEV-001-03-R1` GitHub 通信安全加固 + `DY-DEV-001-04` 隔离任务管理与唯一领取原型）。

## 当前已实现模块（严格限定 Stage 2–4 授权范围）

- `core/safety.py`：四项运行安全开关严格布尔校验（默认全部 `false`）与发布硬锁。
- `core/schema_validator.py`：JSON Schema Draft 2020-12 校验器（启用 `FormatChecker`），兼容原六份作品 Schema V1.0 与独立工程任务 Schema。
- `core/state_machine.py`：规范化状态机、只读旧协议兼容层、本地角色权限矩阵、返工版本递增与旧审核失效、模拟/正式审核彻底隔离、阻塞可信上下文恢复及历史快照只读边界。
- `adapters/github_adapter.py`：基于官方 GitHub REST API（`2022-11-28`）、GitHub GraphQL `createCommitOnBranch`（服务端原子 `expectedHeadOid` 并发控制，兼容 `STALE_DATA` 与实时 ref CAS `is at <sha> but expected <sha>` 冲突映射）、Git Trees API（固定 Commit 完整目录读取 `list_directory_complete`）与零明文凭据暴露 `GhCliApiTransport` / 可注入 `UrllibHttpTransport` 的受控通信适配器。具备：
  - 严格仓库/分支/路径白名单与 `main` 禁写护栏；
  - 固定 commit 读取、Git blob SHA 校验、请求前 `PendingWriteIntent` 持久化与精确独立行 `Operation-Id` 匹配（拒绝前缀匹配与重复标记）；
  - `P1-03` 未知写入仅观测核对（`APPLIED_VERIFIED_BY_OP_ID` / `CONFLICT_OTHER_ACTOR_SAME_CONTENT` / `UNKNOWN_IN_FLIGHT_OR_UNAPPLIED` / `UNKNOWN_AMBIGUOUS_OP_ID` / `UNKNOWN_OR_DIVERGED`，恒定 `auto_retry_allowed=False`）；
  - `P1-04` 正式候选扫描统一使用固定 Commit Git Trees API，Contents 分页仅诊断；
  - `P0-02` 来源证据仅输出、禁止关闭签名校验、Stage 3/4 远程执行授权恒定默认拒绝（`remote_authorized=False`）。
- `core/task_manager.py`：隔离任务管理器（固定 Commit Git Trees 候选发现、工程/作品 JSON Draft 2020-12 校验、Markdown 只读发现且永不自动授权、仓库/ID/Revision/Commit/Blob/SHA-256 绑定、`FORMAL` 只读与 `SIMULATED` 独立命名空间隔离、正式执行授权硬拒绝）。
- `core/claim_manager.py`：隔离唯一领取原型（唯一键 `(task_id, revision)`、基于 GraphQL `expectedHeadOid` 的只创建不覆盖原子 CAS 领取、请求前 `ClaimAttemptJournal` 持久化操作标识、双执行器并发冲突重读不覆盖、旧 Revision 拒绝、超时 `UNKNOWN_FROZEN` 冻结与重启后已有领取恢复读取；恒定 `execution_triggered=False`）。
- `COMPATIBILITY.md`、`requirements.txt`、`config.example.json`、`pytest.ini`。
- `tests/`：`test_schema_validator.py`、`test_state_machine.py`、`test_github_adapter.py`、`test_task_and_claim_manager.py`（全量 84 项模拟单测与回归测试，零实时外网依赖）。

## 尚未授权/未实现模块（严禁越界）

以下模块不在 `DY-DEV-001-04` 授权范围内，当前未开发：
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

# 运行全量模拟单元测试与 Stage 2/3/4 回归测试（84 项）
10_Automation/.venv/Scripts/python.exe -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
```
