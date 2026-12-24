# DY-DEV-001 V1.0 智能体自动通信与任务执行底座
P0｜正式工程研发｜发布者 ChatGPT｜执行者 Antigravity｜待领取
目标仓库：2199209986/DouyinAIStudio
## 目标
建立任务创建、自动领取、执行状态回传、成果交付、审核回调及返工闭环。本阶段禁止真实抖音自动发布。
## 工程检查
读取 AGENTS.md、00_Project_Management/INDEX.md、DY-COMPATIBILITY-001.md、现有任务及发布门禁规范、Protocols/、10_Automation/、11_Tests/。复用现有 JSON Schema，检查新旧状态、字段、审核结论兼容性。不得虚构尚未归档的规范。核实工作区、远程、分支、HEAD、未提交修改；禁止破坏性操作。
## 建议结构
在 10_Automation/ 建立 README.md、requirements.txt、config.example.json、main.py；core/{task_manager,state_machine,schema_validator,lease_manager,artifact_manager,security}.py；adapters/{github_adapter,planner_adapter,antigravity_adapter}.py；services/{worker,scheduler,review_service,recovery_service}.py；scripts/{start_worker,stop_worker,health_check}.ps1；tests/。可按实际架构优化，不重复建设。
## 研发要求
1. DEV-01 GitHub：身份验证、任务读取、版本检查、状态提交、交付及审核记录读取、提交冲突检测、网络异常处理。禁止提交凭据。
2. DEV-02 任务：复用现有 Schema，合法性、唯一性、依赖及版本检查；不得覆盖已领取任务。
3. DEV-03 状态机：按最新批准规范及兼容说明实现，旧 READY 经兼容层处理，禁止非法跳转及执行器自行批准。
4. DEV-04 持久租约：唯一领取、身份、心跳、续期、超时、安全恢复、防重复执行；验证双执行器并发。
5. DEV-05 ChatGPT：核实正式接口、程序化提交、自动触发、结构化输出、图片视频音频审核、结果回传、额外授权与费用；普通聊天窗口不得假定可接收 GitHub 事件。缺接口则保留适配器边界并报告阻塞。
6. DEV-06 Antigravity：核实安装版本、正式 CLI 或调用方式、非交互执行、工作区、任务输入、输出、状态查询、异常退出。禁止虚构参数；不支持无人值守则提供可运行替代方案。
7. DEV-07 交付：文件检查、SHA-256、版本、清单、GitHub 状态回传、审核等待；公开仓库禁止未授权公开作品。
8. DEV-08 审核回调：接收记录、可信审核身份、版本及哈希核验、状态转换、返工、旧审核失效。模拟审核不得作为正式发布授权。
9. DEV-09 调度：手动、定时、事件触发、周期检查、心跳、安全停止、重启恢复；Python Worker 优先，Windows 任务计划程序经验证后配置。
10. DEV-10 安全：production_enabled、review_enabled、publishing_enabled、analytics_enabled 默认 false；显式启用对应能力；本任务禁止真实发布、绕过账号验证或平台风控。
## 测试
TEST-001 合法任务；002 非法拒绝；003 重复拒绝；004 双执行器并发；005 异常退出；006 租约过期；007 网络恢复；008 交付缺失；009 哈希变化；010 未授权审核拒绝；011 返工闭环；012 未审核发布拦截；013 模拟审核发布拦截；014 紧急停止；015 重启恢复；016 完整模拟闭环。提供真实测试输出，不得手写 PASS 冒充执行。
## 交付
实际源码、依赖、示例配置、启动停止脚本、Schema 兼容说明、测试代码、真实日志、运行截图或终端证据、ChatGPT 调用验证报告、Antigravity 调用验证报告、阻塞清单、使用说明、真实 Commit SHA。
## 验收与边界
优先最小可运行闭环：合法任务读取、唯一领取、受控测试执行、交付、模拟审核、返工及恢复。分别标注真实调用验证结果；模拟成功不等于真实双智能体通信。不得停留于设计，不得擅自安装高风险工具、扩大权限或购买服务。外部阻塞不影响其余可执行工作。无需真实抖音发布。
建议独立分支 feat/dy-auto-001，提交源码、测试及非敏感证据，交 ChatGPT 专业与技术复审，不得自行宣布最终验收。
