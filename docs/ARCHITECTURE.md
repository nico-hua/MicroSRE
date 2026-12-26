# MicroSRE 架构

## 从 CLI 发起问答

[命令行入口](../src/microsre/cli.py)通过 Typer 根回调处理帮助和版本。只有执行 `ask` 才需要创建 `OpenAICompatibleClient`。

1. `ask` 校验问题和选项，调用 [`load_execution_limits`](../src/microsre/config.py) 读取当前工作目录 `.env` 的执行限制。轮数优先采用 `--max-steps`，其次读取 `AGENT_MAX_STEPS`，两者均未指定时使用 10。
2. 命令将客户端、[SRE 系统提示词](../src/microsre/prompts.py)和执行限制传给 `AgentLoop`，调用 `run(question)`。普通问答不提供工具。指定 `--demo` 时，`create_demo_tools()` 提供三个只读工具。**演示工具读取本地模拟数据，问答仍会请求真实模型，可能产生费用。**
3. `ask` 只把最终答案写入标准输出。演示提醒、调用记录和错误写入标准错误。若预算耗尽，命令提示真实的停止原因并以退出码 3 结束，不输出中间回答。

启用 `--verbose` 或 `-v` 时，[展示模块](../src/microsre/display.py)在收到 `AgentResult` 后按轮回放脱敏记录，汇总模型与工具调用次数、总耗时和停止原因。每轮独立按 `tool_call_id` 匹配请求与结果，避免跨轮复用标识时发生误配。执行过程中不实时推送记录。

## 演示调查的数据

[演示工具](../src/microsre/tools/demo.py)把时钟固定在 `2026-01-01T12:00:00Z`，可查询 `gateway`、`order`、`payment` 和 `redis`。每个服务在 0、2、5、8、15 分钟前各有一组样本，最近 5 分钟的样本出现异常。

- `query_logs` 返回日志，`query_metrics` 返回错误率和 P95 耗时。两者先按 `window_minutes` 回溯 1 至 60 分钟（含起点），再按时间倒序取至多 `limit` 条（1 至 100）。两项参数都默认为 10。
- `get_service_status` 只需服务名，返回固定演示时刻的状态和探测详情。

沿同一 `trace_id` 可以从网关的订单请求错误，追到订单服务收到的支付错误，再查到支付日志中的 `Redis connection refused`。Redis 数据来自独立的客户端连接探测，只能按时间关联。连接被立即拒绝时，探测耗时很短也可能伴随 100% 的失败率。这些样本无法说明 Redis 为何拒绝连接。

## Agent Loop 执行流程

[AgentLoop](../src/microsre/agent/loop.py) 接收模型、工具、系统提示词和可选的 [ExecutionLimits](../src/microsre/agent/budget.py)。未提供限制时使用默认值。兼容参数 `max_steps` 可以单独覆盖轮数。每次 `run(question)` 新建消息列表、计时器、[ExecutionStats](../src/microsre/agent/stats.py) 和连续调用记录，复用同一实例不会跨调查累积。

执行循环通过 [LLMClient](../src/microsre/llm/base.py) 和 [Tool](../src/microsre/tools/base.py) 两个 Protocol 调用模型和工具，构造时拒绝同名工具。每次请求都传入历史和工具描述的副本，收到的助手消息也单独复制。只有整轮响应解析成功后才追加一次助手消息。

