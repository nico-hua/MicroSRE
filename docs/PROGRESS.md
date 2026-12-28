# MicroSRE 开发进度

## 2026-12-28

- Phase 6.3 新增 [session 包](../microsre/session/)。默认会话以 JSONL 原子保存完整交互、增量摘要及连续编号的证据。`ask` 可跨进程追问，`clear` 仅清空当前目录的会话。
- 终止工具成功后回填短回执，失败时交给剩余轮次修正。离线验证澄清编号原样传递、跨次取证与报告修正、摘要恢复、并发写入冲突及异常保护。
- 会话自动保存证据并按需压缩工具结果和历史，默认窗口 128K，单条压缩阈值 2,048 Token。`read_evidence` 移入 `builtin/`，五个内置工具默认注册。
- [调查与历史摘要提示词](../microsre/agent/prompts.py)改用 Markdown 分区，分别说明各数据源的取证方法、证据回读、终止规则和摘要输出要求。
- 入口创建 [AgentConfig](../microsre/config/agent.py) 并装配注册器、客户端和上下文管理器。`ContextManager` 按本次轮数生成系统提示词，内部管理历史压缩器和缓存。显式工具清单与模型可用工具保持一致。
- 离线测试 1,259 项通过，2 项在线测试跳过，覆盖率 98%。Ruff、mypy、依赖和差异检查通过。此前已验证 wheel 双入口。

## 2026-12-27

