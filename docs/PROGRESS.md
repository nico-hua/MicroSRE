# MicroSRE 开发进度

## 2026-12-27

- Phase 3.1 用 Compose 搭建[微服务实验环境](LAB.md)，按 `X-Request-ID` 关联 Gateway、Order 和 Payment 日志。
- Phase 3.2 接入 PostgreSQL 订单存储和 Redis 支付幂等。实测 6 个同键并发请求只创建 1 笔订单，重建容器后仍可查。验证了三项下游依赖的故障传播与恢复。
- Phase 3.3 新增[本机流量工具](LAB.md#本机流量工具)，支持限速、并发控制和分接口统计。60 秒故障演练中 77 次结账返回 504，61 次查单均成功。
- Phase 3.4 接入 [Prometheus](LAB.md#prometheus-监控)，每 5 秒抓取三项服务的请求量、耗时、在途数和直接依赖错误。
- 5 RPS 实测正常、Redis 停机、恢复三个 30 秒窗口。结账 5xx 比例为 0% → 100% → 0%，Redis 错误频率为 0 → 3.84 → 0 次/秒。查单正常，三个目标的 `up` 均为 1。
- Agent 432 项和实验环境 121 项离线测试通过，2 项在线测试跳过。Ruff、mypy、依赖和 wheel 检查通过。

## 2026-12-26

- 完成工程初始化和 Phase 1，实现同步 Agent Loop、OpenAI 兼容客户端、Function Calling、模型重试、统计与 [CLI 问答](CLI.md)。拆分配置和命令入口，模型与工具独立控制超时。
- Phase 2.1 至 2.4 统一工具注册与执行，支持定义缓存、按调查判重计数和 `tools.toml` 筛选。三个模拟查询共享数据源，`get_current_time` 提供系统时间。
- Phase 2.5 接入 MCP Streamable HTTP，按只读白名单发现工具，支持本地 JSON Schema 校验、连接复用和结果脱敏。
- Phase 2.6 增加同轮有界并发和按序回填。默认并发上限为 4，同一 MCP 会话按序执行，中断时先回收线程再释放连接。
- 432 项离线测试通过，2 项在线测试跳过，语句覆盖率 99%。Ruff、mypy、依赖检查、wheel 清单及两个 CLI 入口验证通过。
