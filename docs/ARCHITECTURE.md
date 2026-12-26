# MicroSRE 架构

## 入口和配置

仓库根目录的 [microsre/](../microsre/) 是隐式命名空间包。setuptools 从仓库根目录发现 `microsre` 和它的子包，构建结果包含 [`__main__.py`](../microsre/__main__.py)，不会打包同级的测试和文档。模块入口和 `microsre.cli:app` 脚本入口都启动 [cli 包](../microsre/cli/__init__.py)导出的同一个 Typer 应用。

[cli/app.py](../microsre/cli/app.py) 的根回调处理帮助和版本。只有 `ask` 在校验问题和参数后才读取配置、组装客户端和运行调查。

1. [config/loader.py](../microsre/config/loader.py) 按需读取当前工作目录的 `.env`，兼容 UTF-8 BOM。关闭变量插值，系统环境变量不能覆盖或补齐字段。
2. [config/agent.py](../microsre/config/agent.py) 的 `resolve_max_steps()` 优先采用正整数 `--max-steps`，其次读取 `AGENT_MAX_STEPS`，均未指定时使用 10。命令行已指定轮数时不校验被覆盖的文件值。
3. [config/llm.py](../microsre/config/llm.py) 的 `load_llm_settings()` 校验密钥、地址、模型名称、请求超时和重试次数。CLI 将配置交给 `OpenAICompatibleClient`，把轮数、重试次数、客户端和[系统提示词](../microsre/agent/prompts.py)传给 `AgentLoop`。普通问答不注册工具。只有 `ask --demo` 会调用 `collect_tools([DemoToolset()])`，向循环注入三个只读工具。**演示数据来自本地，问答仍会请求真实模型，可能产生费用。**
4. `ask` 在上下文管理器内调用 `run(question)`，退出时释放连接。最终答案写入标准输出，演示提醒、调查记录和错误写入标准错误。轮数用完仍无终答时以退出码 3 结束，不展示中间回答。

启用 `--verbose` 或 `-v` 时，[cli/display.py](../microsre/cli/display.py) 根据 `AgentResult` 按轮展示脱敏记录和统计。每轮独立按 `tool_call_id` 匹配请求与结果，避免跨轮复用标识时发生误配。

## 工具集的组装

[tools/toolset.py](../microsre/tools/toolset.py) 用 `Protocol` 定义 `Toolset` 接口。每个工具集提供名称 `name`、说明 `description` 和方法 `get_tools() -> Sequence[Tool]`。

`collect_tools(toolsets)` 按传入顺序将各组展开成一个工具元组，保留组内顺序和原工具实例。同一次组装中，工具集名称不能为空白或重复，即使组内没有工具也要检查。组内和跨组的工具重名都由 `ToolRegistry` 在注册时检查。传给模型的工具定义不包含工具集的名称和说明。

每个 [DemoToolset](../microsre/tools/demo/toolset.py) 实例创建一个 [DemoDataSource](../microsre/tools/demo/data.py)，供组内[三个工具](../microsre/tools/demo/tools.py)共享。重复调用 `get_tools()` 会返回原有工具，不同实例的工具和数据源彼此隔离。[microsre.tools.demo](../microsre/tools/demo/__init__.py) 保留 `ServiceName` 和 `create_demo_tools()`，后者每次调用都会创建独立的一组工具。相关用例见[工具集测试](../tests/test_toolset.py)。

## 演示调查的数据

演示时钟固定在 `2026-01-01T12:00:00Z`，可查询 `gateway`、`order`、`payment` 和 `redis`。每个服务在 0、2、5、8、15 分钟前各有一组样本，最近 5 分钟的样本出现异常。

- `query_logs` 返回日志，`query_metrics` 返回错误率和 P95 耗时。两者先按 `window_minutes` 回溯 1 至 60 分钟（含起点），再按时间倒序取至多 `limit` 条（1 至 100）。两项参数都默认为 10。
- `get_service_status` 只需服务名，返回固定演示时刻的状态和探测详情。

