# 10_Automation

抖音 AI 自动化底座核心目录（当前已完成阶段：`DY-DEV-001-02-R1` 协议与状态机 + `DY-DEV-001-03-R1` GitHub 通信安全加固 + `DY-DEV-001-04-R1` 隔离任务管理与唯一领取 + `DY-DEV-001-05-R1` 持久化租约与并发控制 + `DY-DEV-001-06` ChatGPT 自动调用最小可行性验证 + `DY-DEV-001-07` Antigravity 自动调用最小可行性验证）。

## 当前已实现模块（严格限定 Stage 2–7 隔离研发授权范围）

- `core/safety.py`：四项运行安全开关严格布尔校验（默认全部 `false`）与发布硬锁。
- `core/schema_validator.py`：JSON Schema Draft 2020-12 校验器（启用 `FormatChecker`），兼容原六份作品 Schema V1.0 与独立工程任务 Schema。
- `core/state_machine.py`：规范化状态机、只读旧协议兼容层、本地角色权限矩阵、返工版本递增与旧审核失效、模拟/正式审核彻底隔离、阻塞可信上下文恢复及历史快照只读边界。
- `adapters/github_adapter.py`：基于官方 GitHub REST API（`2022-11-28`）、GitHub GraphQL `createCommitOnBranch`（服务端原子 `expectedHeadOid` 并发控制）、Git Trees API（固定 Commit 完整目录读取 `list_directory_complete`）、有界祖先提交链核查（`reconcile_unknown_write`）与零明文凭据暴露 `GhCliApiTransport` 的受控通信适配器。
- `core/task_manager.py`：隔离任务管理器（固定 Commit Git Trees 候选发现、Draft 2020-12 校验、Markdown 只读发现且永不自动授权、绑定同一 CAS 前置条件的权威最新版本核验、正式执行授权硬拒绝）。
- `core/claim_manager.py` 与 `core/claim_record_schema.json`：隔离唯一领取模块与统一原子持久日志。
- `core/lease_manager.py` 与 `core/lease_record_schema.json`：Stage 5-R1 独立 Draft 2020-12 租约 Schema、深度语义历史校验、租约状态机、隔离模拟接管与受保护产物写入安全加固原型。
- `core/review_bridge.py` 与 `core/simulated_review_receipt_schema.json`：Stage 6 最小隔离模拟审核触发桥接与回执校验原型（保留既有安全阻塞，未接入正式执行入口）。
- `core/autodev_probe.py` 与 `examples/antigravity_sidecar_probe.example.json`：Stage 7 最小隔离自动研发探针与原生定时 Automation 配置模板（严格锁定 `test/dy-auto-001-03-probe` 分支与 `11_Tests/sandbox_probes/dy_dev_001_07_autodev/` 目录，具备原子持久日志、显式触发模式防冒充、固定 SHA 权威版本校验、Draft → Ready PR 生命周期且永不合并；未自启后台 Sidecar，未接入 Stage 6 未加固桥接）。
- `COMPATIBILITY.md`、`requirements.txt`、`config.example.json`、`pytest.ini`。
- `tests/`：`test_schema_validator.py`、`test_state_machine.py`、`test_github_adapter.py`、`test_task_and_claim_manager.py`、`test_lease_manager.py`、`test_review_bridge.py`、`test_autodev_probe.py`（全量 150 项离线模拟、双进程竞争、故障注入与回归测试，零实时外网依赖）。

## 尚未授权/未实现模块（严禁越界）

以下模块不在 `DY-DEV-001-07` 授权范围内，当前未开发：
- 正式自动领取与正式远程执行启用
- 真实跨机执行器自动接管
- 完整 Python Worker 与正式自动调度系统
- PR 自动合并与抖音真实发布接口

## 本地隔离环境运行测试

```bash
# 在项目隔离虚拟环境中安装锁定依赖（Python 3.12）
uv venv --python 3.12 10_Automation/.venv
uv pip install --python 10_Automation/.venv/Scripts/python.exe -r 10_Automation/requirements.txt

# 运行全量离线模拟单元测试、双进程竞争、故障注入与回归测试（150 项）
10_Automation/.venv/Scripts/python.exe -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
```
