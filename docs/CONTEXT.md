# 上下文管理、输入预算与 Token 统计

用 `ask -v` 可以查看每轮输入有多大、增长来自哪里，以及服务端报告了多少 Token。配置窗口后，还能看到预算使用率峰值、剩余或超出数量以及预警和超出预算的轮数。程序每次运行都记录统计，只有详细模式才在标准错误中展示。**超出预算仍发送完整请求**，不裁剪消息、不改变工具选择、重试或停止条件。

## 配置单轮预算

在当前工作目录的 `.env` 中按需启用 [.env.example](../.env.example) 里默认注释的三项。下例只用于演示计算，请按实际模型和服务配置填写窗口。程序不根据模型名称推断容量，不读取同名系统变量，也不展开变量引用。

```dotenv
LLM_CONTEXT_WINDOW=65536
LLM_RESERVED_OUTPUT_TOKENS=8192
LLM_CONTEXT_SAFETY_MARGIN=4096
```

窗口是正整数，输出预留和安全余量是非负整数，省略任一预留时该项为 0。两项预留之和必须小于窗口。要关闭预算，请注释或移除全部三项。仅写预留项（即使为 0）或给变量留空都会触发配置错误，错误只提示相关配置名。

上例的可用输入预算为 65,536 − 8,192 − 4,096 = **53,248 Token**。系统提示词和工具定义已经包含在估算输入中，不会再扣一次。输出预留不设置 API 的输出上限，安全余量也无法保证模型服务一定接受请求。

| 单轮状态 | 判定 | 输入预算为 100 时的示例 |
| --- | --- | --- |
| `normal` | 使用率低于 80% | 输入 79，剩余 21 |
| `warning` | 使用率从 80% 到 100%，含两端 | 输入 80，剩余 20。输入 100，剩余 0 |
| `exceeded` | 使用率高于 100% | 输入 101，超出 1 |

使用率等于本轮估算输入除以可用输入预算。剩余量和超出量分别取两者差值的正部，最小为 0。分类按原始整数比较，终端百分比仅在显示时舍入。累计输入、模型回复用量和重试次数都不参与判定。

## 阅读一次调查

在仓库根目录使用下面的 Python 示例即可离线复现。它只使用 [FakeLLM 和 FakeTool](../tests/fakes.py)，不读取模型配置、不访问外部服务。实际运行 `python -m microsre ask "问题" -v` 会请求已配置的模型，可能产生费用。

```python
from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.cli.display import show_trace
from microsre.context.budget import ContextBudget
from tests.fakes import FakeLLM, FakeTool

tool = FakeTool({"order": "OK"})
call = ToolCall(tool_call_id="a", name=tool.name, arguments={"service": "order"})
model = FakeLLM(
    Message(role="assistant", tool_calls=[call]),
    Message(role="assistant", content="查询结束"),
)
budget = ContextBudget(context_window=512, reserved_output_tokens=80, safety_margin=32)
agent = AgentLoop(model, [tool], system_prompt="只读查询", context_budget=budget)
result = agent.run("检查订单")
show_trace(result, {tool.name})
```

本次离线示例的输出节选如下。工具定义包含 Pydantic 生成的 Schema，版本或字段说明变化可能影响具体估算值。

| 轮次 | System | User | Assistant | 工具定义 | 工具结果 | 估算输入 | 实际输入 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 22 | 21 | 0 | 217 | 0 | 260 | 未知 |
| 2 | 22 | 21 | 87 | 217 | 93 | 440 | 未知 |

- 第一轮模型尚未请求工具，但已经看到了工具名称、描述和参数定义。
- 第二轮增加 180 个估算 Token。其中 87 来自助手的调用请求，93 来自 `fake_logs` 的结果。该结果占第二轮输入的约 21.1%。
- 单轮峰值为第 2 轮的 440。两轮累计为 260 + 440 = 700，包含再次发送的历史。最终回答没有再作为输入发送。
- 这个 FakeLLM 没有报告用量，实际输入峰值和累计用量都未知。不能用 440 或 700 推算费用。

示例特意把可用输入预算设为 400。第一轮使用 65%，第二轮使用 110%，超出 40 仍然得到回答。详细模式在原表格后补充以下摘要。

```text
可用输入预算 400 Token    估算使用率峰值 110.0%（第 2 轮）
峰值轮超出 40 Token    预警 0 轮    超出预算 1 轮
```

