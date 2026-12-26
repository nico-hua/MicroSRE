# MicroSRE 开发进度

## 2026-12-27

- Phase 3.1 搭建独立的 [微服务实验环境](LAB.md)，用 Docker Compose 启动 Gateway、Order 和 Payment，按 `X-Request-ID` 关联各跳 JSON 日志。
- Phase 3.2 用 PostgreSQL 持久化订单，支持查单和按键重放。Redis 原子保留首份支付回执，默认有效期 24 小时。
- Compose 实测 6 个同键并发请求只创建 1 条订单。分别停止 Redis、PostgreSQL 和 Payment 时网关均返回 504，恢复后重放成功。重建容器后原订单和支付号仍可查。
- Agent 432 项和实验服务 80 项离线测试通过，2 项在线测试跳过。Ruff、mypy、依赖和 wheel 检查通过。

## 2026-12-26

- 完成工程初始化和 Phase 1，实现同步 Agent Loop、OpenAI 兼容客户端、Function Calling、模型重试、统计与 [CLI 问答](CLI.md)。拆分配置和命令入口，模型与工具独立控制超时。
- Phase 2.1 至 2.4 统一工具注册与执行，支持定义缓存、按调查判重计数和 `tools.toml` 筛选。三个模拟查询共享数据源，`get_current_time` 提供系统时间。
- Phase 2.5 接入 MCP Streamable HTTP，按只读白名单发现工具，支持本地 JSON Schema 校验、连接复用和结果脱敏。
- Phase 2.6 增加同轮有界并发和按序回填。默认并发上限为 4，同一 MCP 会话按序执行，中断时先回收线程再释放连接。
- 432 项离线测试通过，2 项在线测试跳过，语句覆盖率 99%。Ruff、mypy、依赖检查、wheel 清单及两个 CLI 入口验证通过。