沿同一 `trace_id` 可以从网关的订单请求错误，追到订单服务收到的支付错误，再查到支付日志中的 `Redis connection refused`。Redis 数据来自独立的客户端连接探测，只能按时间关联。连接被立即拒绝时，探测耗时很短也可能伴随 100% 的失败率。这些样本无法说明 Redis 为何拒绝连接。

## 工具注册与查找

调用方用 `AgentLoop(llm, tools=[...])` 注入工具。每个循环实例持有一个 [ToolRegistry](../microsre/tools/registry.py)，多次调查复用同一份注册记录。注册中心按名称保存 `RegisteredTool`，只管理工具实例、模型定义和本地超时。

| 操作 | 行为 |
| --- | --- |
| `ToolRegistry(tools)`、`register(tool)` | 批量初始化和单个注册共用同一路径。拒绝空白名称和重复名称，超时与参数 Schema 校验全部通过后才写入字典。失败不会占用名称或覆盖已有记录。 |
| `list_names()` | 按注册顺序返回新的名称列表。 |
| `get(name)` | 返回包含原工具实例与本地超时的注册记录，不复制工具。未知名称返回 `None`，由 `ToolExecutor` 转为 `unknown_tool`。 |
| `get_definitions()` | 按注册顺序返回仅含名称、描述及参数 Schema 的定义副本。 |

[工具定义](../microsre/tools/base.py)由 `describe_tool()` 在注册时生成一次。`RegisteredTool.definition` 在读取时深拷贝定义，包括嵌套字典和列表。每次模型请求（含重试）都通过 `get_definitions()` 取得新副本，循环直接传给客户端。客户端改写参数默认值不会影响同轮重试、后续轮次或其他调查。

## Agent Loop 执行流程

每次 [AgentLoop.run()](../microsre/agent/loop.py) 都新建消息历史、[ExecutionStats](../microsre/agent/stats.py) 和 [ToolExecutor](../microsre/tools/executor.py)。循环通过 `ToolExecutor(registry, stats, clock)` 把注册中心、本次调查的统计对象和时钟交给执行器。

- `AgentLoop` 负责模型轮数、重试、Token 统计和消息历史。每次请求都把历史和工具定义的副本传给 [LLMClient](../microsre/llm/base.py)，保存完整的助手消息副本后，再依次调用 `executor.execute(call)`，将每个 `ToolResult` 写入一条 `tool` 消息。
- `ToolExecutor` 一次处理一个请求，记录工具请求和实际执行次数。内部的 `ConsecutiveCalls` 在同一次调查的各轮之间保留判重状态。执行器不调用模型，也不保存消息历史。

```mermaid
flowchart TD
    Start["创建消息历史、统计和 ToolExecutor"] --> Steps{"还有模型轮数？"}
    Steps -->|否| Stop["返回 max_steps，保留历史和统计"]
    Steps -->|是| Round["开始一轮，模型轮数加一"]
    Round --> Definitions["从 ToolRegistry 取得本次请求的工具定义副本"]
    Definitions --> Chat["发送请求，记录实际请求次数"]
    Chat --> Outcome{"请求成功？"}
    Outcome -->|否| Retry{"可恢复且还有重试次数？"}
    Retry -->|否| Error["抛出脱敏的模型异常"]
    Retry -->|是| Wait["指数退避，同一轮重发原历史"]
    Wait --> Definitions
    Outcome -->|是| Save["追加 assistant，累计已报告的 Token"]
    Save --> Calls{"有工具请求？"}
    Calls -->|否| Final["返回 final_answer 和统计"]
    Calls -->|是| Next["按顺序取一条工具请求"]
    subgraph Executor["ToolExecutor.execute(call)"]
        Lookup["请求次数加一，从 ToolRegistry 查找工具"] --> Check{"查找、参数校验和判重通过？"}
        Check -->|否| Failure["生成结构化错误"]
        Check -->|是| Tool["执行次数加一，按工具时限调用并计时"]
        Tool -->|成功| Result["返回带原调用标识的 ToolResult"]
        Tool -->|超时或异常| Failure
        Failure --> Result
    end
    Next --> Lookup
    Result --> Append["AgentLoop 按 tool_call_id 追加 tool 消息"]
    Append --> More{"本轮还有请求？"}
    More -->|是| Next
    More -->|否| Steps
```

