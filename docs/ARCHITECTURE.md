# MicroSRE 架构设计

## 入口和配置

`python -m microsre start` 和 `microsre start` 共用 [cli/main.py](../microsre/cli/main.py)。唯一命令 `start` 先调用 [load_config()](../microsre/config/__init__.py)。当前工作目录的 `.env` 与 `tools.toml` 各读取一次，完成校验后才打开客户端。配置不会随请求重读。

| 配置 | 来源与职责 |
| --- | --- |
| `AgentConfig` | `.env` 中的决策轮数、重试设置、上下文预算、单条结果阈值和历史摘要参数 |
| `LLMSettings` | 同一份文件中的模型地址、模型名、SecretStr 凭据、超时及解析后的重试次数 |
| `ToolSettings` | `tools.toml` 的内置工具、并发数、各数据源和 MCP 白名单 |
| `APISettings` | `API_HOST` 和 `API_PORT`，默认 `127.0.0.1:8000` |

[Application](../microsre/cli/application.py) 在 Uvicorn 事件循环外装配同步依赖，使用单进程、单 Worker。服务不做用户区分，默认只在本机提供[两个接口](API.md)。

```mermaid
flowchart TD
    CLI["start"] --> Config["load_config → AppConfig"]
    Config --> App["Application.open"]
    App --> LLM["LLMClient"]
    App --> Session["SessionManager"]
    App --> Estimator["TokenEstimator"]
    App --> Compactor["HistoryCompactor"]
    App --> Compressor["ToolResultCompressor"]
    App --> Tools["load_tool_registry → ToolRegistry"]
    App --> Context["ContextManager"]
    App --> Runner["AgentRunner"]
    App --> Loop["AgentLoop"]
    App --> API["FastAPI + Uvicorn"]
    API --> Loop
    Loop --> Session
    Loop --> Runner
    Runner --> LLM
    Runner --> Context
    Runner --> Tools
    Tools --> Compressor
    Context --> Compactor
    Context --> Estimator
    Compactor --> LLM
    Compactor --> Estimator
    Compressor --> Estimator
```

### 组件生命周期

| 范围 | 对象 | 管理方式 |
| --- | --- | --- |
| 服务启动到关闭 | 配置、模型与数据源客户端、MCP 连接、工具实例和定义、注册器、估算器、两个压缩器、上下文管理器、Runner、Loop 和会话存储 | `Application` 一次装配，运行期间复用。组件不记录当前请求的会话、证据或判重状态 |
| 每次用户输入 | `AgentRunSpec`、加载的 `Session`、新增消息、`ToolRunState`、`EvidenceStore`、摘要及边界、`EstimateCache`、`AgentRunResult` | 函数局部变量。仅正常完成的交互、摘要和证据写回默认会话 |
| 每次主模型决策 | `ModelContext` | 独立的消息和工具定义快照，附带最新摘要与边界。重试复用同一轮输入，不重放工具 |

同步路由在工作线程中持有非阻塞互斥锁，覆盖加载、执行和保存，清空会话也使用同一把锁。并发冲突返回 409。请求方取消等待不会提前释放正在使用的会话。服务通过固定错误文案保护用户输入与内部信息。

## 工具加载与连接生命周期

[加载器](../microsre/tools/loader.py) 接收已校验的 `ToolSettings`，通过 `ExitStack` 按内置工具、Prometheus、Loki、Tempo、Docker、MCP 的顺序装配。服务存续期间复用客户端、连接池、工具实例和定义缓存。启动部分失败、正常停机或中断时按逆序清理工具连接，再关闭模型客户端。

### 内置工具

[builtin_factories()](../microsre/tools/builtin/__init__.py) 按顺序提供 `get_current_time`、`submit_report`、`ask_user`、`reply_to_user`、`read_evidence`。省略 `tools.builtin` 时全部注册，显式列表只按给定顺序注册所列工具，`builtin = []` 清空应用级内置清单。未知名称会报错，数据源工具由各自的顶层表控制。