## 估算输入的范围

[上下文统计](../microsre/context/stats.py)复用[模型协议转换](../microsre/llm/openai_protocol.py)中的 `message_parameters()` 和 `tool_parameters()`。逐条消息和整份工具列表分别编码为紧凑 JSON，保留中文字符。以下五项相加得到 `estimated_input_tokens`。

| 字段 | 计入内容 |
| --- | --- |
| `system_tokens` | 系统消息的角色和提示词，未提供时为 0 |
| `user_tokens` | 用户消息的角色和正文 |
| `assistant_tokens` | 已进入历史的助手消息，含文本、函数名称、调用 ID 和原始参数编码的 JSON 字符串 |
| `tool_definition_tokens` | `tools` 列表中的函数类型、名称、描述和完整参数 Schema。无工具时省略，计 0 |
| `tool_result_tokens` | 每条工具消息的角色、调用 ID 和序列化的完整 `ToolResult`，成功和错误结果都计入 |

消息中嵌套的 JSON 字符串包含转义字符。Schema 中声明的默认值可见，执行时才补齐的参数不加入助手历史。历史 `usage`、本地超时、并发设置和统计记录都不发送。估算不含消息数组外层括号与消息间逗号、请求头、模型名、`stream`、`tool_choice` 等请求选项。

### 证据读取对上下文的影响