## 执行控制与统计

### 轮数和重试

只有 `max_steps` 限制调查轮数，默认 10。每轮模型可以请求多个工具，即使最后一轮也要为每个请求回填一条结果。没有工具请求时返回 `final_answer`。若最后一轮仍有工具请求，全部处理完后返回 `max_steps`，`final_answer` 字段为 `None`。模型异常和用户中断沿异常路径处理。

`LLM_TIMEOUT_SECONDS` 只控制模型请求的网络超时，默认 30 秒，每次请求独立使用。`LLM_MAX_RETRIES` 控制每轮额外重试次数，默认 2 次，0 表示关闭。SDK 自动重试保持关闭。

- 连接失败、超时（包括 HTTP 408 和 504）、临时 429、500、502、503 可以重试。适配层根据错误码、错误类型及常见的额度不足提示区分临时限流和额度耗尽。
- 认证失败、配置错误、协议错误、额度耗尽和永久请求错误直接抛出。重试用完时抛出最后一次模型异常。
- 退避从 1 秒开始，每次翻倍。重试沿用同一轮历史和工具描述，助手消息只追加一次，已执行的工具不会重放。

### 工具执行与超时

注册中心调用 [`resolve_tool_timeout()`](../microsre/tools/base.py) 解析类或实例的 `timeout_seconds` 属性。缺省时取 `DEFAULT_TOOL_TIMEOUT_SECONDS`（30 秒），显式值必须是有限正数，布尔值也会被拒绝。工具参数 Schema 的顶层必须描述 JSON 对象，不能把 `timeout_seconds` 声明为字段或别名。模型传入未声明的超时字段会收到 `invalid_arguments`。

`ToolExecutor.execute(call)` 查到工具后，深拷贝原始参数，用工具的 Pydantic 模型严格校验类型、拒绝额外字段并补齐默认值。`ConsecutiveCalls` 比较工具名和按键排序的参数 JSON，忽略调用 ID。实际执行其他工具或换用另一组参数会重新计数。

执行器用单调时钟为单次工具执行计时，参数校验耗时只计入调查总耗时。普通 [Tool](../microsre/tools/base.py) 实现 `execute(arguments)`。支持超时的 `TimeoutAwareTool` 通过 `execute_with_timeout(arguments, timeout_seconds=...)` 将时限传给底层 I/O。同步函数阻塞期间无法强制中断，控制权交还后才能检查耗时并丢弃迟到的结果。

| 错误码 | 执行器的处理 |
| --- | --- |
| `unknown_tool` | 注册中心未找到该名称，跳过执行。 |
| `invalid_arguments` | 参数校验失败，只报告字段路径和错误类型。 |
| `duplicate_call` | 同名同参的工具已连续执行三次，拒绝后续重复请求。 |
| `tool_timeout` | 工具抛出 `TimeoutError`，或返回、报错时已达到时限。 |
| `execution_error` | 校验器或工具出现其他异常，只报告异常类型。 |

进入工具实现后，即使报错或超时也计入执行次数。例如连续四次请求同一查询，前三次均返回 `tool_timeout`，第四次直接返回 `duplicate_call`。共计 4 次请求、3 次执行，循环按各自的 `tool_call_id` 回填 4 条结果。执行器不捕获用户中断（`KeyboardInterrupt`）。

### 统计口径

