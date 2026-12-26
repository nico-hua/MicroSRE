# MicroSRE 开发进度

## 2026-12-26

- 完成工程初始化和 Phase 1.1 至 1.3，实现消息模型、同步 Agent Loop、OpenAI 兼容客户端及 Function Calling。
- Phase 1.4 和 1.5 加入 `ask`、`--demo`、执行统计、重复调用检测和模型重试。
- Phase 1.6 将 `microsre/` 移至仓库根目录，拆分 CLI 和配置模块。调查只限制轮数，模型请求与各工具独立控制超时。
- 验证 wheel 安装后的模块和控制台入口，补充 [CLI 使用指南](CLI.md)。
- Phase 2.1 抽取 `ToolRegistry`，校验并缓存工具定义与超时，隔离各次模型请求的定义副本。
- Phase 2.2 抽取 `ToolExecutor`，按调查独立判重和计数，验证连续超时后的判重与结果配对。
- Phase 2.3 引入 `Toolset` 和 `collect_tools()`。三个演示工具共享组内数据源，同一进程切回普通问答后不再注册演示工具。
- 277 项离线测试通过，2 项在线测试跳过。Ruff、mypy 和依赖检查通过，已核对 wheel 清单并验证两个 CLI 入口。
