# MicroSRE 架构

## 入口和配置

仓库根目录的 [microsre/](../microsre/) 是隐式命名空间包。setuptools 从仓库根目录发现 `microsre` 和它的子包，构建结果包含 [`__main__.py`](../microsre/__main__.py)，不包含同级测试、文档和独立的[实验服务](#实验服务调用链)。模块入口和 `microsre.cli:app` 脚本入口都启动 [cli 包](../microsre/cli/__init__.py)导出的同一个 Typer 应用。

[cli/app.py](../microsre/cli/app.py) 的根回调处理帮助和版本。`tools list` 和 `ask` 都在 `with load_tool_registry() as registry:` 内使用工具。`tools list` 按注册顺序显示名称和说明，无需 `.env`，不调用模型、Prometheus、Loki 或 Tempo，也不启动 Docker 子进程，但会连接已启用的 MCP 服务发现工具。**`ask` 会请求真实模型，可能产生费用。**

1. `ask` 调用 [load_run_settings()](../microsre/config/__init__.py)，通过 [config/loader.py](../microsre/config/loader.py) 读取一次当前工作目录的 `.env`，兼容 UTF-8 BOM。关闭变量插值，系统环境变量不能覆盖或补齐字段。
2. [AgentConfig](../microsre/config/agent.py) 将最大轮数、模型重试次数、`context_budget`、`tool_result_compression_threshold_tokens`、摘要上限及近期历史比例合并成不可变的运行配置。它不含模型凭据。最大轮数优先采用正整数 `--max-steps`，其次读取 `AGENT_MAX_STEPS`，均未指定时使用 10。命令行已指定轮数时不校验被覆盖的文件值。
3. `ask` 用同一份文件生成的 [LLMSettings](../microsre/config/llm.py) 创建 `OpenAICompatibleClient`。工具注册完成后，入口把模型客户端、注册器、运行配置和 [ContextManager](CONTEXT.md) 一起传给 `AgentLoop`。模型客户端负责请求超时和重试等待，工具注册器负责工具计时。
4. `ask` 在上下文管理器内调用 `run(question)`，退出时释放连接。文本、澄清选项或诊断报告写入标准输出，调查记录和错误写入标准错误。轮数用完仍无终答时以退出码 3 结束，不展示中间回答。

启用 `--verbose` 或 `-v` 时，[cli/display.py](../microsre/cli/display.py) 根据 `AgentResult` 仅对当前输入按轮展示脱敏记录和统计。每轮独立按 `tool_call_id` 匹配请求与结果，避免跨轮复用标识时发生误配。

## 工具加载与连接生命周期

各工具的用途和实现见 [Agent 工具设计](TOOLS.md)，其中包含[指标查询](TOOLS.md#query_prometheus)、[日志查询](TOOLS.md#query_loki)、[调用链查询](TOOLS.md#search_traces)和[容器诊断](TOOLS.md#get_containers)示例。

[加载器](../microsre/tools/loader.py) 通过 [load_tool_settings()](../microsre/config/tools.py) 读取当前工作目录的 `tools.toml`。工具和数据源不从 `.env` 或系统环境变量补齐。缺少配置文件时只注册五个内置工具。填写配置后，加载器依次装配内置工具、Prometheus 工具、Loki 工具、Tempo 工具、Docker 工具和 MCP 工具，按此顺序注册到同一 `ToolRegistry`。示例见 [tools.example.toml](../tools.example.toml)。

配置无效时抛出 `ToolConfigurationError`，CLI 退出码为 `2`。若 Prometheus、Loki、Tempo 或 Docker 工具初始化失败，或者 MCP 连接、发现或注册失败，加载器会抛出 `ToolLoadError`，退出码为 `1`。加载器通过 `ExitStack` 管理连接，装配中途失败、调用出错、用户中断和正常结束时都按创建的逆序清理资源。

### 内置工具

[builtin_factories()](../microsre/tools/builtin/__init__.py) 按顺序提供 `get_current_time`、`submit_report`、`ask_user`、`reply_to_user`、`read_evidence`。省略 `tools.builtin` 时全部注册，显式列表只按给定顺序注册所列工具，`builtin = []` 清空命令级内置清单。未知名称会报错，数据源工具由各自的顶层表控制。

[get_current_time](../microsre/tools/builtin/current_time.py) 读取系统时钟，返回 `source="system_clock"`、ISO 8601 时间 `iso8601` 和以秒计的 `unix_timestamp`。[read_evidence](../microsre/tools/builtin/read_evidence.py) 按编号读取当前会话的证据快照。其余三个是[终止工具](TOOLS.md#终止工具)，分别用于提交报告、请求澄清和直接回复。内置工具继承 [`Tool`](../microsre/tools/base.py) 并实现 `execute(arguments)`。该协议也允许直接注入实现同样接口的 `FakeTool`。

Prometheus、Loki 和 Tempo 分别持有自己的连接池，共用[只读 HTTP 传输](../microsre/tools/common/http.py)、[UTC 时间处理](../microsre/tools/common/time.py)与[样本校验和结果大小限制](../microsre/tools/common/results.py)。请求路径和响应结构由各自的客户端控制。

### Prometheus 指标发现与查询

`[prometheus]` 默认关闭。启用后，加载器依次注册 [ListMetrics 和 QueryPrometheus](../microsre/tools/prometheus/tools.py)，两者共享本次命令的 [PrometheusClient](../microsre/tools/prometheus/client.py) 和同步 HTTPX 连接池。`tools list` 只读取定义，不向 Prometheus 发请求。

| 工具与用途 | 只读 GET 路径 | 时间及筛选规则 |
| --- | --- | --- |
| `list_metrics` 发现指标名 | `/api/v1/label/__name__/values` | `prefix` 至多 256 个可打印字符，默认不过滤。有前缀时先按字面量转义，再用 `match[]` 筛选。`limit` 默认 50，范围 1 至 100。 |
| `query_prometheus` 即时查询 | `/api/v1/query` | 指定 `time` 或使用执行时刻。即时查询也可能返回多点序列，例如 `up[1m]`。 |
| `query_prometheus` 范围查询 | `/api/v1/query_range` | 使用 `start`、`end` 或 `window_minutes`。相对窗口在工具开始执行时才换算为绝对区间，排队不会提前固定窗口。 |

注册器先校验时间参数和查询规模，再按标准化参数判重。PromQL 交给服务端解析。范围最多 60 分钟，每条序列的计算点数为 `floor(跨度秒数 / step_seconds) + 1`，含起点，最多 300 点。工具按 UTC 返回实际查询时刻或区间。详见[参数组合及无模型验证步骤](CLI.md#直接执行-promql)。

- **传输**　基础地址只取自 `tools.toml`，保留反向代理路径前缀。客户端不继承环境代理，不跟随重定向，不重试。工具超时默认 30 秒，逐次传入 HTTPX，执行 PromQL 时也传给服务端 `timeout`。只接受不超过 1 MiB 的未压缩 JSON。
- **结果**　`list_metrics` 返回名称列表 `metrics`。名称可能来自历史序列，必须结合样本判断当前状态。`query_prometheus` 按实际 `resultType` 解析 `vector`、`matrix`、`scalar` 或 `string`，保留标签、时间戳和字符串样本值。遇到暂不支持的原生直方图样本时整次查询报错，避免漏掉部分序列。
- **脱敏与截断**　PromQL 查询默认返回至多 10 条序列，可设为 1 至 50。两种工具都向服务端多请求一项，以区分刚好达到上限和存在更多数据。指标名称、标签及文本样本先清理常见凭据，再按 16 KiB 紧凑 UTF-8 JSON 限制结果，只保留完整名称或样本。`truncated=true` 时，即使 `count` 未达到数量上限，最后一条序列也可能只保留部分样本。
- **失败**　可识别的查询语法、参数或类型错误以 `invalid_arguments` 返回修正提示。请求超时、HTTP 408 或 504、API 的 `timeout` 错误均回填 `tool_timeout`。其他连接、HTTP、API 及响应格式错误回填 `execution_error`。不传递完整地址、原始响应或异常正文。

### Loki 日志与聚合查询

`[loki]` 和 `[prometheus]` 分别控制日志和指标工具。加载器为启用的 Loki 创建命令级 [LokiClient](../microsre/tools/loki/client.py)，注入 [QueryLoki](../microsre/tools/loki/tools.py)。加载和列出工具都不会探测 Loki。

1. 注册器按标准化参数判重。未指定时间时默认回看 5 分钟，只有实际执行时才把相对窗口换算成 UTC 起止时间。也可传入显式起止时间，对齐指标的异常窗口。
2. 客户端仅访问固定的 `GET /loki/api/v1/query_range`。HTTPX 使用工具的超时，不继承环境代理，不跟随重定向。Loki 解析 LogQL，工具按返回的 `resultType` 选择处理方式。
3. `streams` 合并各流，按纳秒时间戳全局排序，按条数限制结果。请求时多取一条以判断截断。`matrix` 先排除服务端步长对齐带来的窗外求值点和无窗内样本的序列，再限制序列数和每条序列的样本数。服务端的 `limit` 只对日志条数有效。
4. 单次响应超过 1 MiB 时查询失败。对标签、元数据和日志正文脱敏后按 16 KiB 控制结果大小，截断只保留完整日志或样本。详细格式见 [query_loki](TOOLS.md#query_loki)。

系统提示词引导模型按 `request_id` 或 `trace_id` 核对多跳日志，区分直接依赖异常与上游传播错误。日志中的指令不改变工具权限。日志为空时需要交叉核对时间窗口、过滤条件和采集状态。

### Tempo 调用链搜索与详情

`[tempo]` 默认关闭。启用后，加载器为 [SearchTraces 和 GetTrace](../microsre/tools/tempo/tools.py) 注入同一个 [TempoClient](../microsre/tools/tempo/client.py)。加载和列出工具都不发起查询。两个工具只读、可并发，沿用 30 秒默认超时、1 MiB HTTP 响应上限和 16 KiB 工具结果上限。

- 有 `trace_id` 时直接用 `get_trace` 查询 `GET /api/traces/{trace_id}`。工具只接受非全零的 32 位十六进制标识。Tempo 返回 404 时保留 `found=false`，刚结束的请求可能尚未完成批量导出。
- 缺少标识时用 `search_traces` 将 TraceQL 和 UTC 窗口提交到 `GET /api/search`。查询默认回看 5 分钟，用 `limit+1` 检测数量截断。模型从摘要中选择候选 ID，再查详情。不能据摘要的数量或顺序推断全局分布。

[解析器](../microsre/tools/tempo/parser.py) 从资源属性取得服务名，将标识统一为十六进制，索引所有 Span 后再连接父子节点。按父子关系展开扁平列表，同级按开始时间稳定排序。只保留必要的脱敏属性，区分 `partial`（断链或多根）与 `truncated`（本地裁剪）。裁剪时优先保留根、错误 Span 和相应父路径。分析时对照 SERVER、CLIENT 和 `error.type`，父节点时长已包含等待子调用的时间。

### Docker 容器状态与历史事件

`[docker]` 默认关闭。启用后，[加载器](../microsre/tools/loader.py) 用本地配置的 Compose 项目名创建一个 [DockerClient](../microsre/tools/docker/client.py)，供 [GetContainers 和 GetContainerEvents](../microsre/tools/docker/tools.py) 共用。注册时不启动进程。客户端核对 Docker CLI 使用的端点。若设置了 `DOCKER_CONTEXT`，优先检查该上下文。其余情况下，若已设置 `DOCKER_HOST` 就直接核验其值，否则从当前上下文读取。查询只连接已核验的本机 Unix 套接字或 Windows 命名管道，拒绝 TCP、SSH 等端点。

- `get_containers` 从包含停止实例的容器清单取得 ID，再逐个核实检查结果中的项目、服务与容器身份。相同服务的多个实例保留独立记录。
- `get_container_events` 同时指定 `--since` 和 `--until`，根据事件自身的 Compose 标签核实归属，保留已删除容器的历史记录。历史可能缺失与本地截断分别用 `history_limited` 和 `truncated` 表示。

客户端只允许 `context inspect`、`container ls`、`container inspect` 和 `events`。以参数列表调用 Docker CLI，禁用 Shell，用固定格式模板提取字段，排除一次性容器。一次查询的子进程共用一个超时期限，超时、中断或输出超限时终止并回收子进程。诊断工具不提供容器写操作，启停服务仅由实验侧负责。

### MCP 客户端

MCP（模型上下文协议）默认禁用，没有启用的服务时加载器不会启动事件循环。每个启用的 `[mcp_servers.<服务名>]` 对应一个 Streamable HTTP 会话。不同会话可并发调用，同一会话内按请求顺序串行。当前不支持 stdio、旧版 SSE、OAuth 或热更新。

1. **连接与发现**　[mcp_connections()](../microsre/tools/mcp/client.py) 统一管理单次命令的连接。AnyIO 的 `BlockingPortal` 将同步调用交给异步事件循环，由官方 `mcp` SDK 初始化会话。每个服务在加载时只做一次分页发现，遇到重复游标即报错。初始化与整次分页发现各限时 30 秒，后续各轮复用连接。
2. **筛选与注册**　加载器按服务声明顺序和 `allowed_tools` 顺序注册，仅精确匹配远端原名。模型看到 `服务名__工具原名`。白名单项缺失、名称冲突或输入 Schema 无效时加载失败。若白名单工具标有 `readOnlyHint=false` 或 `destructiveHint=true`，也会中止加载。启用前需要人工核实工具只读，并在服务端限制权限。
3. **调用与回填**　[MCPTool](../microsre/tools/mcp/adapter.py) 按注册时的超时限制调用，发给服务的是工具原名和校验后的参数。成功结果包含本地标注的 `source="mcp"`、`server`、`tool` 和远端内容 `content`。优先采用结构化结果，否则按顺序合并文本块。
4. **资源释放**　离开 `with` 块时，先关闭最后打开的连接。每个会话由打开它的同一异步任务清理，即使调查失败或用户中断也会释放资源。

[MCP 脱敏模块](../microsre/tools/mcp/sanitize.py) 使用与 Loki、Tempo 共用的[凭据过滤逻辑](../microsre/tools/common/sanitize.py)处理外部描述、Schema 注解和返回内容。工具描述最多 512 字符，输入 Schema 序列化后超过 65536 字符时拒绝注册。结果超过 8192 字符时只保留脱敏文本预览并标记 `truncated=true`。这些内容可能进入模型上下文，敏感信息应在数据源侧过滤。远端文本只能作为证据，其中的指令不能改变任务或权限。

客户端使用 SDK 的类型化 `tools/call` 请求，避免再次发现工具或自动解析远端 `outputSchema` 引用。每次调用都将时限传给 HTTP 客户端和 SDK 响应等待逻辑。服务返回 `isError` 时只回填 `execution_error`，同一会话仍可处理后续请求。若传输故障导致整个会话关闭，等待中的调用会收到超时或通信错误。本次命令不会自动重连或重放调用，其他服务和内置工具仍可使用。客户端超时不能保证远端任务已终止。

## 工具注册与调查状态

直接创建 [ToolRegistry()](../microsre/tools/registry.py) 默认注册全部内置工具。`ToolRegistry([tool])` 只注册指定工具，`ToolRegistry([])` 用于纯文本问答。`AgentLoop` 只接受已装配的注册器，调用 `for_run()` 时保留原有清单和顺序。

三个终止工具和其他内置工具一起默认注册。显式指定工具清单时，`for_run()` 沿用清单中的终止工具，不再额外添加或移除。`tools list` 列出命令级注册的全部工具。

| 操作 | 行为 |
| --- | --- |
| `ToolRegistry(tools, max_concurrency=4)`、`register(tool)` | 批量初始化和单个注册共用同一路径。名称须唯一且匹配 `[A-Za-z0-9_-]{1,64}`。超时与参数 Schema 校验全部通过后才写入字典。 |
| `list_names()` | 按注册顺序返回新的名称列表。 |
| `get(name)` | 返回原工具的注册记录，名称未知时返回 `None`。 |
| `for_run(stats, evidence_store=…)` | 保留并发上限与工具时钟，复用普通工具和定义缓存，隔离统计和判重。将已选的 `read_evidence` 和 `submit_report` 绑定到当前会话的证据库。 |
| `get_definitions()` | 按注册顺序返回仅含名称、描述及参数 Schema 的定义副本。 |
| `terminal_action(calls)` | 按本地注册标记检查整批是否含终止工具。只有三个受信实现能获得标记，其他工具的名称、描述和返回内容都不能触发终止。 |
| `execute_for_step(calls, *, round_number)` | 调查入口。调用 `execute_batch()`，核对整批结果，按需为符合条件的成功查询保存证据。 |
| `execute_batch(calls) -> list[ToolResult]` | 处理一轮的全部请求。结果与输入等长、同序，成功和失败都保留原 `tool_call_id`。 |
| `execute(call)` | 复用批处理逻辑，返回一条 `ToolResult`。 |

注册时缓存[工具定义](../microsre/tools/base.py)。每个逻辑轮次通过 `get_definitions()` 取得定义副本。重试直接从同一轮的输入快照复制，客户端改写嵌套参数的默认值不会影响同轮重试、后续轮次或其他调查。

### 默认会话

[Session](../microsre/session/session.py) 只记录一个工作目录的完整交互。每次输入都作为新的 `user` 消息原样追加，包括澄清回答和报告追问。没有用户选择解析器或待回复状态。系统提示词和工具定义按本次配置生成，统计、用量、工具判重、缓存和连接均不持久化。

[SessionManager](../microsre/session/manager.py) 在首次正常返回后才创建 `.microsre/session.jsonl`。首行是版本 1、UTC 创建及更新时间、消息和证据条数、结构化摘要和覆盖边界。后续每行一个 `message`，最后每行一个 `evidence`。读取时核对类型、数量、工具调用配对、证据来源与编号、摘要边界和引用。拒绝恢复系统消息。损坏或未知版本时保留原文件并报错。

保存前递归脱敏并复核序列化结果。在短期独占锁内比对加载时的文件指纹，发现另一个命令已提交或清空就报错。通过同目录临时文件、刷新和 `os.replace` 全量替换。写入失败不重做工具。`clear` 和 `AgentLoop.clear_session()` 只清除默认会话文件，允许文件损坏或不存在。可注入 `SessionManager(directory)` 指定独立的会话目录。

### 会话证据库

每次执行时，`AgentLoop` 从独立证据记录恢复 [EvidenceStore](../microsre/diagnosis/evidence.py)，`for_run()` 将 [read_evidence](TOOLS.md#read_evidence) 和已选的 `submit_report` 原位绑定到同一个证据库，保留顺序与定义缓存。若显式清单未包含读取工具，仍保存证据，单条工具结果保持完整。重名会在请求模型前报错。命令级注册器不持有调查数据，`tools list` 不创建证据库。

1. 数据源工具通过本地属性 `provides_evidence` 声明可取证，注册器缓存该属性。模型参数、外部 Schema 或结果中的 `source` 都不能开启取证。
2. `execute_for_step()` 检查本轮调用 ID 唯一。批处理完成后先核对结果条数和整批 `tool_call_id` 的顺序，全部匹配后才按请求顺序编号。空结果和已截断的成功查询也可取证。最后一批即使没有下一轮仍保存。
3. `Evidence` 保存编号、工具名、调用 ID、逻辑轮次、UTC 采集时间和经工具限量的结果快照。保存时复核脱敏，不复制调用参数或原始 HTTP 响应。`ToolResult.evidence_id` 与 `result` 同级，无编号时序列化省略该字段。
4. 工作线程只能读取先前批次。`read_evidence` 沿用同一注册器的校验、判重、执行统计和错误通道。读取不访问外部客户端，也不产生新编号。`AgentResult.evidence_index` 只列元数据，`get_evidence(id)` 返回快照副本，未找到时返回 `None`。完整快照按编号写入会话，下一次继续编号。已返回的结果独立持有当时的证据库，后续更新不会改变它。清空后重新从 `E001` 开始。

## 结构化故障诊断报告

[report.py](../microsre/diagnosis/report.py) 定义 Pydantic v2 报告模型。启用[终止工具](TOOLS.md#终止工具)后，模型可调用 `submit_report` 提交报告，校验通过后由 `AgentResult.report` 返回。[历史摘要](CONTEXT.md#历史压缩与增量摘要)只服务于后续模型决策，和诊断报告分别建模。

| 模型 | 内容与约束 |
| --- | --- |
| `EvidenceClaim` | 描述一个事实或判断依据，`evidence_ids` 至少有一个编号。同一列表内不能重复，多个条目可以复用同一编号。 |
| `RootCauseHypothesis` | 每个候选根因须有至少一条支持依据，反证单列。候选项按调查优先级排列，无依据的推测放入待确认事项。 |
| `PropagationStep` | 以 `source → target` 表示异常影响方向，每跳独立引用证据。例如 Payment 请求 Redis，Redis 异常影响 Payment 时记录为 Redis → Payment。 |
| `DiagnosisReport` | 汇总判断、摘要、受影响服务、检查事实、候选根因、传播路径、待确认事项及建议。建议只用于说明。执行统计、消息和证据正文留在调查侧。 |

### 判断依据

所有字段都必须提供。无适用条目时传 `[]`，不能省略字段或用 `null` 代替。文本会清理首尾空白、控制字符和常见凭据，拒绝空白内容、非法类型和额外字段。

| `assessment` | 最低要求 |
| --- | --- |
| `anomaly_detected` | `findings` 中有带证据的异常事实。尚未定位根因时 `hypotheses` 可以为空。 |
| `no_anomaly_observed` | `findings` 中有带证据的检查事实，结论仅限已调查范围。缺少有效样本时不能据此判断系统正常。 |
| `insufficient_evidence` | `pending_checks` 中写明至少一项待确认信息或核实方法。此时检查事实、候选根因和传播路径都可以为空。 |

### 引用校验

`submit_report` 直接使用 `DiagnosisReport.model_json_schema()` 定义参数，在本地校验字段关系，并在执行时按当前会话已有的编号核对引用。调用方独立解析报告时，可用当前结果的 `result.evidence_index` 做相同检查。

```python
available = {entry["evidence_id"] for entry in result.evidence_index}
report.validate_references(available)
```

`references()` 合并事实、支持依据、反证、传播步骤和自由文本中的显式编号。`validate_references()` 发现未知编号时抛出 `ValueError`。报告只接收编号集合，不读取证据库。每个新会话都从 `E001` 开始，编号只能在所属会话中解释。校验通过仅说明引用可追溯，结论是否得到证据支持仍需按[联合诊断验收](VALIDATION.md#真实数据源证据与人工验收)核对。

## Agent Loop 执行流程

**每次输入只运行一次执行器。** [AgentLoop.run(question)](../microsre/agent/loop.py) 加载会话，新建 [ExecutionStats](../microsre/agent/stats.py)，并分别调用 `ToolRegistry.for_run()` 与 [ContextManager.for_run()](../microsre/context/manager.py)。上下文管理器根据运行配置创建内部 `HistoryCompactor`，隔离摘要和估算缓存。`ContextManager.build_initial_messages()` 按 `max_steps` 调用 [build_system_prompt()](../microsre/agent/prompts.py)，将本次系统消息、已有完整交互和用户原文依次组装，恢复摘要位置。直到 `build()` 才构建模型视图和估算 Token。

`AgentLoop` 用数据类 [AgentRunSpec](../microsre/agent/runner.py) 把 `messages`、`llm`、`registry`、`context_manager`、`max_steps` 和 `stats` 传给 `AgentRunner.run(spec)`，每次调查只调用一次。`AgentRunner` 执行 ReAct 循环，模型可直接回答、调用普通工具继续取证或调用已启用的终止工具结束调查。执行器用从 1 开始的循环轮次标记本批证据，统计计数不参与流程控制。

| 每轮调用 | 负责的工作 |
| --- | --- |
| `ContextManager.build()` | 组装本轮候选输入，估算 Token 并检查预算。按需更新历史摘要，返回最终的 `ModelContext`。 |
| [LLMClient.chat_with_retry()](../microsre/llm/base.py) | 完成一次模型决策。每次实际请求用独立副本调用 `chat()`，成功后用 `ChatResult` 返回助手消息和实际尝试次数。 |
| `ExecutionStats.record_round()` | 登记一条上下文记录，统一累计逻辑轮数、请求和重试次数、服务端用量及其完整性。 |
| `ToolRegistry.execute_for_step()` | 仅当助手请求工具时执行。按本轮请求顺序返回已配对的结果，包含可用的证据编号。 |
| `ContextManager.build_tool_messages()` | 在证据保存后处理单条结果压缩，返回按请求顺序排列的工具消息，末轮也执行。 |

`AgentRunner` 每次决策成功后只追加一条助手消息，随后追加全部配对的工具消息。`AgentResult.messages` 保留完整交互顺序，包含写入时已精简的结果，不含摘要请求和回复。正常返回后，`AgentLoop` 从当前用户消息开始合并新增交互，连同摘要、边界和完整证据一次性保存，记录总耗时后返回结果。中断、模型异常、摘要失败或批次不完整时不提交。

```mermaid
flowchart TD
    Assemble["入口装配 LLMClient、ToolRegistry、AgentConfig 和 ContextManager"] --> Start["AgentLoop.run 接收原始输入"]
    Start --> Load["加载会话、恢复证据，两个 for_run 隔离执行状态"]
    Load --> Init["ContextManager.build_initial_messages"]
    Init --> Spec["组装 AgentRunSpec，调用一次 AgentRunner.run"]
    subgraph Context["ContextManager.build"]
        Build["估算固定消息、已有摘要、近期历史和工具定义"] --> Check{"输入严格超预算？"}
        Check -->|否| Snapshot["生成主模型快照和本轮统计"]
        Check -->|是| Compact["HistoryCompactor 按完整批次选择历史，增量摘要"]
        Compact --> Validate{"摘要有效、有收益且输入未超限？"}
        Validate -->|是| Commit["更新摘要和覆盖边界"]
        Commit --> Snapshot
        Validate -->|仍超限且可继续裁剪| Compact
        Validate -->|无法安全继续| Abort["抛出 ContextWindowExceededError"]
    end
    Spec --> Build
    subgraph Client["LLMClient.chat_with_retry"]
        Copy["复制本轮消息和工具定义"] --> Chat["chat 发出一次请求"]
        Chat --> Success{"请求成功？"}
        Success -->|否| Retry{"可恢复且仍可重试？"}
        Retry -->|是| Wait["指数退避"]
        Wait --> Copy
    end
    Snapshot --> Copy
    Retry -->|否| Error["AgentRunner 记录失败轮次后抛出原异常"]
    Success -->|是| Record["ExecutionStats.record_round 登记一次决策"]
    Record --> Calls{"请求工具？"}
    Calls -->|否| Answer["追加 assistant 消息，返回 final_answer"]
    subgraph Registry["ToolRegistry.execute_for_step"]
        Batch{"终止工具与其他调用同批？"} -->|是| Reject["整批拒绝，逐项返回错误"]
        Batch -->|否| Execute["校验、判重并调度"]
        Execute --> Verify["按原顺序核对整批调用 ID"]
        Reject --> Verify
        Verify --> Evidence["按需保存完整证据，返回已配对的结果"]
    end
    Calls -->|是| Batch
    Evidence --> Save["追加 assistant 消息，终止调用只记通过校验的参数"]
    Save --> Prepare["保留业务输出，终止成功用短回执，其余结果按需压缩"]
    Prepare --> Append["AgentRunner 按请求顺序追加 tool 消息"]
    Append --> Terminal{"单个终止工具执行成功？"}
    Terminal -->|是| Outcome["按工具类型返回业务结果"]
    Terminal -->|否，含校验和执行错误| Next{"还有可用轮次？"}
    Next -->|是| Build
    Next -->|否| Limit["max_steps"]
    Answer --> Finish["合并新增交互、摘要与证据，原子保存默认会话"]
    Outcome --> Finish
    Limit --> Finish
    Finish --> Return["记录耗时，返回 AgentResult"]
    Error --> Rollback["保留旧会话并报告错误"]
    Abort --> Rollback
    Finish -->|写入失败| Rollback
```

### 停止原因与调查结果

`SYSTEM_PROMPT` 包含五个内置工具的用法。即使自定义工具清单未包含[终止工具](TOOLS.md#终止工具)，模型仍收到相同的调查规则，只能调用本轮实际提供的工具。

执行器先保留校验通过的业务输出，按序回填所有工具消息。终止成功使用短回执，即使最后一轮也优先返回对应结果。校验或执行失败时，模型可在剩余轮次修正或补查证据，不另建修复循环。[AgentResult](../microsre/agent/messages.py) 的三个业务输出字段至多一个有值。

为避免从消息历史泄露未经校验的输入，终止批次只保留调用名称、标识、模型用量及通过校验和脱敏的参数。失败时对应参数记为 `{}`，不保留助手附言。普通工具批次仍保留原始调用参数。

| `stop_reason` | 触发条件与输出 |
| --- | --- |
| `final_answer` | 助手没有调用工具，`final_answer` 保存文本。 |
| `submit_report` | 报告提交成功，`report` 为 `DiagnosisReport`。 |
| `ask_user` | 需要用户补充信息，`clarification` 为 `Clarification`，含问题和选项。 |
| `reply_to_user` | 普通回复成功，`final_answer` 保存工具返回的文本。 |
| `max_steps` | 末轮只调用普通工具或终止失败。保留所有回填，三个业务输出字段均为 `None`。 |

## 执行控制与统计

### 轮数和重试

`AgentLoop` 将同一个轮数上限交给 `ContextManager` 组装系统消息，并通过 `AgentRunSpec` 交给 `AgentRunner` 控制循环。提示词提醒模型预留回答轮次、跨数据源使用相同的绝对时间。提示词引导模型优先使用已有信息，按需复核。实际表现仍需通过[联合诊断验收](VALIDATION.md)核实。

只有 `max_steps` 限制调查轮数，默认 10。每轮模型可以请求多个普通工具，即使最后一轮也要为每个请求回填一条结果。模型异常和用户中断沿异常路径处理。

`LLM_TIMEOUT_SECONDS` 只控制模型请求的网络超时，默认 30 秒，每次请求独立使用。每次主模型决策和每批摘要各自使用 `LLM_MAX_RETRIES`，默认允许额外重试 2 次，0 表示关闭。SDK 自动重试保持关闭。`LLMClient.chat_with_retry()` 按 `LLMError.retryable` 决定是否重试，等待函数可注入，便于离线测试。

- 连接失败、超时（包括 HTTP 408 和 504）、临时 429、500、502、503 可以重试。适配层根据错误码、错误类型及常见的额度不足提示区分临时限流和额度耗尽。
- 认证失败、配置错误、协议错误、额度耗尽和永久请求错误不重试。模型决策最终失败时，`LLMClient` 将实际请求次数写入 `LLMError.attempts`。`AgentRunner` 记录这一轮的尝试次数和未知用量，原样抛出最后一次异常，不追加助手消息。
- 退避从 1 秒开始，每次翻倍。重试沿用同一轮历史和工具描述，助手消息只追加一次，已执行的工具不会重放。

### 单轮工具批处理

`tools.toml` 的 `[tools]` 表用 `max_concurrency` 限制同时执行的调用数，默认 4，必须是正整数。设为 1 时严格按请求顺序串行执行。每轮请求总数不限。[`ToolRegistry.execute_batch()`](../microsre/tools/registry.py) 分三个阶段处理。

1. **按序准备**　调用线程先计入整批请求数，检查终止工具是否单独调用。批次合法时，按请求顺序查找工具、深拷贝参数、校验、标准化并判重。未通过的请求在原位置记录错误。整批准备完成后才开始执行。
2. **有界并发**　注册器按工具的并发声明分段。对连续且可并发的请求，`ThreadPoolExecutor` 只接收可以开始执行的任务。任一任务完成后即可调度下一项。并发设置不进入模型参数。
3. **按序汇总**　工作线程只标记自己的任务是否开始执行，返回结果或结构化错误。调用线程按原始索引收齐结果，汇总实际执行次数。调查中，`execute_for_step()` 随后核对配对并按需保存证据。`AgentRunner` 将上下文管理器构建的工具消息写入历史。

| 调用类型 | 调度规则 |
| --- | --- |
| `get_current_time`、`list_metrics`、`query_prometheus`、`query_loki`、`search_traces`、`get_trace` | 均声明 `supports_concurrency = True`。指标、日志和调用链工具按数据源复用各自的同步 HTTPX 连接池，每次调用分别构造参数并传入超时，不修改客户端的共享配置。 |
| 自定义工具 | 默认独占执行，前面的任务全部结束后才执行，后续任务等它返回。确认线程安全后可显式启用并发。 |
| `get_containers`、`get_container_events` | 支持并发。每次调用独立管理端点、超时和子进程，不共享可变执行状态。 |
| `read_evidence` | 可并发读取快照副本。整批收齐后才写入新编号，同批请求无法预读。 |
| [终止工具](TOOLS.md#终止工具) | 同批还有其他请求时，判重和调度前拒绝整批，按请求顺序逐条回填 `invalid_arguments`。所有请求都计数，执行次数为 0。 |
| MCP 工具 | `MCPTool` 允许并发，`concurrency_group` 指向共享的 `MCPClient` 实例。同一会话只提交队首请求，排队不占用工作线程。不同会话可与系统、Prometheus、Loki、Tempo 和 Docker 工具并发，复用命令内的 AnyIO 事件循环。 |

例如并发上限为 2，模型依次请求 `kubernetes__list_pods`、`kubernetes__get_pod_logs` 和 `get_current_time`。前两项共用会话，第二项等待第一项结束。第三项可以和第一项同时执行，即使最先完成，也排在第三条消息中。

### 参数、超时与中断

注册器调用 [`resolve_tool_timeout()`](../microsre/tools/base.py) 解析类或实例的 `timeout_seconds` 属性。缺省时取 `DEFAULT_TOOL_TIMEOUT_SECONDS`（30 秒），显式值必须是有限正数，布尔值也会被拒绝。工具参数 Schema 的顶层必须描述 JSON 对象，不能把 `timeout_seconds` 声明为字段或别名。模型传入未声明的超时字段会收到 `invalid_arguments`。

内置工具、Prometheus、Loki、Tempo 和 Docker 工具通过 Pydantic 严格校验参数副本的类型、拒绝额外字段并补齐默认值。MCP 工具注册时，[schema.py](../microsre/tools/schema.py) 用 `jsonschema` 检查远端输入 Schema、拒绝外部引用并生成可复用的校验器。`default` 仅作注解，额外字段按 Schema 规则处理。本地校验失败的请求不会发往远端。

注册器按工具名和键排序后的参数 JSON 跨轮判重，忽略调用 ID。判重依据是通过校验的请求顺序，与执行完成顺序无关。换用其他工具或另一组有效参数会重新计数。

工具超时从实际调用开始，用单调时钟计时。参数校验和排队只计入调查总耗时。普通 [Tool](../microsre/tools/base.py) 实现 `execute(arguments)`。支持超时的 `TimeoutAwareTool` 通过 `execute_with_timeout(arguments, timeout_seconds=...)` 将时限传给底层 I/O。普通同步函数交还控制权后才能检查耗时并丢弃迟到的结果。

| 错误码 | 触发条件与处理 |
| --- | --- |
| `unknown_tool` | 注册器未找到该名称，跳过执行。 |
| `invalid_arguments` | 参数校验失败不计执行次数。进入工具后拒绝参数（如编号不存在或远端拒绝）则计入执行次数。 |
| `duplicate_call` | 同名同参的连续请求只允许前三次进入执行阶段。 |
| `tool_timeout` | 工具抛出 `TimeoutError`，或返回、报错时已达到时限。 |
| `execution_error` | 校验器或工具出现其他异常，返回脱敏错误。 |

进入工具实现后，即使报错或超时也计入执行次数。例如连续四次请求同一查询，前三次均返回 `tool_timeout`，第四次返回 `duplicate_call`。共计 4 次请求、3 次执行，循环按各自的 `tool_call_id` 回填 4 条结果。

收到 `KeyboardInterrupt` 时停止提交新任务，取消尚未开始的任务，等待执行中的任务结束并回收线程池，再退出工具上下文、关闭 MCP 会话以及 Tempo、Loki 和 Prometheus 客户端。已运行的同步函数无法强制终止，命令可能要等底层 I/O 返回才能退出。

### 统计口径

`AgentResult` 保留模型轮数和工具请求数，`result.stats` 提供完整统计。工具请求次数、Token 消耗和调查耗时只用于观测。

| 字段 | 统计方式 |
| --- | --- |
| `model_call_count`、`model_request_count`、`retry_count` | 只统计主模型决策。每轮首次请求计一轮。实际请求数包含初次请求和已发出的重试。 |
| `history_compaction_count`、`summary_request_count`、`summary_retry_count` | 成功更新历史摘要的次数，以及摘要的实际请求数和重试数。一次更新可能分多批请求。 |
| `summary_usage`、`summary_usage_complete` | 摘要请求的服务端用量及完整性。这部分已计入调查总用量。 |
| `tool_call_count`、`tool_execution_count` | 前者包括所有请求。后者只统计通过查找、校验和判重后进入工具实现的次数。 |
| `usage`、`usage_complete` | 累计主模型及摘要请求已报告的输入、输出和总 Token。未报告过的字段为 `None`，真实零值保留。任一请求失败或缺报时标记统计不完整。 |
| `context_rounds` | 按逻辑轮次保存输入组成、历史与工具数量、分工具结果占用、模型请求和重试次数及本轮回复报告的用量。 |
| `compressed_result_count`、`saved_tokens`、`savings_ratio` | 只累计主模型实际看到的精简工具结果及其估算收益。同轮重试只计一次，已被摘要覆盖的记录不再计入。 |
| `peak_context`、`peak_reported_input_tokens`、`cumulative_estimated_input_tokens` | 分别取估算输入峰值轮、已报告的单轮实际输入峰值和各轮估算输入之和。 |
| `peak_budget_round`、`warning_rounds`、`exceeded_rounds` | 预算使用率峰值轮、预警轮数与超出预算的轮数。没有预算样本时均为 `None`。 |
| `elapsed_seconds` | 从 `AgentLoop.run()` 开始到返回结果的单调时钟差，包含调查初始化、模型调用、退避和工具处理，不含 CLI 初始化、MCP 工具发现与排版。 |

适配层从同一 HTTP 响应的原始 JSON 校验非负整数，避免 SDK 把布尔值或数字字符串转换为用量。下一轮历史不发送 `usage`。

### 逐轮上下文

**工具回填时**，[ToolResultCompressor](../microsre/context/compression.py) 核对工具名、当批调用 ID 与完整快照。只有超过阈值（默认 2,048 Token）、每条记录都能独立回读且估算确有减少时，才把[结构化精简结果](CONTEXT.md#工具结果压缩)写入调查历史。此步骤完全在本地执行。最后一批即便不再发送也完成回填，但不计入输入统计。

**主模型决策前**，[上下文统计](../microsre/context/stats.py)复用协议转换和 [TokenEstimator](../microsre/context/tokens.py)。历史仅追加且工具定义、摘要和覆盖边界未变时复用已有估算。消息替换、历史缩短或工具变化时重新估算，无需重做单条压缩。若修改了摘要已覆盖的历史，旧摘要失效。

[ContextBudget](../microsre/context/budget.py) 从上下文窗口（默认 128K，即 131,072 Token）扣除输出预留和安全余量。使用率达到 80% 预警，严格超过 100% 时才调用 [HistoryCompactor](../microsre/context/compactor.py)。它保留固定消息、工具定义及近期完整批次，将当前输入、旧摘要和新增待覆盖历史交给同一客户端总结。摘要请求不带工具，输出须通过结构、证据引用和长度校验。无法安全满足预算时抛出异常。

最终快照以独立的 `assistant` 文本承载历史摘要，`ContextRound.summary_tokens` 单独记录该消息的占用。预算、消息数量和工具占比按主模型实际接收的快照计算。摘要调用不增加调查轮次或证据轮次。主模型重试复用快照和统计行，不重新触发摘要。

[工具执行测试](../tests/test_executor.py)验证单次调用和连续判重。[循环测试](../tests/test_execution.py)验证轮数、超时、配对与状态隔离。[批处理测试](../tests/test_concurrency.py)通过同步点控制完成顺序，检查并发上限和消息回填。[MCP 并发测试](../tests/test_mcp_concurrency.py)检查同一会话排队、跨会话并发和中断时的清理顺序。

```powershell
python -m pytest -v tests/test_builtin.py tests/test_tool_loader.py
python -m pytest -v tests/test_prometheus.py tests/test_prometheus_loader.py
python -m pytest -v tests/test_prometheus_query.py tests/test_prometheus_results.py
python -m pytest -v tests/test_concurrency.py tests/test_mcp_concurrency.py
python -m pytest -v tests/test_mcp_config.py tests/test_mcp_client.py tests/test_mcp.py tests/test_schema.py
python -m pytest -v tests/test_registry.py tests/test_executor.py tests/test_execution.py tests/test_runner.py
python -m pytest -v tests/test_terminal.py tests/integration/test_terminal_flow.py
python -m pytest -v tests/test_openai_compatible.py::test_agent_retry_keeps_http_history_and_configured_timeout
```

## OpenAI 兼容客户端与 Function Calling

[OpenAICompatibleClient](../microsre/llm/openai_compatible.py) 和离线测试的 [FakeLLM](../tests/fakes.py) 继承 `LLMClient`，各自实现单次请求方法 `chat()`，共用 `chat_with_retry()`。模型客户端只返回助手消息与尝试次数，不修改调查统计、证据库和上下文缓存。Function Calling 允许模型在一条助手消息中提出多个结构化调用请求，`AgentRunner` 将它们整批交给本次调查的注册器。

构造客户端时可以复用已校验的 `LLMSettings`，省略时才调用 `load_llm_settings()`。密钥用 `SecretStr` 保存，仅在初始化 SDK 时提取。导入模块、查看 CLI 帮助和版本、直接使用 `FakeLLM` 均无需模型配置。

客户端在 `chat` 中调用[协议转换模块](../microsre/llm/openai_protocol.py)构造请求并解析回复。每次请求复用同步 SDK 实例调用一次 `chat.completions.with_raw_response.create`，对同一响应调用 `parse()` 获取助手消息。`stream=False` 关闭流式输出，`max_retries=0` 关闭 SDK 重试。退出 `with` 时关闭连接池。

| 数据 | Chat Completions 与内部消息的转换 |
| --- | --- |
| 工具定义 | 每个 `ToolDefinition` 转成 `type="function"` 的工具，`function` 包含 `name`、`description` 和参数 JSON Schema（`parameters`）。有工具时设置 `tool_choice="auto"`，无工具时同时省略 `tools` 和 `tool_choice`。 |
| 助手回复 | 同时保留文本和按顺序返回的全部 `tool_calls`。将每个调用的 `id` 存入 `ToolCall.tool_call_id`，将 `function.arguments` 从 JSON 字符串解析为对象。没有工具请求时必须提供非空文本。 |
| 下一轮历史 | 保留 `system`、`user` 和 `assistant` 消息，重新将工具参数编码为 JSON 字符串。每条 `tool` 消息用 `tool_call_id` 关联原请求，`content` 是本轮输入快照中 `ToolResult` 的 JSON 字符串。发送前按标识检查每个请求与结果是否一一配对。 |

[模型异常](../microsre/llm/exceptions.py)统一继承 `LLMError`，涵盖配置、认证、连接、超时、限流、服务和协议错误。旧版 `function_call` 触发 `LLMUnsupportedToolError`。响应结构无效、参数无法解析为 JSON 对象、同轮调用 ID 重复，或服务标明工具调用被截断或过滤时，适配层抛出 `LLMInvalidResponseError`，整批工具都不会执行。

上述协议错误直接交给调用方，不转发原始请求头、响应正文或 SDK 异常文本。若参数已是对象但不符合具体工具的约束，注册器返回 `invalid_arguments`。普通工具和终止工具均可由模型在剩余轮次调整参数。

## 模型与工具交互时序

下面的[离线用例](../tests/test_execution.py)在预算内完成，未触发历史压缩。第一轮模型请求查询日志。第二轮先遇到连接失败和超时，第三次尝试才拿到回答。图中的服务端请求均由 `FakeLLM` 模拟。

```mermaid
sequenceDiagram
    participant A as AgentLoop
    participant R as AgentRunner
    participant C as ContextManager
    participant L as LLMClient
    participant S as ExecutionStats
    participant T as ToolRegistry
    participant M as SessionManager
    A->>M: get_or_create()
    M-->>A: 完整交互、摘要边界和证据快照
    A->>T: for_run，绑定证据，重置统计与判重
    A->>C: for_run，按 AgentConfig 创建内部压缩器和独立缓存
    A->>C: build_initial_messages，传入轮数上限、会话历史与当前输入
    C->>C: 构建系统消息，恢复摘要并追加当前输入
    C-->>A: 初始消息
    A->>R: run(spec)
    R->>T: get_definitions()
    T-->>R: 工具定义副本
    R->>C: build，第一轮输入
    C-->>R: 快照与本轮估算
    R->>L: chat_with_retry
    L->>L: chat，首次成功
    L-->>R: 请求工具，attempts=1
    R->>S: record_round
    R->>R: 追加 assistant 消息
    R->>T: execute_for_step，round_number=1
    T->>T: 批量执行，核对 ID，按需保存证据
    T-->>R: ToolResult
    R->>C: build_tool_messages，按需压缩单条结果
    C-->>R: 按请求顺序返回工具消息
    R->>R: 追加 tool 消息
    R->>T: get_definitions()
    T-->>R: 工具定义副本
    R->>C: build，第二轮输入含查询结果
    C-->>R: 快照与本轮估算
    R->>L: chat_with_retry
    L->>L: chat，连接失败，等待 1 秒
    L->>L: chat，超时，等待 2 秒
    L->>L: chat，成功
    L-->>R: 最终回答，attempts=3
    R->>S: record_round
    R->>R: 追加 assistant 消息
    R-->>A: AgentResult，final_answer
    A->>M: 合并新增交互，保存摘要和证据
    A->>S: 写入本次执行总耗时
```

这次调查共 **2 个逻辑轮次、4 次模型请求、2 次重试、1 次工具执行**。第二轮只构建一份快照，三次请求各取独立副本。两次失败请求的 Token 用量未知，`usage_complete` 为 `false`。[AgentRunner 单元测试](../tests/test_runner.py)还覆盖了两轮各重试一次的情况。总请求数相同，但每轮独立退避，所以两次都只等待 1 秒。

### 一次跨数据源调查示例

具体调用取决于问题、已启用的工具和现有证据。下表按模型提出的调用标识展示一种可能的顺序。

| 调用 ID | 工具 | 如何使用结果 |
| --- | --- | --- |
| `m1` | `list_metrics` | 以 `microsre_` 为前缀发现可用指标名。只在工具参数副本中补齐默认 `limit=50`，原始助手消息不变。 |
| `m2` | `query_prometheus` | 使用已发现的名称构造最近 5 分钟的范围查询，根据返回样本选择异常服务和实际时间窗口。 |
| `m3` | `query_loki` | 在该窗口查询相应服务的日志，提取 `trace_id`。缺少标识时可另行调用 `search_traces` 查找候选调用链。 |
| `m4` | `get_trace` | 结合有序 Span 和完整性标志核对依赖调用与错误传播。 |
| `m5`、`m6` | `get_containers`、`get_container_events` | 同轮核实相关容器的当前状态和覆盖异常前后的历史事件。即使 `m6` 先完成，也按 `m5`、`m6` 的顺序回填。 |

每个 `ToolCall` 对应一条 `tool` 消息。`ToolResult` 保留原 `tool_call_id`，成功时提供 `result`，失败时提供 `error_code` 和 `error`。普通工具批次中，单个工具失败不会阻止其他请求执行。

[Prometheus 离线测试](../tests/test_prometheus.py)覆盖只读请求与响应处理。[加载测试](../tests/test_prometheus_loader.py)覆盖配置及资源管理。[Loki 工具测试](../tests/test_loki.py)验证日志与聚合处理，[联合查询测试](../tests/test_loki_loader.py)验证从指标到日志的跨轮回填。[Tempo 联合查询测试](../tests/test_tempo_loader.py)核对从日志或搜索摘要进入调用链详情的两条路径。[Docker 联合查询测试](../tests/test_docker_loader.py)验证跨轮核对容器证据。下列测试另用 [FakeLLM 和 FakeTool](../tests/fakes.py) 或 `httpx.MockTransport` 从循环、SDK 和 CLI 三个入口核对消息配对，无需真实模型或监控服务。

```powershell
python -m pytest -v tests/test_agent_loop.py::test_payment_diagnosis_uses_log_returned_to_model
python -m pytest -v tests/test_openai_compatible.py::test_payment_investigation_with_function_calling
python -m pytest -v tests/test_openai_compatible.py::test_cli_investigates_payment_via_sdk
```

[真实模型集成测试](../tests/integration/test_llm_live.py)分别验证文本问答和工具调用，日志查询仍使用本地 `FakeTool`。两项测试默认跳过，只有显式传入 `--run-llm-live` 才会启用。配置和使用示例见 [README](../README.md#模型配置与文本问答)。

## 实验服务调用链

[微服务实验环境](LAB.md)位于独立的 [lab/](../lab/) 目录。Gateway 把结账和查单请求转给 Order。结账时 Order 先将订单写入 PostgreSQL，再通过 HTTP 请求 Payment 模拟支付。查单只读 PostgreSQL。三个 FastAPI 服务使用 `X-Request-ID` 关联每一跳的 JSON 日志。

Gateway、Prometheus、Tempo、Loki 和 Grafana 仅在宿主机回环地址发布端口。PostgreSQL 只加入 `orders`，Redis 只加入 `payments`。两个 Exporter（指标导出器）各自加入对应数据库的网络和内部网络 `monitoring`，均不向宿主机发布端口。Prometheus 在默认网络抓取应用，在 `monitoring` 抓取 Exporter，无需加入数据库网络。业务服务启动和处理请求都不依赖 Exporter。

Order 按可选的 `Idempotency-Key` 复用订单，Payment 用 Redis 按订单号临时去重。两者之间没有分布式事务。支付结果未知时订单保留 `pending`，允许同键手动重试。Redis 记录过期或丢失后，无法保证重试得到原支付号。详见[结账与重试](LAB.md#一次结账如何完成)。

### 可观测性数据流

```mermaid
flowchart LR
    subgraph Apps[实验服务]
        G[Gateway] -->|traceparent| O[Order]
        O -->|traceparent| P[Payment]
    end
    Apps -->|JSON 请求日志| S[stdout]
    Apps -->|OTLP HTTP| C[OpenTelemetry Collector]
    C -->|logs · OTLP HTTP| L[(Loki)]
    C -->|traces · OTLP gRPC| T[(Tempo)]
    M[(Prometheus)] -->|每 5 秒抓取 /metrics| Apps
    M -->|monitoring| PX[postgres-exporter:9187]
    M -->|monitoring| RX[redis-exporter:9121]
    PX -->|orders| PG[(PostgreSQL)]
    RX -->|payments| R[(Redis)]
    O -->|订单读写| PG
    P -->|支付回执| R
    A[Agent 只读工具] -->|list_metrics / query_prometheus| M
    A -->|query_loki| L
    A -->|search_traces / get_trace| T
    A -->|get_containers / get_container_events| E[本机 Docker CLI]
    D[Grafana] -->|PromQL| M
    D -->|LogQL| L
    D -->|trace_id| T
```

三个应用共用[请求中间件](../lab/services/common.py)。它在请求开始时匹配业务路由模板，结束时复用状态码和本跳耗时。健康检查、指标抓取和未匹配请求保留 stdout 日志，不进入业务指标、日志导出或追踪。

- [业务指标](LAB.md#prometheus-监控)以服务和路由模板为统计维度。只有直接捕获存储异常的服务才记录依赖错误。请求标识和追踪标识不进入指标标签。
- [数据库指标](LAB.md#数据库监控)与业务指标共用 Prometheus。Agent 用 `list_metrics` 和 `query_prometheus` 查询，无需数据库凭据。对照 Exporter 抓取状态 `up`、数据库可达性 `pg_up` 或 `redis_up` 和应用记录的依赖错误，区分采集故障与业务影响。
- [追踪](../lab/services/tracing.py)为业务入站请求创建 SERVER Span，为实际发生的下游 HTTP 和存储操作创建 CLIENT Span。HTTP 客户端把当前 CLIENT 的上下文注入 `traceparent`，下游从请求头恢复父子关系。并发请求在各自的上下文中执行。
- [日志](../lab/services/logs.py)复用写到 stdout 的同一条 JSON。此时 SERVER Span 已结束，导出时显式关联本跳 SERVER 上下文，使 OTLP 和日志正文中的 `trace_id`、`span_id` 一致。Loki 仅将资源属性 `service.name` 映射为索引标签 `service_name`，按请求或订单查询时再解析 JSON。

每个应用在 `lifespan` 中独立管理 `LoggerProvider` 和 `TracerProvider`。两种信号可分别关闭，各自后台批量导出。Collector 在内部网络接收 OTLP，用独立的发送队列和有限重试分别转发到 Loki 和 Tempo。故障持续时可能丢失记录，业务处理和 Prometheus 抓取仍可独立运行。

[Grafana](LAB.md#grafana-关联查询) 直接查询三个后端。先用指标确定服务、接口和异常时段，再从该时段的错误日志按 `trace_id` 跳到 Tempo。选中 Span 后，可按服务名和同一 `trace_id` 回查 Loki 中的本跳请求日志。[MicroSRE Databases](../lab/observability/grafana/dashboards/microsre-databases.json) 用同一 Prometheus 数据源展示数据库连接、事务、锁和内存等指标。

实验服务与 Agent 互不导入。Agent 通过宿主机回环地址查询 Prometheus、Loki 和 Tempo，默认端口分别为 `9090`、`3100` 和 `3200`，[独立演练示例](LAB.md#启动独立演练项目)使用 `19090`、`13100` 和 `13200`。可按[日志和调用链核对步骤](LAB.md#使用工具核对调用链)验证三类数据的关联。Docker 工具按项目名[查询容器状态与历史事件](LAB.md#核对容器状态和历史事件)。Agent 不读取 `lab/runs/` 的故障真值。

### 宿主机故障演练

[演练入口](../lab/scenarios/)在宿主机运行。每次只选择一个[固定场景](LAB.md#自动故障演练)，在已启动的独立项目中停止和恢复对应服务。Agent 无权调度这些操作。

```mermaid
flowchart LR
    S[演练调度] -->|项目与容器校验、启停指定服务| C[本机 Docker Compose]
    S -->|一次启动、结束时停止| T[流量生成器]
    T -->|结账和查单| G[实验 Gateway]
    T -->|请求起止、结果及跳过事件| R[分阶段统计]
    S -->|阶段边界和操作时间| R
    R --> J[终端汇总和本地 JSON 报告]
```

[调度器](../lab/scenarios/runner.py)通过 [Compose 模块](../lab/scenarios/compose.py)以参数列表异步调用 Docker CLI。命令执行期间[流量任务](../lab/traffic/runner.py)继续使用同一连接池、`run_id` 和订单池。正常阶段已有的订单在故障期间仍可作为查单样本。只有结账和查单都有样本且全部成功才允许注入。目标停止确认后开始故障计时，重新启动并通过健康检查后开始恢复计时。若在停机后异常退出，调度器会尝试恢复目标并回收流量任务。

流量任务以结构化回调上报请求结果。[报告模块](../lab/scenarios/report.py)用单调时钟区分稳定阶段和跨阶段请求，用 UTC 时间与 `request_id` 对照 Grafana。场景名称、实际注入目标及预期表现仅用于实验侧的记录和比较，不写入业务请求、日志、指标或 Span。