`AgentResult` 保留模型轮数和工具请求数，`result.stats` 提供完整统计。工具请求次数、Token 消耗和调查耗时只用于观测。

| 字段 | 统计方式 |
| --- | --- |
| `model_call_count`、`model_request_count`、`retry_count` | 每轮首次请求计一轮。实际请求数包含初次请求和已发出的重试。 |
| `tool_call_count`、`tool_execution_count` | 前者包括所有请求。后者只统计通过查找、校验和判重后进入工具实现的次数。 |
| `usage`、`usage_complete` | 分别累计已报告的输入、输出和总 Token。未报告过的字段为 `None`，真实零值保留。任一请求失败或缺报时标记统计不完整。 |
| `elapsed_seconds` | 从 `run()` 开始到返回结果的单调时钟差，包含模型调用、退避和工具处理，不含 CLI 初始化与排版。 |

适配层从同一 HTTP 响应的原始 JSON 校验非负整数，避免 SDK 把布尔值或数字字符串转换为用量。下一轮历史不发送 `usage`。

[执行器测试](../tests/test_executor.py)直接验证单次工具调用和连续判重。[循环测试](../tests/test_execution.py)用 `FakeClock` 验证轮数、超时、配对与状态隔离，模拟传输测试核对重试时的消息历史和 HTTP 超时。

```powershell
python -m pytest -v tests/test_executor.py tests/test_execution.py
python -m pytest -v tests/test_openai_compatible.py::test_agent_retry_keeps_http_history_and_configured_timeout
```

## OpenAI 兼容客户端与 Function Calling

[OpenAICompatibleClient](../microsre/llm/openai_compatible.py) 实现 `LLMClient.chat`。用 `AgentLoop(llm=client)` 进行文本问答，用 `AgentLoop(llm=client, tools=[tool])` 提供工具。Function Calling 允许模型提出结构化调用请求，`AgentLoop` 将请求按顺序交给 `ToolExecutor`。

构造客户端时可以复用已校验的 `LLMSettings`，省略时才调用 `load_llm_settings()`。密钥用 `SecretStr` 保存，仅在初始化 SDK 时提取。导入模块、查看 CLI 帮助和版本、直接使用 `FakeLLM` 均无需模型配置。

客户端在 `chat` 中调用[协议转换模块](../microsre/llm/openai_protocol.py)构造请求并解析回复。每次请求复用同步 SDK 实例调用一次 `chat.completions.with_raw_response.create`，对同一响应调用 `parse()` 获取助手消息。`stream=False` 关闭流式输出，`max_retries=0` 关闭 SDK 重试。退出 `with` 时关闭连接池。

| 数据 | Chat Completions 与内部消息的转换 |
| --- | --- |
| 工具定义 | 每个 `ToolDefinition` 转成 `type="function"` 的工具，`function` 包含 `name`、`description` 和参数 JSON Schema（`parameters`）。有工具时设置 `tool_choice="auto"`，无工具时同时省略 `tools` 和 `tool_choice`。 |
| 助手回复 | 同时保留文本和按顺序返回的全部 `tool_calls`。将每个调用的 `id` 存入 `ToolCall.tool_call_id`，将 `function.arguments` 从 JSON 字符串解析为对象。没有工具请求时必须提供非空文本。 |
| 下一轮历史 | 保留 `system`、`user` 和 `assistant` 消息，重新将工具参数编码为 JSON 字符串。每条 `tool` 消息用 `tool_call_id` 关联原请求，`content` 是完整 `ToolResult` 的 JSON 字符串。发送前按标识检查每个请求与结果是否一一配对。 |

[模型异常](../microsre/llm/exceptions.py)统一继承 `LLMError`，涵盖配置、认证、连接、超时、限流、服务和协议错误。旧版 `function_call` 触发 `LLMUnsupportedToolError`。响应结构无效、参数无法解析为 JSON 对象、同轮调用 ID 重复，或服务标明工具调用被截断或过滤时，适配层抛出 `LLMInvalidResponseError`，整批工具都不会执行。

