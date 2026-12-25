# 10_Automation

抖音 AI 自动化底座核心目录（当前已完成阶段：`DY-DEV-001-02-R1` 协议与状态机 + `DY-DEV-001-03` / `DY-DEV-001-03-R1` GitHub 通信安全加固模块）。

## 当前已实现模块（严格限定 Stage 2 & Stage 3 授权范围）

- `core/safety.py`：四项运行安全开关严格布尔校验（默认全部 `false`）与发布硬锁。
- `core/schema_validator.py`：JSON Schema Draft 2020-12 校验器（启用 `FormatChecker`），兼容原六份作品 Schema V1.0 与独立工程任务 Schema。
- `core/state_machine.py`：规范化状态机、只读旧协议兼容层、本地角色权限矩阵、返工版本递增与旧审核失效、模拟/正式审核彻底隔离、阻塞可信上下文恢复及历史快照只读边界。
- `adapters/github_adapter.py`：基于官方 GitHub REST API（`2022-11-28`）、GitHub GraphQL `createCommitOnBranch`（服务端原子 `expectedHeadOid` 并发控制）、Git Trees API（可验证完整目录读取 `list_directory_complete`）与零明文凭据暴露 `GhCliApiTransport` / 可注入 `UrllibHttpTransport` 的受控通信适配器。具备：
  - 严格仓库/分支/路径白名单与 `main` 禁写护栏；
  - 固定 commit 读取、Git blob SHA 校验、`Operation-Id` 嵌入与写后强回读核验；
  - `P1-03` 未知写入仅观测核对（`APPLIED_VERIFIED_BY_OP_ID` / `CONFLICT_OTHER_ACTOR_SAME_CONTENT` / `UNKNOWN_IN_FLIGHT_OR_UNAPPLIED` / `UNKNOWN_OR_DIVERGED`，恒定 `auto_retry_allowed=False`）；
  - `P1-04` 严格分页 `Link rel="next"` 域/路径/版本锚定与目录上限/截断失败关闭（`GitHubIncompleteListingError`）；
  - `P0-02` 来源证据仅输出、禁止关闭签名校验（`require_signature=False` 抛出异常）、Stage 3 远程执行授权恒定默认拒绝（`remote_authorized=False`）。
- `COMPATIBILITY.md`、`requirements.txt`、`config.example.json`、`pytest.ini`。
- `tests/`：`test_schema_validator.py`、`test_state_machine.py`、`test_github_adapter.py`（全量 63 项模拟单测与回归测试，零实时外网依赖）。

## 尚未授权/未实现模块（严禁越界）

以下模块不在 `DY-DEV-001-03-R1` 授权范围内，当前未开发：
- 持久化任务领取租约锁（`lease_manager.py`）
- Python Worker 与任务执行器
- 自动调度器与外部事件唤醒
- 正式任务领取与远程审核授权执行
- 抖音真实发布接口

## 本地隔离环境运行测试

```bash
# 在项目隔离虚拟环境中安装锁定依赖（Python 3.12）
uv venv --python 3.12 10_Automation/.venv
uv pip install --python 10_Automation/.venv/Scripts/python.exe -r 10_Automation/requirements.txt

# 运行全量模拟单元测试与 Stage 2 / Stage 3 回归测试（63 项）
10_Automation/.venv/Scripts/python.exe -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
```