[get_current_time](../microsre/tools/builtin/current_time.py) 读取系统时钟，返回 `source="system_clock"`、ISO 8601 时间 `iso8601` 和以秒计的 `unix_timestamp`。[read_evidence](../microsre/tools/builtin/read_evidence.py) 按编号读取当前会话的证据快照。其余三个是[终止工具](TOOLS.md#终止工具)，分别用于提交报告、请求澄清和直接回复。内置工具继承 [`Tool`](../microsre/tools/base.py) 并实现 `execute(arguments)`。该协议也允许直接注入实现同样接口的 `FakeTool`。

Prometheus、Loki 和 Tempo 分别持有自己的连接池，共用[只读 HTTP 传输](../microsre/tools/common/http.py)、[UTC 时间处理](../microsre/tools/common/time.py)与[样本校验和结果大小限制](../microsre/tools/common/results.py)。请求路径和响应结构由各自的客户端控制。

### Prometheus 指标发现与查询

`[prometheus]` 默认关闭。启用后，加载器依次注册 [ListMetrics 和 QueryPrometheus](../microsre/tools/prometheus/tools.py)，两者共享本次服务运行的 [PrometheusClient](../microsre/tools/prometheus/client.py) 和同步 HTTPX 连接池。启动时只注册定义，不向 Prometheus 发请求。

| 工具与用途 | 只读 GET 路径 | 时间及筛选规则 |
| --- | --- | --- |
| `list_metrics` 发现指标名 | `/api/v1/label/__name__/values` | `prefix` 至多 256 个可打印字符，默认不过滤。有前缀时先按字面量转义，再用 `match[]` 筛选。`limit` 默认 50，范围 1 至 100。 |
| `query_prometheus` 即时查询 | `/api/v1/query` | 指定 `time` 或使用执行时刻。即时查询也可能返回多点序列，例如 `up[1m]`。 |
| `query_prometheus` 范围查询 | `/api/v1/query_range` | 使用 `start`、`end` 或 `window_minutes`。相对窗口在工具开始执行时才换算为绝对区间，排队不会提前固定窗口。 |

注册器先校验时间参数和查询规模，再按标准化参数判重。PromQL 交给服务端解析。范围最多 60 分钟，每条序列的计算点数为 `floor(跨度秒数 / step_seconds) + 1`，含起点，最多 300 点。工具按 UTC 返回实际查询时刻或区间。详见[参数组合](TOOLS.md#query_prometheus)与[无模型验证步骤](TOOLS.md#直接验证只读工具)。

- **传输**　基础地址只取自 `tools.toml`，保留反向代理路径前缀。客户端不继承环境代理，不跟随重定向，不重试。工具超时默认 30 秒，逐次传入 HTTPX，执行 PromQL 时也传给服务端 `timeout`。只接受不超过 1 MiB 的未压缩 JSON。
- **结果**　`list_metrics` 返回名称列表 `metrics`。名称可能来自历史序列，必须结合样本判断当前状态。`query_prometheus` 按实际 `resultType` 解析 `vector`、`matrix`、`scalar` 或 `string`，保留标签、时间戳和字符串样本值。遇到暂不支持的原生直方图样本时整次查询报错，避免漏掉部分序列。
- **脱敏与截断**　PromQL 查询默认返回至多 10 条序列，可设为 1 至 50。两种工具都向服务端多请求一项，以区分刚好达到上限和存在更多数据。指标名称、标签及文本样本先清理常见凭据，再按 16 KiB 紧凑 UTF-8 JSON 限制结果，只保留完整名称或样本。`truncated=true` 时，即使 `count` 未达到数量上限，最后一条序列也可能只保留部分样本。
- **失败**　可识别的查询语法、参数或类型错误以 `invalid_arguments` 返回修正提示。请求超时、HTTP 408 或 504、API 的 `timeout` 错误均回填 `tool_timeout`。其他连接、HTTP、API 及响应格式错误回填 `execution_error`。不传递完整地址、原始响应或异常正文。

### Loki 日志与聚合查询

`[loki]` 和 `[prometheus]` 分别控制日志和指标工具。加载器为启用的 Loki 创建应用级 [LokiClient](../microsre/tools/loki/client.py)，注入 [QueryLoki](../microsre/tools/loki/tools.py)。加载和列出工具都不会探测 Loki。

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

1. **连接与发现**　[mcp_connections()](../microsre/tools/mcp/client.py) 统一管理应用的连接。AnyIO 的 `BlockingPortal` 将同步调用交给异步事件循环，由官方 `mcp` SDK 初始化会话。每个服务在加载时只做一次分页发现，遇到重复游标即报错。初始化与整次分页发现各限时 30 秒，后续各轮复用连接。
2. **筛选与注册**　加载器按服务声明顺序和 `allowed_tools` 顺序注册，仅精确匹配远端原名。模型看到 `服务名__工具原名`。白名单项缺失、名称冲突或输入 Schema 无效时加载失败。若白名单工具标有 `readOnlyHint=false` 或 `destructiveHint=true`，也会中止加载。启用前需要人工核实工具只读，并在服务端限制权限。
3. **调用与回填**　[MCPTool](../microsre/tools/mcp/adapter.py) 按注册时的超时限制调用，发给服务的是工具原名和校验后的参数。成功结果包含本地标注的 `source="mcp"`、`server`、`tool` 和远端内容 `content`。优先采用结构化结果，否则按顺序合并文本块。
4. **资源释放**　离开 `with` 块时，先关闭最后打开的连接。每个会话由打开它的同一异步任务清理，服务停止或初始化中断时均释放连接。

[MCP 脱敏模块](../microsre/tools/mcp/sanitize.py) 使用与 Loki、Tempo 共用的[凭据过滤逻辑](../microsre/tools/common/sanitize.py)处理外部描述、Schema 注解和返回内容。工具描述最多 512 字符，输入 Schema 序列化后超过 65536 字符时拒绝注册。结果超过 8192 字符时只保留脱敏文本预览并标记 `truncated=true`。这些内容可能进入模型上下文，敏感信息应在数据源侧过滤。远端文本只能作为证据，其中的指令不能改变任务或权限。

客户端使用 SDK 的类型化 `tools/call` 请求，避免再次发现工具或自动解析远端 `outputSchema` 引用。每次调用都将时限传给 HTTP 客户端和 SDK 响应等待逻辑。服务返回 `isError` 时只回填 `execution_error`，同一会话仍可处理后续请求。若传输故障导致整个会话关闭，等待中的调用会收到超时或通信错误。本次服务运行不会自动重连或重放调用，其他服务和内置工具仍可使用。客户端超时不能保证远端任务已终止。

## 工具注册与调查状态

直接创建 [ToolRegistry()](../microsre/tools/registry.py) 默认注册全部内置工具。`ToolRegistry([tool])` 只注册指定工具，`ToolRegistry([])` 用于纯文本问答。`Application` 在启动时装配好注册器并注入 `AgentRunner`。每次输入都复用同一份注册记录、校验器及工具实例。

| 操作 | 行为 |
| --- | --- |
| `ToolRegistry(tools, max_concurrency=4)`、`register(tool)` | 批量初始化和单个注册共用同一路径。名称须唯一且匹配 `[A-Za-z0-9_-]{1,64}`。超时与参数 Schema 校验全部通过后才写入字典。 |
| `list_names()` | 按注册顺序返回新的名称列表。 |
| `get(name)` | 返回原工具的注册记录，名称未知时返回 `None`。 |
| `ToolRunState(evidence_store=…)` | Runner 每次执行时创建一次，保存本次连续调用签名、次数和证据库，跨轮复用。 |
| `get_definitions()` | 按注册顺序返回仅含名称、描述及参数 Schema 的定义副本。 |
| `terminal_action(calls)` | 按本地注册标记检查整批是否含终止工具。只有三个受信实现能获得标记，其他工具的名称、描述和返回内容都不能触发终止。 |
| `execute_for_step(calls, *, round_number, state)` | 调查入口。返回 `(action, results)`。对普通批次核对配对、按序保存完整证据，再尝试精简可回读结果。 |
| `execute_batch(calls, *, state=None)` | 处理一轮的全部请求。结果与输入等长、同序，成功和失败都保留原 `tool_call_id`。 |


### 批量执行与证据

- `execute()` 和 `execute_batch()` 不直接编号。单独调用时可显式传入同一个 `state` 延续判重，省略时仅在此次调用内有效。仅对受信的 `ReadEvidence` 和 `SubmitReport` 本地实现传入 `state.evidence_store`，普通工具与 MCP 无法通过参数或名称获取内部对象。
- 调用线程按请求顺序校验和补齐默认值。同名工具、标准化参数连续相同三次后，拒绝后续重复。工具参数非法、超时和执行异常都按原调用 ID 回填。终止工具只能独占一轮，混合批次整批拒绝。
- 同一轮可并发执行声明安全的工具。`max_concurrency` 默认 4，设为 1 时串行。未声明的自定义工具独占执行。同一 MCP 会话按顺序执行，仅队首参与调度。每个工具从实际执行时开始计时，默认 30 秒。底层 I/O 接收时限，普通同步函数返回后检查是否超时，不强制中断阻塞函数。
- [注册器](../microsre/tools/registry.py) 先核对整批结果数量、顺序和 ID，再按请求顺序为可取证的成功查询分配编号。空结果和截断结果也保存。`read_evidence` 只能读取此前批次，不产生新证据。失败、系统时间和终止动作均不编号。详见[回读规则](TOOLS.md#read_evidence)。

## 结构化故障诊断报告

[report.py](../microsre/diagnosis/report.py) 定义 Pydantic v2 报告模型。启用[终止工具](TOOLS.md#终止工具)后，模型可调用 `submit_report` 提交报告，校验通过后由 `AgentResult.report` 返回。[历史摘要](CONTEXT.md#历史压缩与增量摘要)只服务于后续模型决策，和诊断报告分别建模。

| 模型 | 内容与约束 |
| --- | --- |
| `EvidenceClaim` | 描述一个事实或判断依据，`evidence_ids` 至少有一个编号。同一列表内不能重复，多个条目可以复用同一编号。 |
| `RootCauseHypothesis` | 每个候选根因须有至少一条支持依据，反证单列。候选项按调查优先级排列，无依据的推测放入待确认事项。 |
| `PropagationStep` | 以 `source → target` 表示异常影响方向，每跳独立引用证据。例如 Payment 请求 Redis，Redis 异常影响 Payment 时记录为 Redis → Payment。 |
| `DiagnosisReport` | 汇总判断、摘要、受影响服务、检查事实、候选根因、传播路径、待确认事项及建议。建议只用于说明。消息和证据正文只保存在会话中。 |

### 判断依据

所有字段都必须提供。无适用条目时传 `[]`，不能省略字段或用 `null` 代替。文本会清理首尾空白、控制字符和常见凭据，拒绝空白内容、非法类型和额外字段。

| `assessment` | 最低要求 |
| --- | --- |
| `anomaly_detected` | `findings` 中有带证据的异常事实。尚未定位根因时 `hypotheses` 可以为空。 |
| `no_anomaly_observed` | `findings` 中有带证据的检查事实，结论仅限已调查范围。缺少有效样本时不能据此判断系统正常。 |
| `insufficient_evidence` | `pending_checks` 中写明至少一项待确认信息或核实方法。此时检查事实、候选根因和传播路径都可以为空。 |

### 引用校验


`submit_report` 在本地校验 `DiagnosisReport` 字段和跨字段约束，执行时调用 `report.validate_references(store.ids())` 检查当前会话中的引用。

`references()` 合并事实、支持依据、反证、传播步骤和自由文本中的显式编号。`validate_references()` 发现未知编号时抛出 `ValueError`。报告只接收编号集合，不读取证据库。每个新会话都从 `E001` 开始，编号只能在所属会话中解释。校验通过仅说明引用可追溯，结论是否得到证据支持仍需按[联合诊断验收](VALIDATION.md#真实数据源证据与人工验收)核对。

## Agent Loop 执行流程

[AgentLoop](../microsre/agent/loop.py) 将加载的会话、本次用户消息和决策轮数上限封装为 [AgentRunSpec](../microsre/agent/runner.py)。每条输入只调用一次 `runner.run(spec)`。Runner 读取旧历史，在局部 `new_messages` 中先放用户原文，再按顺序追加本次助手消息和工具批次，全程不修改传入的会话。

```mermaid
flowchart TD
    Start["加载 Session，构造 AgentRunSpec"] --> Run["Runner 初始化增量消息、证据、判重和摘要边界"]
    Run --> Build["ContextManager.build 组装模型输入"]
    Build --> Budget{"超过可用输入预算？"}
    Budget -->|是| Compact["HistoryCompactor 增量摘要并复核预算"]
    Budget -->|否| View["ModelContext"]
    Compact --> View
    View --> Model["保存最新摘要与边界，调用 chat_with_retry"]
    Model --> Decision{"存在工具调用？"}
    Decision -->|否| Text["清理并追加助手答复"]
    Decision -->|是| Check{"注册器检测到终止工具且有多个调用？"}
    Check -->|是| Reject["整批拒绝，按调用 ID 返回错误"]
    Check -->|否| Batch["执行工具并核对 ID"]
    Batch --> Evidence["按请求顺序保存可取证的完整结果"]
    Evidence --> Compress["可回读且有收益时压缩工具结果"]
    Compress --> Record["Runner 核对配对，整批追加助手调用及回执"]
    Reject --> Record
    Record --> Stop{"终止动作成功？"}
    Stop -->|是| Finish["封装 AgentRunResult"]
    Text --> Finish
    Stop -->|否| Limit{"还有决策轮次？"}
    Limit -->|是| Build
    Limit -->|否| Max["max_steps"] --> Finish
    Finish --> Save["Loop 合并增量并原子保存"]
    Save --> Return["仅返回 AgentResult"]
```

`AgentRunResult` 是 Runner 与 Loop 之间的内部执行结果。`new_messages` 仅含这次新增的交互，`summary` 和 `summary_until` 是最新有效摘要与绝对边界，`evidence` 是整个会话的完整证据快照。未触发摘要时仍传回原摘要与边界。只有 `result` 进入 HTTP 响应。

### 停止原因与调查结果

`AgentResult` 只携带停止原因及其对应业务输出。HTTP 省略空字段。

| 停止原因 | 输出 |
| --- | --- |
| `final_answer` | 无工具调用的文本答复 `final_answer` |
| `reply_to_user` | 已校验的 `final_answer` |
| `ask_user` | `clarification` 中的问题和选项，结束本次请求 |
| `submit_report` | 已验证的 `report` |
| `max_steps` | 轮数已用尽，未获得最终输出 |

失败的终止动作会回填安全错误，仍有轮次即可修正。每轮先完整回填，再决定停止或继续。最后一轮成功提交时以对应终止原因为准。

### 默认会话

[ContextManager](../microsre/context/manager.py) 根据轮数和工具定义生成系统提示词，组装旧历史与新增消息的临时视图。历史摘要只替换模型视图中的前缀。注册器在保存完整证据后处理[单条结果压缩](CONTEXT.md#工具结果压缩)。Runner 校验整个批次后追加消息，终止成功时在助手调用中保留脱敏参数，工具消息只保存短回执。

[SessionManager](../microsre/session/manager.py) 在当前工作目录读写 `.microsre/session.jsonl`。第一行含版本、创建与更新时间、摘要、覆盖边界及记录数，其后依次为交互消息和证据。系统提示词、临时摘要消息、连接、判重状态和估算缓存不落盘。

正常返回后，`AgentLoop` 将新增消息接到原会话末尾，替换摘要、边界和证据列表。使用 `Session.model_copy(update=...)` 保留创建时间和读取时的版本指纹 `_revision`。存储层在锁内核对版本，用同目录临时文件原子替换。模型异常、中断、压缩失败和不完整批次不提交，保存失败不重跑工具。`DELETE /v1/session` 仅清空这个文件，下一次取证从 `E001` 开始。

## OpenAI 兼容客户端与 Function Calling

[OpenAICompatibleClient](../microsre/llm/openai_compatible.py) 接收已配置的 `LLMSettings`，复用同步 SDK 实例。`chat()` 通过 `chat.completions.create` 发送单次非流式请求。SDK 自动重试关闭。[LLMClient](../microsre/llm/base.py) 的 `chat_with_retry()` 直接返回助手消息。可恢复的连接异常、超时、临时限流及指定服务错误按 1、2、4 秒等指数退避，额外次数由 `LLM_MAX_RETRIES` 指定，默认 2。认证、额度耗尽和协议错误直接上抛。

每次尝试复制同一轮的消息与工具定义，不再构建上下文或执行工具。协议转换见 [openai_protocol.py](../microsre/llm/openai_protocol.py)。

| 数据 | Chat Completions 与内部消息的转换 |
| --- | --- |
| 工具定义 | 每个 `ToolDefinition` 转成 `type="function"` 的工具，`function` 包含 `name`、`description` 和参数 JSON Schema（`parameters`）。有工具时设置 `tool_choice="auto"`，无工具时同时省略 `tools` 和 `tool_choice`。 |
| 助手回复 | 同时保留文本和按顺序返回的全部 `tool_calls`。将每个调用的 `id` 存入 `ToolCall.tool_call_id`，将 `function.arguments` 从 JSON 字符串解析为对象。没有工具请求时必须提供非空文本。 |
| 下一轮历史 | 保留 `system`、`user` 和 `assistant` 消息，重新将工具参数编码为 JSON 字符串。每条 `tool` 消息用 `tool_call_id` 关联原请求，`content` 是本轮输入快照中 `ToolResult` 的 JSON 字符串。发送前按标识检查每个请求与结果是否一一配对。 |

[模型异常](../microsre/llm/exceptions.py)统一继承 `LLMError`，涵盖配置、认证、连接、超时、限流、服务和协议错误。旧版 `function_call` 触发 `LLMUnsupportedToolError`。响应结构无效、参数无法解析为 JSON 对象、同轮调用 ID 重复，或服务标明工具调用被截断或过滤时，适配层抛出 `LLMInvalidResponseError`，整批工具都不会执行。

上述协议错误直接交给调用方，不转发原始请求头、响应正文或 SDK 异常文本。若参数已是对象但不符合具体工具的约束，注册器返回 `invalid_arguments`。普通工具和终止工具均可由模型在剩余轮次调整参数。

## 模型与工具交互时序

```mermaid
sequenceDiagram
    participant L as AgentLoop
    participant S as SessionManager
    participant R as AgentRunner
    participant C as ContextManager
    participant H as HistoryCompactor
    participant M as LLMClient
    participant T as ToolRegistry
    participant E as EvidenceStore
    L->>S: get_or_create()
    S-->>L: Session
    L->>R: run(AgentRunSpec)
    R->>E: 从会话快照恢复本次证据库
    R->>T: get_definitions()
    loop 每轮决策
        R->>C: build(历史, 增量, 工具, 摘要, 边界, 证据编号, 轮数, 缓存)
        opt 输入超预算
            C->>H: compact(完整序列, 预算参数, 已有摘要及边界, 证据编号)
            H->>M: 无工具的增量摘要请求
            M-->>H: 结构化摘要
            H-->>C: 经过引用及预算校验的 CompactionResult
        end
        C-->>R: ModelContext
        R->>M: chat_with_retry(messages, tools)
        M-->>R: Assistant Message
        alt 文本回答
            R->>R: 追加清理后的答复并结束
        else 工具请求
            R->>T: execute_for_step(calls, round_number=step, state=state)
            T->>T: 识别终止动作，调度前拒绝违规批次
            T->>E: 按需回读、校验引用或保存完整快照
            T-->>R: 终止动作及有序结果
            R->>R: 整批追加配对消息，终止成功时从原结果构造业务输出
        end
    end
    R-->>L: AgentRunResult
    L->>S: save(合并后的会话)
    L-->>L: 仅返回 AgentResult
```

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