上述协议错误直接交给调用方，不转发原始请求头、响应正文或 SDK 异常文本。若参数已是对象但不符合具体工具的约束，执行器返回 `invalid_arguments`，模型可以在下一轮调整参数。

## 模型与工具交互时序

下图展示[客户端离线测试](../tests/test_openai_compatible.py)中的两轮支付调查。测试通过 `httpx.MockTransport` 模拟模型服务，检查 SDK 实际发出的 HTTP 请求，用 `FakeTool` 提供支付日志。

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant A as AgentLoop
    participant E as ToolExecutor
    participant R as ToolRegistry
    participant C as OpenAICompatibleClient
    participant M as MockTransport
    participant T as FakeTool
    Caller->>A: 创建循环，传入客户端和 FakeTool
    A->>R: 注册工具，校验并缓存定义与超时
    Caller->>A: run(question)
    A->>E: 创建本次调查的执行器，传入 registry、stats、clock
    A->>R: get_definitions()
    R-->>A: 工具定义副本
    A->>C: chat(初始历史，工具描述)
    C->>M: 通过 SDK 发送消息、tools 和 tool_choice
    M-->>C: 请求 query_logs，调用标识 pay-7
    C-->>A: 返回含 ToolCall 的 Message
    A->>A: 保存含工具请求的 assistant 消息
    A->>E: execute(call)
    E->>R: get("query_logs")
    R-->>E: RegisteredTool
    E->>E: 校验参数副本、补齐默认值并判重
    E->>T: execute，service=payment，limit=10
    T-->>E: Redis connection refused
    E-->>A: ToolResult，tool_call_id 为 pay-7
    A->>A: 追加 tool 消息，tool_call_id 为 pay-7
    A->>R: get_definitions()
    R-->>A: 新的工具定义副本
    A->>C: chat(含请求和结果的完整历史，工具描述)
    C->>C: 检查调用配对，序列化参数与 ToolResult
    C->>M: 通过 SDK 发送完整历史及工具定义
    M-->>C: assistant 文本，无工具请求
    C-->>A: 返回含最终回答的 Message
    A->>A: 保存 assistant 消息
    A-->>Caller: AgentResult
```

每个 `ToolCall` 对应一条 `tool` 消息。消息中的 `tool_result` 沿用 `ToolCall.tool_call_id`，用 `status` 标记状态。成功时提供 `result`，失败时提供 `error_code` 和 `error`。单个请求失败后，循环仍按顺序处理本轮其余请求。

上例中模型只指定了 `service`。执行器仅在参数副本中补齐默认值 `limit=10`，第二轮历史中的原始请求仍不含 `limit`。

[循环离线测试](../tests/test_agent_loop.py)直接注入 [FakeLLM 和 FakeTool](../tests/fakes.py)，由 `FakeLLM` 根据第二轮实际收到的日志决定回复。测试核对内部消息中的调用标识 `pay-7` 和对应的 Redis 日志。客户端测试还会核对第二轮 HTTP 请求中的调用标识和工具结果。第三项测试从 `ask --demo` 进入，用本地演示工具和模拟 HTTP 响应验证整个流程。三项测试均可在仓库根目录离线运行。

```powershell
python -m pytest -v tests/test_agent_loop.py::test_payment_diagnosis_uses_log_returned_to_model
python -m pytest -v tests/test_openai_compatible.py::test_payment_investigation_with_function_calling
python -m pytest -v tests/test_openai_compatible.py::test_cli_demo_investigates_payment_via_sdk
```

[真实模型集成测试](../tests/integration/test_llm_live.py)分别验证文本问答和工具调用，日志查询仍使用本地 `FakeTool`。两项测试默认跳过，只有显式传入 `--run-llm-live` 才会启用。配置和使用示例见 [README](../README.md#模型配置与文本问答)。