```mermaid
flowchart TD
    Start["创建本次执行状态，初始化 system 和 user 消息"] --> Budget{"还有调查预算和模型轮数？"}
    Budget -->|否| Stop["记录停止原因，保留历史和统计"]
    Budget -->|是| Chat["开启一轮，按剩余时限请求模型"]
    Chat --> Outcome{"请求结果"}
    Outcome -->|出错| Retry{"可恢复且有重试额度？"}
    Retry -->|否| Error["抛出脱敏的模型异常"]
    Retry -->|是| Wait["按剩余时间限制退避等待"]
    Wait --> Time{"仍有时间？"}
    Time -->|否| Stop
    Time -->|是| Again["同一轮重发原历史，重新限制超时"]
    Again --> Outcome
    Outcome -->|收到回复| Save["追加 assistant，累计已报告用量"]
    Save --> Calls{"有工具请求？"}
    Calls -->|否| Answer{"收到回答时未超时？"}
    Answer -->|是| Final["返回最终回答，停止原因为 final_answer"]
    Answer -->|否| Stop
    Calls -->|是| Next["取下一条请求，检查共享预算并记录请求数"]
    Next --> Allowed{"有时间、Token 和工具额度？"}
    Allowed -->|否| Block["生成 budget_exceeded"]
    Allowed -->|是| Tool["查找、校验、判重，允许时串行执行并检查超时"]
    Block --> Append["按原 tool_call_id 追加 tool 成功或错误结果"]
    Tool --> Append
    Append --> More{"本轮还有请求？"}
    More -->|是| Next
    More -->|否| Budget
```

## 执行预算与恢复

### 预算生效时机

| 限制 | 默认值 | 检查与停止行为 |
| --- | --- | --- |
| `max_steps` | 10 | 新一轮之前检查。最后一轮仍能按其他预算处理工具，若未获得回答则返回 `max_steps`。 |
| `max_tool_calls` | 30 | 每个工具请求占用一个处理名额，包含未知工具、参数错误和被判重的请求。用完即停止新调度，返回 `max_tool_calls`。 |
| `max_total_tokens` | 不限 | 每次收到回复后按已报告的 `total_tokens` 检查。达到或超过阈值时，按时生成的有效终答保留为 `final_answer`，否则返回 `max_tokens`。 |
| `timeout_seconds` | 120 秒 | 调查开始时用单调时钟确定截止时间。到达截止时间返回 `timeout`。迟到的助手消息及用量仍记入历史和统计，回答不作为终答。 |
| `tool_timeout_seconds` | 30 秒 | 单次工具执行最多使用该时限和调查剩余秒数中的较小值。单次超时回填 `tool_timeout`，总时限还有余量时可继续。 |

同一批必须为每个 `tool_call_id` 回填一条结果。达到总时限、Token 阈值或工具额度后，剩余请求全部回填 `budget_exceeded`，不再执行工具或请求模型。例如模型请求三个有效工具且只剩两个名额时，三个请求全部计数，前两个进入执行，第三条收到错误。多项同时耗尽时依次优先报告总时限、Token 阈值、工具请求上限和轮数上限。

### 统计口径

`AgentResult` 继续提供 `model_call_count` 和 `tool_call_count`。`result.stats` 提供完整统计。

| 字段 | 统计方式 |
| --- | --- |
| `model_call_count`、`model_request_count`、`retry_count` | 首次尝试开启一轮。每次实际请求都计入请求数，含已发出的重试。仅安排了等待但未重发时不计重试。 |
| `tool_call_count`、`tool_execution_count` | 前者记录收到的全部工具请求，包括超出额度的部分。后者只在通过校验和判重后、进入工具实现时计数，包含执行失败和超时。 |
| `usage`、`usage_complete` | 只从助手消息的 `TokenUsage` 累计实际报告的 `prompt_tokens`、`completion_tokens`、`total_tokens`，各字段独立累加。未报告过的字段为 `None`，真实零值保留。任一请求失败或缺报时标记统计不完整。 |
| `elapsed_seconds` | 从 `run` 开始到返回调查结果的单调时钟差，包括模型调用、退避和工具处理，不含 CLI 初始化与排版。 |

Token 预算只能在响应后检查。单次请求可能使累计量超过阈值，缺报时也无法估算真实总量。适配层从同一 HTTP 响应的原始 JSON 校验非负整数，防止 SDK 把布尔值或数字字符串转换为用量。下一轮发给模型的历史不包含 `usage`。

### 重试、判重和超时