在 `tools.toml` 的 `[tools]` 下开启 `evidence_enabled = true` 后，CLI 的复核提示计入 `system_tokens`，[read_evidence](TOOLS.md#read_evidence) 的定义从第一轮计入 `tool_definition_tokens`。查询成功后，下一轮会收到含 `evidence_id` 的完整工具消息。编号与原结果一起计入该工具，证据索引和库内副本不另计。未编号的消息保留原序列化格式。

例如，先查 Loki 再读快照。第三轮输入同时包含原始日志结果和读取页，分工具统计分别列在 `query_loki` 和 `read_evidence` 下。读取能避免重复访问数据源，仍会增加上下文和工具次数。没有裁剪、摘要或自动替换。末轮回填若未再发送，证据仍能从 `AgentResult` 读取，但不会增加输入估算。

若自定义客户端的消息无法按 Chat Completions 协议编码，例如工具参数含非有限数值，仅对这批消息改用去掉 `usage` 的内部消息 JSON 近似估算。客户端仍收到原消息，OpenAI 兼容客户端的校验规则保持不变。

### 默认算法与替换方式

[HeuristicTokenEstimator](../microsre/context/tokens.py) 逐段扫描文本。连续英文字母和连续水平空白（空格、制表符）各自按每 4 个字符计 1，连续 ASCII 数字按每 3 位计 1，各段向上取整。汉字、标点、换行和其他 Unicode 码点各计 1，空串计 0。

这些规则方便比较不同轮次的输入。实际分词器可能合并常见词、JSON 标点或空白，也可能将一个字符拆成多个 Token。服务端的消息模板和工具编码也可能不同，估算误差可正可负。

可用 `AgentLoop(model, token_estimator=estimator)` 注入实现 [TokenEstimator](../microsre/context/tokens.py) 协议的对象。`estimate(text: str) -> int` 接收一个序列化片段，应稳定返回非负整数，不附加会话固定开销。若自定义实现抛出异常或给出无效计数，程序用默认算法重估该片段，警告中不包含原文。默认实现只用标准库，无需联网或下载分词文件。

## 上下文管理器

每次 [AgentLoop.run()](../microsre/agent/loop.py) 创建独立的 [ContextManager](../microsre/context/manager.py)。CLI 将 [LLMSettings](../microsre/config/llm.py) 的 `context_budget` 传给循环。程序直接构造 `AgentLoop` 时，可显式传入 `context_budget` 和 `token_estimator`，省略预算时仍保留逐轮估算。

1. 每轮调用一次 `manager.build(messages, tools)`，生成本轮 `ModelContext`。管理器隔离输入快照，调用 `estimate_context()` 创建 [ContextRound](../microsre/agent/stats.py)，按需用 [ContextBudget](../microsre/context/budget.py) 比较本轮估算输入与预算。
2. 循环将 `context.stats` 加入调查统计。每次调用 `LLMClient.chat()` 都从 `context.messages` 和 `context.tools` 取得新的深拷贝。即便客户端原地改动嵌套参数或 Schema，重试也能从同一份快照恢复原输入。
3. 循环负责模型重试、记录服务端用量、执行工具和追加原始历史。统计只保存计数、分工具分布及预算信息。管理器只在本次调查期间保留最近一轮输入快照。

### 增量估算和失效

管理器按内容比较工具定义和历史前缀，包含嵌套字段、值类型和键顺序。历史只追加且工具定义未变时，复用旧计数，仅复制并估算新增消息。旧历史仍完整发送，缓存仅省去重复估算。等长替换、缩短历史或更改工具定义都会触发全量重估。也可以调用 `manager.invalidate_cache()` 强制下一轮重新估算，轮次编号继续递增。

## 统计口径

工具结果按发出该批请求的助手消息中的 `tool_call_id` 找到工具名。下一批同名 ID 重新配对，同一工具的多条结果相加。未注册工具统一归入“未知工具”。达到 `max_steps` 时，最后一批调用仍执行并回填历史。没有下一轮模型请求时，这批调用及结果不进入输入统计。

| 访问方式 | 含义 |
| --- | --- |
| `result.stats.context_rounds` | 按逻辑轮次排列。每行的 `round_number` 从 1 开始，`message_count` 和 `tool_count` 是发送时的历史消息数和可用工具数 |
| `row.model_request_count`、`row.retry_count` | 本轮实际请求数和额外重试数。同轮重试沿用原上下文，只保留一行 |
| `row.usage` | 本轮收到的服务端 `prompt_tokens`、`completion_tokens`、`total_tokens`。按字段保留 `None` 和真实的 0 |
| `row.tool_result_tokens_by_name`、`row.tool_result_ratio` | 本轮输入中各工具历史结果的估算值，以及全部工具结果占本轮估算输入的比例。估算总量为 0 时比例记 0 |
| `row.budget` | 未开启时为 `None`。开启时提供 `input_budget_tokens`、`usage_ratio`、`status`、`remaining_tokens`、`exceeded_tokens` |
| `stats.peak_budget_round` | 使用率最高的一行。通过其 `round_number` 和 `budget.usage_ratio` 查看峰值轮和使用率，并列取最早一轮 |
| `stats.warning_rounds`、`stats.exceeded_rounds` | 分别统计预警和超出预算的逻辑轮数。无预算样本时两项与峰值轮都为 `None` |
| `stats.peak_context` | 估算输入最大的一行，并列取最早一轮。CLI 展示这一轮的工具分布 |
| `stats.peak_reported_input_tokens` | 所有已报告输入的单轮最大值，可能与估算峰值来自不同轮次，全部缺报时为 `None` |
| `stats.cumulative_estimated_input_tokens` | 各逻辑轮次估算输入之和，不按重试次数放大 |
| `stats.usage`、`stats.usage_complete` | 每个字段只累加已报告数值。任一请求失败或字段缺报时完整性为假，缺失量不补算 |

同一轮重试后成功，行内用量来自成功回复。此前失败的请求可能产生消耗，仍按未知处理。每次 `run()` 独立计数。下例沿用上面的结果，计算相邻两轮估算输入的增量。

```python
stats = result.stats
for row in stats.context_rounds:
    if row.budget is not None:
        usage = row.budget
        print(
            row.round_number,
            usage.status,
            usage.usage_ratio,
            usage.remaining_tokens,
            usage.exceeded_tokens,
        )

for previous, current in zip(stats.context_rounds, stats.context_rounds[1:]):
    growth = current.estimated_input_tokens - previous.estimated_input_tokens
    print(current.round_number, growth, current.tool_result_tokens_by_name)
```

## 离线核对

```powershell
python -m pytest -v tests/test_budget.py tests/test_config.py tests/test_context_manager.py
python -m pytest -v tests/test_context.py tests/integration/test_diagnosis.py
python -m pytest -v tests/test_openai_compatible.py::test_agent_retry_keeps_http_history_and_configured_timeout
python -m pytest -v tests/test_openai_compatible.py::test_evidence_in_http_request_and_estimate
python -m pytest -v tests/test_evidence.py tests/integration/test_evidence.py
python -m pytest -v tests/test_cli.py tests/test_display.py
```

[联合调查回归](VALIDATION.md#离线回归)检查首轮即超出预算后能否继续取证、回填和回答。模拟 HTTP 测试从 SDK 发出的请求重算各部分，逐字节比较预算开启前后的请求正文，含同轮重试。离线结果不能替代真实模型的用量报告。