- Phase 6.2 默认注册系统时钟和[三个内置终止工具](TOOLS.md#终止工具)，支持返回诊断报告、澄清请求或文本。报告只认本次调查的证据编号，非法混合批次整批拒绝。CLI `ask` 保留文本输出。
- 离线验证取证、回读、末轮提交与跨调查引用拒绝。1,234 项通过，2 项在线测试跳过，覆盖率 99%。Ruff、mypy、依赖及 wheel 双入口检查通过。
- Phase 6.1 新增[结构化故障诊断报告](ARCHITECTURE.md#结构化故障诊断报告)模型，区分检查事实、候选根因及影响方向。可按本次调查的证据索引校验结构化引用和正文编号。
- 新增 33 项离线测试，报告模块覆盖率 100%。全量 1,174 项通过，2 项在线测试跳过，覆盖率 99%。Ruff、mypy 和依赖检查通过。
- Phase 5.5 将单条压缩移到完整证据入库后、工具消息回填前。新增可选的[历史增量摘要](CONTEXT.md#历史压缩与增量摘要)，按输入预算保留近期完整批次，单列摘要请求与用量。
- 离线验证 6 轮决策、1 次摘要，通过证据回读关联 Tempo，Loki 只查一次。1,141 项通过，2 项在线测试跳过，覆盖率 99%。Ruff、mypy、依赖及 wheel 双入口检查通过。
- Phase 5.4.1 拆分[调查生命周期与逐轮执行](ARCHITECTURE.md#agent-loop-执行流程)。客户端统一重试，注册器核对整批结果并保存证据，逐轮统计由 `ExecutionStats` 汇总。
- 模拟 HTTP 验证 2 轮决策、4 次请求、2 次重试，工具只执行 1 次，重试正文一致。1,072 项通过，2 项在线测试跳过，覆盖率 99%。Ruff、mypy、依赖和 wheel 双入口检查通过。
- Phase 5.4 增加可选的[工具结果压缩](CONTEXT.md#工具结果压缩)。验证可完整回读后精简结果，保留原始证据。`ask -v` 展示按轮累计的估算节省量。
- 离线联测从省略的日志回读 `trace_id` 并查询 Tempo，Loki 只请求一次。四轮累计估算输入从 18,688 降至 13,552 Token。1,053 项通过，2 项在线测试跳过，覆盖率 99%。Ruff、mypy、依赖及 wheel 双入口检查通过。
- Phase 5.3 增加可选的[调查内证据快照与分页读取](TOOLS.md#read_evidence)，按请求顺序编号。`ask -v` 展示编号，Prometheus 回填前清理敏感标签和文本。
- 离线验证 Loki 只查一次，读取快照后关联 Tempo。1,010 项通过，2 项在线测试跳过，覆盖率 99%。Ruff、mypy、依赖及 wheel 双入口检查通过。
- Phase 5.2 由 [ContextManager](CONTEXT.md) 按轮构建输入，重试复用快照，历史或工具定义变化时重估。增加可选输入预算统计，`ask -v` 展示峰值和预警、超出轮数。
- 预算开关前后 4 次模拟 HTTP 请求正文一致，7 个联合用例在超预算下仍完成调查。965 项通过，2 项在线测试跳过。Ruff、mypy、依赖和 wheel 双入口检查通过。
- Phase 5.1 增加[逐轮上下文统计](CONTEXT.md)。`ask -v` 对照离线估算与服务端用量，展示输入峰值、按轮累计和峰值轮工具结果分布。
- 已从模拟 HTTP 请求核对统计，复测 7 个联合调查用例。913 项通过，2 项在线测试跳过。Ruff、mypy、依赖及 wheel 双入口检查通过，未调用真实模型。
- Phase 4.7 补充 7 个离线联合用例，完成[六场景验收和八次真实调查](VALIDATION.md)。前两次调查耗尽轮数，复测取得回答。提示词补充窗口和实际轮数，仍观察到越窗查询与实例误判。
- 修复 Loki 聚合求值点越界，已用真实数据复核。Agent 896 项、实验 246 项测试通过，默认跳过 2 项在线测试。Ruff、mypy 和依赖检查通过。
- Phase 4.6 接入 [PostgreSQL 和 Redis 监控](LAB.md#数据库监控)与 Grafana 数据库仪表盘。验证空卷、旧卷升级和重复初始化，通过现有 Prometheus 工具分别发现 9 个指标并查询实际样本。
- 独立项目的两次数据库停机演练均恢复成功。单独停止任一 Exporter 时抓取失败，两库仍健康，结账和查单成功。Agent 888 项、实验 246 项测试通过，跳过 2 项在线测试。promtool、Ruff、mypy 和依赖检查通过。
- Phase 4.5 新增 [容器快照与历史事件](TOOLS.md#get_containers)两个只读工具。在独立 Compose 项目中核对 Redis 正常、停机和恢复，确认恢复后仍可回查停启事件，删除实例后也能查到 `destroy`。
- 888 项离线测试通过，2 项在线测试跳过。Ruff、mypy、依赖和 wheel 安装后的两个 CLI 入口检查通过。
- Phase 4.4 新增 [search_traces](TOOLS.md#search_traces) 和 [get_trace](TOOLS.md#get_trace)。用独立实验的 Tempo 2.9.0、Loki 历史副本核对正常结账、Redis 和 PostgreSQL 超时、查单及恢复后的结账，逐跳确认日志与 SERVER Span 标识一致。
- 798 项离线测试通过，2 项在线测试跳过。Ruff、mypy、依赖检查及 wheel 安装后的两个 CLI 入口验证通过。
- Phase 4.3 新增 [query_loki](TOOLS.md#query_loki)，支持日志检索和聚合。用独立实验的历史副本从指标回查 Redis、PostgreSQL 超时，按请求和追踪标识核对了同一组跨服务日志。
- 697 项离线测试通过，2 项在线测试跳过。Ruff、mypy、依赖和 wheel 检查通过。
- 补充 [Agent 工具设计](TOOLS.md)，逐项说明系统时间、指标发现、PromQL 查询的用途和实现，以及 MCP 外部工具的接入方式。
- Phase 4.2 新增 [PromQL 即时与范围查询](CLI.md#直接执行-promql)。通过 `ToolRegistry` 回查历史指标副本，核对 Redis、PostgreSQL 和 Payment 停机及恢复窗口。
- 实测 16 KiB 截断保留完整样本。606 项离线测试通过，2 项在线测试跳过。Ruff、mypy、依赖和 wheel 检查通过。
- Phase 4.1 移除内置模拟查询，默认只启用系统时间。通过 `tools.toml` 独立启用 [Prometheus 指标发现](CLI.md#验证指标发现)，保留 MCP 和原有执行规则。
- 在独立实验项目的 `19090` 端口发现 7 个 `microsre_` 指标名，验证了前缀转义、空结果和截断。508 项离线测试通过，2 项在线测试跳过。Ruff、mypy、依赖和 wheel 检查通过。
- Phase 3.1 用 Compose 搭建[微服务实验环境](LAB.md)，按 `X-Request-ID` 关联 Gateway、Order 和 Payment 日志。
- Phase 3.2 接入 PostgreSQL 和 Redis。6 个同键并发请求只创建 1 笔订单，重建容器后仍可查。
- Phase 3.3 新增[本机流量工具](LAB.md#本机流量工具)，支持限速、并发控制和分接口统计。
- Phase 3.4 接入 [Prometheus](LAB.md#prometheus-监控)。Redis 停启演练中结账 5xx 比例为 0% → 100% → 0%，查单正常，三个抓取目标始终可用。
- Phase 3.5 接入 [OpenTelemetry 和 Tempo](LAB.md#分布式追踪)。根据日志回查结账链，正常和恢复后均为 8 个 Span，Redis 超时链有 7 个，未发生订单回写。
- Phase 3.6 接入 [Loki 和 Grafana](LAB.md#grafana-关联查询)。实测结账三跳、查单两跳，完成错误日志与 Tempo 调用链的双向跳转。
- 5 RPS 演练中，Loki 和 Grafana 同时停机时业务、指标、追踪正常。单独停止 Collector 时业务和指标正常。另停 Tempo 验证 50 次请求全部成功。
- Phase 3.7 新增[自动故障演练](LAB.md#自动故障演练)，复用同一订单池，分开统计稳定期与切换期，按运行标识生成 JSON 报告。
- 独立项目以 5 RPS 演练，每阶段 45 秒。Redis、Payment 停机仅影响新结账，PostgreSQL 停机还影响查单。Grafana 已核对三种故障的指标、日志和调用链，恢复期合计 675 次请求全部成功。
- Phase 3 验收时，Agent 432 项和实验环境 230 项离线测试通过，2 项在线测试跳过。Ruff、mypy、依赖和 wheel 检查通过。

## 2026-12-26

- 完成工程初始化和 Phase 1，实现同步 Agent Loop、OpenAI 兼容客户端、Function Calling、模型重试、统计与 [CLI 问答](CLI.md)。拆分配置和命令入口，模型与工具独立控制超时。
- Phase 2.1 至 2.4 统一工具注册与执行，支持定义缓存、按调查判重计数和 `tools.toml` 筛选。三个模拟查询共享数据源，`get_current_time` 提供系统时间。
- Phase 2.5 接入 MCP Streamable HTTP，按只读白名单发现工具，支持本地 JSON Schema 校验、连接复用和结果脱敏。
- Phase 2.6 增加同轮有界并发和按序回填。默认并发上限为 4，同一 MCP 会话按序执行，中断时先回收线程再释放连接。
- 432 项离线测试通过，2 项在线测试跳过，语句覆盖率 99%。Ruff、mypy、依赖检查、wheel 清单及两个 CLI 入口验证通过。
