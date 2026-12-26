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
