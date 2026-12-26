# MicroSRE 架构

## Agent Loop 执行流程

`AgentLoop(llm, tools=(), *, max_steps=10, system_prompt=None)` 接收模型客户端和可用工具，按同步方式执行。每次调用 `run(question)` 都新建消息历史和计数器。CLI 只提供帮助和版本查询，不启动调查。

- [消息模型](../src/microsre/agent/messages.py)使用 Pydantic v2 校验角色和内容。同一条助手消息中的调用标识必须唯一。
- [执行循环](../src/microsre/agent/loop.py)通过两个 Protocol（按方法和属性约定接口）调用[模型](../src/microsre/llm/base.py)和[工具](../src/microsre/tools/base.py)。构造时拒绝同名工具，按名称查找具体实现。
- 每轮向模型传入历史和工具描述的副本，并复制返回的助手消息，避免客户端原地修改数据或复用回复时影响其他轮次和调查。

```mermaid
flowchart TD
    Start["新建历史，按需加入 system，再加入 user"] --> Budget{"模型调用次数小于 max_steps？"}
    Budget -->|否| Limit["停止，stop_reason 为 max_steps，final_answer 为 None"]
    Budget -->|是| Chat["调用 LLMClient.chat，模型调用次数加一"]
    Chat --> Save["保存完整 assistant 消息，包括 tool_calls"]
    Save --> Calls{"存在工具请求？"}
    Calls -->|否| Answer["停止，stop_reason 为 final_answer，返回回答内容"]
    Calls -->|是| Next["按顺序取下一个请求，工具调用次数加一"]
    Next --> Check{"工具存在且参数有效？"}
    Check -->|否| Error["记录工具不存在或参数错误"]
    Check -->|是| Run["执行工具，记录结果或执行错误"]
    Error --> Append["追加带原 tool_call_id 的 tool 消息"]
    Run --> Append
    Append --> More{"本轮还有工具请求？"}
    More -->|是| Next
    More -->|否| Budget
    Answer --> Result["返回 AgentResult"]
    Limit --> Result
```

`max_steps` 只限制模型调用次数。若最后一轮直接回答，照常返回答案。若最后一轮请求工具，循环仍会处理完这一轮的全部请求，保留结果后停止，不再询问模型。

`AgentResult` 包含完整历史 `messages`、最终回答 `final_answer`、停止原因 `stop_reason`、模型调用次数 `model_call_count` 和工具请求次数 `tool_call_count`。每个工具请求都计数，包括找不到工具、参数无效和执行失败的请求。

## OpenAI 兼容客户端与 Function Calling

[OpenAICompatibleClient](../src/microsre/llm/openai_compatible.py) 实现 `LLMClient.chat`。用 `AgentLoop(llm=client)` 进行文本问答，用 `AgentLoop(llm=client, tools=[tool])` 提供工具。Function Calling 允许模型提出结构化调用请求，工具的查找、参数校验和串行执行仍由 `AgentLoop` 负责。

构造客户端时，[配置模块](../src/microsre/config.py)才从工作目录的 `.env` 读取四个模型配置项。`LLMSettings` 禁用变量插值，系统变量无法覆盖或补齐字段。密钥用 `SecretStr` 保存，仅在初始化 SDK 时提取。导入模块、启动 CLI 和使用 `FakeLLM` 均不加载配置。

客户端在 `chat` 中调用[协议转换模块](../src/microsre/llm/openai_protocol.py)构造请求并解析回复。请求通过校验后，客户端复用同步 SDK 实例调用一次 `chat.completions.create`。`stream=False` 关闭流式输出，`max_retries=0` 关闭 SDK 重试。退出 `with` 时关闭连接池。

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

循环只将补齐默认值的参数传给本地工具。上例中模型只指定了 `service`，所以第二轮历史中的原始请求仍不含 `limit`。参数严格按类型校验，拒绝未声明的字段。参数错误只返回字段路径和错误类型，执行异常只返回异常类型。循环不自动重试模型请求。

[循环离线测试](../tests/test_agent_loop.py)直接注入 [FakeLLM 和 FakeTool](../tests/fakes.py)，由 `FakeLLM` 根据第二轮实际收到的日志决定回复。测试核对内部消息中的调用标识 `pay-7` 和对应的 Redis 日志。客户端测试还会核对第二轮 HTTP 请求中的调用标识和工具结果。两项测试均可在仓库根目录离线运行。

```powershell
python -m pytest -v tests/test_agent_loop.py::test_payment_diagnosis_uses_log_returned_to_model
python -m pytest -v tests/test_openai_compatible.py::test_payment_investigation_with_function_calling
```

[真实模型集成测试](../tests/integration/test_llm_live.py)分别验证文本问答和工具调用，日志查询仍使用本地 `FakeTool`。两项测试默认跳过，只有显式传入 `--run-llm-live` 才会启用。配置和使用示例见 [README](../README.md#模型配置与文本问答)。
