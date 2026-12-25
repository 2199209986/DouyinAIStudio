# 10_Automation

抖音 AI 自动化底座核心目录（当前已完成阶段：`DY-DEV-001-02-R1` 协议与状态机 + `DY-DEV-001-03-R1` GitHub 通信安全加固 + `DY-DEV-001-04-R1` 隔离任务管理与唯一领取 + `DY-DEV-001-05` 持久化租约与并发控制原型）。

## 当前已实现模块（严格限定 Stage 2–5 隔离研发授权范围）

- `core/safety.py`：四项运行安全开关严格布尔校验（默认全部 `false`）与发布硬锁。
- `core/schema_validator.py`：JSON Schema Draft 2020-12 校验器（启用 `FormatChecker`），兼容原六份作品 Schema V1.0 与独立工程任务 Schema。
- `core/state_machine.py`：规范化状态机、只读旧协议兼容层、本地角色权限矩阵、返工版本递增与旧审核失效、模拟/正式审核彻底隔离、阻塞可信上下文恢复及历史快照只读边界。
- `adapters/github_adapter.py`：基于官方 GitHub REST API（`2022-11-28`）、GitHub GraphQL `createCommitOnBranch`（服务端原子 `expectedHeadOid` 并发控制）、Git Trees API（固定 Commit 完整目录读取 `list_directory_complete`）与零明文凭据暴露 `GhCliApiTransport` 的受控通信适配器。
- `core/task_manager.py`：隔离任务管理器（固定 Commit Git Trees 候选发现、Draft 2020-12 校验、Markdown 只读发现且永不自动授权、绑定同一 CAS 前置条件的权威最新版本核验、正式执行授权硬拒绝）。
- `core/claim_manager.py` 与 `core/claim_record_schema.json`：隔离唯一领取模块及十项前置加固（同锁原子检查并登记 `check_and_record_pending`、崩溃残留锁文件可审计恢复 `recover_stale_lock`、同 `operation_id` 证据不足保持 `UNKNOWN_FROZEN`、固定权威任务/领取目录与分支防跨目录绕过、所有非 mock 传输默认强制持久日志）。
- `core/lease_manager.py` 与 `core/lease_record_schema.json`：Stage 5 独立 Draft 2020-12 租约 Schema、租约状态机（`ACTIVE`/`RELEASED`/`SUPERSEDED`/`FROZEN_UNKNOWN`）与隔离租约管理器（绑定不可变 `claim_commit_sha` 不覆盖原领取历史、心跳续期、保守时钟漂移安全裕度、单调递增隔离令牌 `fencing_token == epoch`、旧持有者受保护写入拒绝、安全接管前原状态与未决操作核查、追加式 `audit_trail` 与重启恢复）。
- `COMPATIBILITY.md`、`requirements.txt`、`config.example.json`、`pytest.ini`。
- `tests/`：`test_schema_validator.py`、`test_state_machine.py`、`test_github_adapter.py`、`test_task_and_claim_manager.py`、`test_lease_manager.py`（全量 113 项模拟、双进程竞争与故障注入测试，零实时外网依赖）。

## 尚未授权/未实现模块（严禁越界）

以下模块不在 `DY-DEV-001-05` 授权范围内，当前未开发：
- 正式自动领取与执行启用
- ChatGPT 自动调用与 Antigravity 自动调用
- Python Worker 与任务执行器
- 自动调度器
- 抖音真实发布接口

## 本地隔离环境运行测试

```bash
# 在项目隔离虚拟环境中安装锁定依赖（Python 3.12）
uv venv --python 3.12 10_Automation/.venv
uv pip install --python 10_Automation/.venv/Scripts/python.exe -r 10_Automation/requirements.txt

# 运行全量模拟单元测试、双进程竞争、回归与故障注入测试（113 项）
10_Automation/.venv/Scripts/python.exe -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
```
