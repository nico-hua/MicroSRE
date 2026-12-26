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

## OpenAI 兼容文本客户端

[OpenAICompatibleClient](../src/microsre/llm/openai_compatible.py) 实现 `LLMClient.chat`。调用方创建客户端后，用 `AgentLoop(llm=client)` 注入，保持工具列表为空。执行循环通过 `Message` 收发消息，不依赖供应商 SDK。

1. 构造客户端时，[配置模块](../src/microsre/config.py)才从工作目录的 `.env` 读取四个模型配置项。`LLMSettings` 只使用文件内容，禁用变量插值，系统变量无法覆盖或补齐字段。密钥用 `SecretStr` 保存，仅在初始化 SDK 时提取。导入模块、启动 CLI 和使用 `FakeLLM` 均不加载配置。
2. 每次 `AgentLoop.run` 通过 `chat` 传递历史。适配层将 `system`、`user`、`assistant` 转换为独立的文本消息列表，复用同步 SDK 实例调用 `chat.completions.create`。`stream=False` 关闭流式输出，`max_retries=0` 关闭 SDK 重试。退出 `with` 时关闭连接池。
3. 工具列表非空、历史包含工具请求或结果时，客户端在发送前拒绝请求。返回数据中出现工具调用或旧版 `function_call` 时，同样抛出 `LLMUnsupportedToolError`。正常响应中第一条候选消息必须是非空的助手文本，转换为项目的 `Message` 后交给循环。
4. [模型异常](../src/microsre/llm/exceptions.py)统一继承 `LLMError`，分别表示配置、认证、连接、超时、限流、服务、无效响应和不支持的工具调用。适配层不转发原始请求头、响应正文或 SDK 异常文本。模型错误会传递给调用方，和工具执行错误的回填流程分开。

[客户端离线测试](../tests/test_openai_compatible.py) 注入 `httpx.MockTransport` 模拟 HTTP 服务，验证 SDK 实际发送的请求和响应处理。[真实模型集成测试](../tests/integration/test_llm_live.py) 默认跳过，仅用 `--run-llm-live` 显式开启。配置和使用示例见 [README](../README.md#模型配置与文本问答)。

## 模型与工具交互时序

以下用支付服务日志的[离线测试](../tests/test_agent_loop.py)说明一轮工具请求如何进入下一轮模型输入。[FakeLLM 和 FakeTool](../tests/fakes.py) 模拟模型和日志系统。第二轮回复由实际收到的日志决定。

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant A as AgentLoop
    participant M as FakeLLM
    participant T as FakeTool
    Caller->>A: run(question)
    A->>M: chat(初始历史，工具描述)
    M-->>A: assistant 消息，请求查询支付日志
    A->>A: 保存 assistant 和完整的 tool_calls
    A->>A: 按名称查找工具，用 Pydantic 校验参数
    A->>T: 传入已校验的参数
    T-->>A: Redis connection refused
    A->>A: 追加 tool 消息，保留原 tool_call_id
    A->>M: chat(含请求和结果的完整历史，工具描述)
    M-->>A: assistant 消息，给出回答，无工具请求
    A->>A: 保存 assistant 消息
    A-->>Caller: AgentResult
```

每次 `LLMClient.chat` 都收到消息历史、工具名称、用途和参数 JSON Schema（参数结构与约束）。测试检查第二轮输入，确认模型既能看到上一轮的工具请求，也能看到对应的日志结果。

每个 `ToolCall` 对应一条 `tool` 消息。消息中的 `tool_result` 沿用 `ToolCall.tool_call_id`，用 `status` 标记状态。成功时提供 `result`，失败时提供 `error_code` 和 `error`。未知工具、参数校验失败和执行异常分别对应 `unknown_tool`、`invalid_arguments` 和 `execution_error`。单个请求失败后，循环仍按顺序处理本轮其余请求。

工具参数严格按类型校验，拒绝未声明的字段。参数错误只返回字段路径和错误类型，执行异常只返回异常类型。模型调用本身的错误直接交给调用方，循环不自动重试。

在仓库根目录运行支付日志示例，检查第二轮输入是否包含调用标识 `pay-7` 和对应的 Redis 日志。

```powershell
python -m pytest -v tests/test_agent_loop.py::test_payment_diagnosis_uses_log_returned_to_model
```