- 调度层只重试当前轮的模型请求。连接失败、超时（包括 HTTP 408、504）、临时 429，以及 500、502、503 可以重试。认证失败、配置或协议错误、明确的额度耗尽和永久请求错误直接抛出。优先按服务的错误码和类型判断 429，也识别常见的余额不足提示。
- `max_retries` 默认每轮额外重试 2 次，设为 0 关闭。退避从 1 秒开始逐次翻倍，等待不超过调查剩余时间。每次重发前重新检查时限，重试耗尽且调查仍有时间时抛出最后的模型异常。已完成的工具不会因模型重试而重放。
- 工具参数先通过 Pydantic 校验并补齐默认值，再按工具名和键排序后的 JSON 比较，忽略调用 ID。如果已连续执行三次相同请求，后续重复请求回填 `duplicate_call`，提示调整条件。执行另一种工具或另一组有效参数后重新计数。
- 模型每次请求取 `LLM_TIMEOUT_SECONDS` 与调查剩余时间的较小值。SDK 的网络超时和同步工具都不能保证在截止时刻强制返回。[TimeoutAwareTool](../src/microsre/tools/base.py) 可以通过 `execute_with_timeout` 把秒数传给底层 I/O。普通工具仍调用 `execute`，返回后才可识别超时，迟到的结果不作为证据。没有后台线程强行中断阻塞函数。
- [离线测试](../tests/test_execution.py)注入 `FakeClock` 及其等待函数，验证预算边界、结果配对和跨调查隔离。SDK 联调使用模拟传输，检查重试时的消息内容和 HTTP 超时。

```powershell
python -m pytest -v tests/test_execution.py
python -m pytest -v tests/test_openai_compatible.py::test_agent_retry_keeps_http_history_and_uses_remaining_budget
```

## OpenAI 兼容客户端与 Function Calling

[OpenAICompatibleClient](../src/microsre/llm/openai_compatible.py) 实现 `LLMClient.chat`。用 `AgentLoop(llm=client)` 进行文本问答，用 `AgentLoop(llm=client, tools=[tool])` 提供工具。Function Calling 允许模型提出结构化调用请求，工具的查找、参数校验和串行执行仍由 `AgentLoop` 负责。

构造客户端时，[配置模块](../src/microsre/config.py)才从工作目录的 `.env` 读取四个模型配置项。`LLMSettings` 禁用变量插值，系统变量无法覆盖或补齐字段。密钥用 `SecretStr` 保存，仅在初始化 SDK 时提取。导入模块、查看 CLI 帮助和版本、直接使用 `FakeLLM` 均不加载模型配置。

客户端在 `chat` 中调用[协议转换模块](../src/microsre/llm/openai_protocol.py)构造请求并解析回复。每次请求复用同步 SDK 实例调用一次 `chat.completions.with_raw_response.create`，对同一响应调用 `parse()` 获取助手消息。`stream=False` 关闭流式输出，`max_retries=0` 关闭 SDK 重试。退出 `with` 时关闭连接池。

| 数据 | Chat Completions 与内部消息的转换 |
| --- | --- |
| 工具定义 | 每个 `ToolDefinition` 转成 `type="function"` 的工具，`function` 包含 `name`、`description` 和参数 JSON Schema（`parameters`）。有工具时设置 `tool_choice="auto"`，无工具时同时省略 `tools` 和 `tool_choice`。 |
| 助手回复 | 同时保留文本和按顺序返回的全部 `tool_calls`。将每个调用的 `id` 存入 `ToolCall.tool_call_id`，将 `function.arguments` 从 JSON 字符串解析为对象。没有工具请求时必须提供非空文本。 |
| 下一轮历史 | 保留 `system`、`user` 和 `assistant` 消息，重新将工具参数编码为 JSON 字符串。每条 `tool` 消息用 `tool_call_id` 关联原请求，`content` 是完整 `ToolResult` 的 JSON 字符串。发送前按标识检查每个请求与结果是否一一配对。 |

