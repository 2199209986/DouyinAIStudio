# DY-PUBLISH-GATE-001 V1.0
设计规范，未实装。默认拒绝发布。
1. 验证所有协议 JSON Schema、任务 ID 与 revision 一致。
2. 从可信审核提交读取 ChatGPT 独立审核记录，核验真实审核来源及仓库权限；不能仅信 reviewer 字符串。PASS 必须 score>=90 且所有 checks=true。
3. 读取审核绑定的 delivery_commit 和实际文件，重新计算视频、封面、发布计划 SHA256；任何变化均退回审核。
4. 核实实际账号、发布内容、时间及用户授权范围，核实官方应用权限和授权未撤销，符合平台用户感知要求。凭证仅从服务端密钥存储读取。
5. 版权、备案、AI标识、平台规则无法核验则 BLOCKED。
6. 对账号+作品+版本建立持久唯一发布记录及并发锁；超时或结果未知先查询平台，不盲目重发。禁止绕过审核或验证码。
7. 仅官方接口执行；记录请求结果、作品ID、平台审核状态。只有核实公开上线才标记 PUBLISHED。
8. 任意条件缺失、状态冲突、授权撤销、人工停止均拒绝发布。日志脱敏。
状态转换：PLANNING→READY→PRODUCING→DELIVERED→REVIEWING→APPROVED→PUBLISHING→PLATFORM_REVIEW→PUBLISHED→ANALYZING→ARCHIVED。REVIEWING 可转 REVISE/REJECT/BLOCKED；REVISE 回 PRODUCING 并递增版本；BLOCKED 仅解决阻塞后恢复合法前序状态。UNKNOWN 发布结果必须先核对平台。禁止跳转 APPROVED 或 PUBLISHED。
验收：正向授权发布；缺审核、低分、任一检查失败、伪造审核、文件篡改、授权撤销、权限缺失、重复并发、网络超时、平台拒审、人工停止均测试。真实发布测试须负责人授权。