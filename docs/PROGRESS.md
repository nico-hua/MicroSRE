# MicroSRE 开发进度

## 2026-12-26

- 完成工程初始化和 Phase 1.1 至 1.3，实现消息模型、同步 Agent Loop、OpenAI 兼容客户端及 Function Calling。
- Phase 1.4 和 1.5 加入 `ask`、模拟故障查询、执行统计、重复调用检测和模型重试。
- Phase 1.6 将 `microsre/` 移至仓库根目录，拆分 CLI 和配置模块。调查只限制轮数，模型请求与各工具独立控制超时。
- 验证 wheel 安装后的模块和控制台入口，补充 [CLI 使用指南](CLI.md)。
- Phase 2.1 至 2.3 实现工具注册、定义缓存、按调查判重和计数，三个模拟工具共享数据源。
- Phase 2.4 将工具注册、校验、判重和执行集中到 `registry.py`。`ask` 和 `tools list` 按 `tools.toml` 自动加载工具。新增 `get_current_time`，区分系统时间和模拟采样时间。
- 四个内置工具显式继承 `Tool` 并各自实现抽象方法 `execute()`。测试仍支持注入 `FakeTool`。
- 303 项离线测试通过，2 项在线测试跳过，语句覆盖率 99%。Ruff、mypy、依赖检查、wheel 清单及两个 CLI 入口验证通过。