[模型异常](../src/microsre/llm/exceptions.py)统一继承 `LLMError`，涵盖配置、认证、连接、超时、限流、服务和协议错误。旧版 `function_call` 触发 `LLMUnsupportedToolError`。响应结构无效、参数无法解析为 JSON 对象、同轮调用 ID 重复，或服务标明工具调用被截断或过滤时，适配层抛出 `LLMInvalidResponseError`，整批工具都不会执行。

上述错误直接交给调用方，不转发原始请求头、响应正文或 SDK 异常文本。若参数已是对象但不符合具体工具的约束，循环会回填 `invalid_arguments`，模型可以在下一轮调整参数。

## 模型与工具交互时序

下图展示[客户端离线测试](../tests/test_openai_compatible.py)中的两轮支付调查。测试通过 `httpx.MockTransport` 模拟模型服务，检查 SDK 实际发出的 HTTP 请求，用 `FakeTool` 提供支付日志。

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant A as AgentLoop
    participant C as OpenAICompatibleClient
    participant M as MockTransport
    participant T as FakeTool
    Caller->>A: run(question)
    A->>C: chat(初始历史，工具描述)
    C->>M: 通过 SDK 发送消息、tools 和 tool_choice
    M-->>C: 请求 query_logs，调用标识 pay-7
    C-->>A: 返回含 ToolCall 的 Message
    A->>A: 保存完整助手消息，查找工具并校验参数
    A->>T: service=payment，补入默认值 limit=10
    T-->>A: Redis connection refused
    A->>A: 追加 tool 消息，tool_call_id 为 pay-7
    A->>C: chat(含请求和结果的完整历史，工具描述)
    C->>C: 检查调用配对，序列化参数与 ToolResult
    C->>M: 通过 SDK 发送完整历史及工具定义
    M-->>C: assistant 文本，无工具请求
    C-->>A: 返回含最终回答的 Message
    A->>A: 保存 assistant 消息
    A-->>Caller: AgentResult
```

每个 `ToolCall` 对应一条 `tool` 消息。消息中的 `tool_result` 沿用 `ToolCall.tool_call_id`，用 `status` 标记状态。成功时提供 `result`，失败时提供 `error_code` 和 `error`。未知工具、参数校验失败和执行异常分别对应 `unknown_tool`、`invalid_arguments` 和 `execution_error`。单个请求失败后，循环仍按顺序处理本轮其余请求。

循环只将补齐默认值的参数传给本地工具。上例中模型只指定了 `service`，所以第二轮历史中的原始请求仍不含 `limit`。参数严格按类型校验，拒绝未声明的字段。参数错误只返回字段路径和错误类型，执行异常只返回异常类型。

[循环离线测试](../tests/test_agent_loop.py)直接注入 [FakeLLM 和 FakeTool](../tests/fakes.py)，由 `FakeLLM` 根据第二轮实际收到的日志决定回复。测试核对内部消息中的调用标识 `pay-7` 和对应的 Redis 日志。客户端测试还会核对第二轮 HTTP 请求中的调用标识和工具结果。第三项测试从 `ask --demo` 进入，用本地演示工具和模拟 HTTP 响应验证整个流程。三项测试均可在仓库根目录离线运行。

```powershell
python -m pytest -v tests/test_agent_loop.py::test_payment_diagnosis_uses_log_returned_to_model
python -m pytest -v tests/test_openai_compatible.py::test_payment_investigation_with_function_calling
python -m pytest -v tests/test_openai_compatible.py::test_cli_demo_investigates_payment_via_sdk
```

[真实模型集成测试](../tests/integration/test_llm_live.py)分别验证文本问答和工具调用，日志查询仍使用本地 `FakeTool`。两项测试默认跳过，只有显式传入 `--run-llm-live` 才会启用。配置和使用示例见 [README](../README.md#模型配置与文本问答)。
