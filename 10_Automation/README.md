# 10_Automation

抖音 AI 自动化底座核心目录（当前阶段：`DY-DEV-001-02 V1.0` — 任务协议兼容与状态机）。

## 当前已实现模块（仅限 Stage 2 授权范围）

- `core/safety.py`：运行安全开关容器（`production_enabled`、`review_enabled`、`publishing_enabled`、`analytics_enabled` 全部默认 `false`）与 Stage 2 发布硬锁。
- `core/schema_validator.py`：JSON Schema Draft 2020-12 校验器（启用 `FormatChecker`），完整支持原六份作品 Schema V1.0 与新增独立工程任务 Schema（`00_Project_Management/Protocols/engineering-task.schema.json`），强制隔离 `work_id` 与 `task_id`，且显式区分“格式校验通过”与“业务授权”。
- `core/state_machine.py`：规范化状态机、新旧协议只读兼容层、`REJECTED` 拒绝终态保护、返工版本递增与旧审核失效、模拟/正式审核命名空间隔离及默认拒绝发布门禁。
- `COMPATIBILITY.md`：新旧协议兼容与状态机规则说明。
- `requirements.txt`：Python 3.12 隔离环境锁定依赖（仅免费开源依赖 `jsonschema`、`pytest` 及标准校验子依赖）。
- `config.example.json`：安全默认关闭示例配置。
- `tests/`：`test_schema_validator.py` 与 `test_state_machine.py` 单元测试与旧 Schema 回归测试。

## 尚未授权/未实现模块（严禁越界）

以下模块不在 `DY-DEV-001-02` 授权范围内，当前未开发：
- GitHub 通信适配模块
- 持久化租约管理器
- Python Worker 与自动调度器
- 外部事件触发与抖音真实发布接口

## 本地隔离环境运行测试

```bash
# 在项目隔离虚拟环境中安装锁定依赖（Python 3.12）
uv venv --python 3.12 10_Automation/.venv
uv pip install --python 10_Automation/.venv/Scripts/python.exe -r 10_Automation/requirements.txt

# 运行全量单元测试与旧协议回归测试
10_Automation/.venv/Scripts/python.exe -m pytest -c 10_Automation/pytest.ini 10_Automation/tests -v
```
