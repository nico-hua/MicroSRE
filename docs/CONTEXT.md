# 上下文管理、工具结果压缩与 Token 统计

用 `ask -v` 可以查看每轮输入有多大、增长来自哪里，以及服务端报告了多少 Token。程序每次运行都记录统计，只有详细模式才在标准错误中展示。工具结果压缩和输入预算可以独立配置。先构建模型实际要接收的消息，再检查预算。超出预算不会触发额外裁剪、重试或提前停止。

## 工具结果压缩

默认发送原始工具结果。要开启压缩，在当前目录的 `tools.toml` 已有的 `[tools]` 下设置 `evidence_enabled = true`，并在 `.env` 中设置一项正整数阈值。

```dotenv
LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS=2048
```

注释或移除该项可关闭压缩，保留证据读取。程序调用时将 `tool_result_compression_threshold_tokens=2048` 传给 `AgentLoop`，并传入启用证据的注册器。无需配置上下文窗口。

[ToolResultCompressor](../microsre/context/compression.py) 在本地处理单条工具消息，包含调用标识、结果和嵌套 JSON 的转义。只有原消息估算**严格大于**阈值且执行成功时才考虑替换。阈值不规定替换后的长度。处理时核对本次调查的 `evidence_id`、工具名、调用 ID 和快照内容。系统时间、MCP、`read_evidence`、空结果、失败和未知结构保持原样。

| 数据 | 模型看到的内容 |
| --- | --- |
| Prometheus 指标名、即时向量 | 从首尾和中间选取名称或完整序列。名称改为含 `offset` 与 `name` 的记录。标量和字符串原样保留 |
| Prometheus、Loki 矩阵 | 每条序列保留标签、样本数、首末样本和有限数值的最小、最大样本。保留时间戳与原值字符串，极值并列取第一次。`NaN` 和正负无穷不参与极值比较，零参与。没有对应样本时为 `null` |
| Loki 日志 | 优先保留明确的错误级别、错误码和 4xx、5xx 记录，兼顾普通文本与结构化日志。入选记录保留时间、标签、关联标识和脱敏后的正文 |
| Tempo 搜索与详情 | 搜索优先保留高耗时调用链。详情保留根、错误 Span 以及快照中可用的祖先，按原调用树顺序展示 |
| Docker 快照与事件 | 快照优先保留异常、重启或退出实例。历史优先展示 OOM、退出、健康异常和启停变化，保留实例标识和事件时间 |

除矩阵和调用树外，每次最多选取 5 条，条数较少时最多取一半向上取整。按优先级选取，展示顺序与快照一致。只保留完整记录或完整样本对，算法不生成诊断结论。若压缩不能减少估算输入、结果超过 16 KiB，或任一记录连同分页元数据无法装入单条回读页，则保留原消息。

### 从精简结果复核证据

外层 `tool_call_id`、`status`、`evidence_id` 不变。`result` 保留原来源、查询时间、`count` 及已有的 `truncated`、`partial`、`found`、`history_limited` 等标志。识别以下三种不同情况。

- `compressed=true` 仅影响模型看到的副本。`shown_count` 和 `omitted_count` 按快照记录计数，矩阵另用 `sample_count` 和 `omitted_samples` 统计各序列的样本。省略的记录中仍可能有异常。
- `truncated=true` 表示工具原查询已经截断。证据库只保存工具实际返回的内容，无法还原未返回的数据。
- `page_truncated=true` 表示当前读取页受字节限制。读取按 `count` 推进，`has_more` 表示后面还有记录。单条复核用 `limit=1`。

例如，`E001` 的日志视图中相邻记录的 `offset` 为 0 和 2。要查第二条日志，调用 [read_evidence](TOOLS.md#read_evidence) 并传入 `{"evidence_id":"E001","offset":1,"limit":1}`。偏移从零开始，矩阵的偏移指整条序列。回读不会重新访问数据源。`AgentResult.messages` 和 `get_evidence("E001")` 仍保留工具最初回填的完整内容。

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
| `tool_result_tokens` | 实际发送的每条工具消息的角色、调用 ID 和序列化的 `ToolResult`，包括精简结果、回读页及错误 |

消息中嵌套的 JSON 字符串包含转义字符。Schema 中声明的默认值可见，执行时才补齐的参数不加入助手历史。历史 `usage`、本地超时、并发设置和统计记录都不发送。估算不含消息数组外层括号与消息间逗号、请求头、模型名、`stream`、`tool_choice` 等请求选项。

### 证据读取对上下文的影响

开启证据后，CLI 的复核和可选压缩提示计入 `system_tokens`，[read_evidence](TOOLS.md#read_evidence) 的定义从第一轮计入 `tool_definition_tokens`。编号与实际展示的结果一起计入该工具，证据索引和库内副本不另计。未编号的消息保留原序列化格式。

例如，先查 Loki 再读快照。第三轮同时发送之前的日志视图和读取页，分别计入 `query_loki` 和 `read_evidence`。读取仍会增加上下文和工具次数。末轮回填若未再发送，证据仍能从 `AgentResult` 读取，但不会增加输入估算。

若自定义客户端的消息无法按 Chat Completions 协议编码，例如工具参数含非有限数值，仅对这批消息改用去掉 `usage` 的内部消息 JSON 近似估算。客户端仍收到原消息，OpenAI 兼容客户端的校验规则保持不变。

### 默认算法与替换方式

[HeuristicTokenEstimator](../microsre/context/tokens.py) 逐段扫描文本。连续英文字母和连续水平空白（空格、制表符）各自按每 4 个字符计 1，连续 ASCII 数字按每 3 位计 1，各段向上取整。汉字、标点、换行和其他 Unicode 码点各计 1，空串计 0。

这些规则方便比较不同轮次的输入。实际分词器可能合并常见词、JSON 标点或空白，也可能将一个字符拆成多个 Token。服务端的消息模板和工具编码也可能不同，估算误差可正可负。

可用 `AgentLoop(model, token_estimator=estimator)` 注入实现 [TokenEstimator](../microsre/context/tokens.py) 协议的对象。`estimate(text: str) -> int` 接收一个序列化片段，应稳定返回非负整数，不附加会话固定开销。若自定义实现抛出异常或给出无效计数，程序用默认算法重估该片段，警告中不包含原文。默认实现只用标准库，无需联网或下载分词文件。

## 上下文管理器

每次 [AgentLoop.run()](../microsre/agent/loop.py) 创建独立的 [ContextManager](../microsre/context/manager.py)。CLI 将 [LLMSettings](../microsre/config/llm.py) 的 `context_budget` 和压缩阈值传给 `AgentLoop`。程序直接构造 `AgentLoop` 时，可显式传入 `context_budget` 和 `token_estimator`，省略预算时仍保留逐轮估算。

1. **一次调查**。`AgentLoop` 调用 `build_initial_messages(question, system_prompt)` 组装可选的系统消息和用户消息。此时尚未估算 Token。历史和管理器随 `AgentRunSpec` 一起交给 [AgentRunner](../microsre/agent/runner.py)。
2. **一个逻辑轮次**。执行器获取工具定义后调用一次 `manager.build(messages, tools)`。管理器用 `prepare_context()` 处理输入副本，创建 [ContextRound](../microsre/agent/stats.py)，按需检查预算，返回 `ModelContext`。
3. **一次或多次实际请求**。[LLMClient.chat_with_retry()](../microsre/llm/base.py) 接收本轮快照中的消息与定义，每次调用 `chat()` 都传入独立副本。即便失败的客户端改写嵌套参数或 Schema，重试仍使用相同输入，不重新压缩、估算或检查预算。
4. **一次统计更新**。`ExecutionStats.record_round()` 按实际尝试次数和服务端用量更新本轮记录。执行器将助手消息和 `ToolRegistry.execute_for_step()` 返回的完整结果按序追加到原始历史。只有进入下一轮后，这些新增消息才参与估算。

### 增量估算和失效

管理器保留上轮原始前缀和发送快照，按嵌套内容、值类型和键顺序比较原始历史与工具定义。仅追加完整批次时复用已准备的消息和计数，只处理新增部分。等长替换、缩短历史、更改工具定义或调用 `manager.invalidate_cache()` 都会从原始历史重新构建输入，逻辑轮次继续递增。

## 统计口径

工具结果按发出该批请求的助手消息中的 `tool_call_id` 找到工具名。下一批同名 ID 重新配对，同一工具的多条结果相加。未注册工具统一归入“未知工具”。达到 `max_steps` 时，最后一批调用仍执行并回填历史。没有下一轮模型请求时，这批调用及结果不进入输入统计。

| 访问方式 | 含义 |
| --- | --- |
| `result.stats.context_rounds` | 按逻辑轮次排列。每行的 `round_number` 从 1 开始，`message_count` 和 `tool_count` 是发送时的历史消息数和可用工具数 |
| `row.model_request_count`、`row.retry_count` | 本轮实际请求数和额外重试数。同轮重试沿用原上下文，只保留一行 |
| `row.usage` | 本轮收到的服务端 `prompt_tokens`、`completion_tokens`、`total_tokens`。按字段保留 `None` 和真实的 0 |
| `row.tool_result_tokens_by_name`、`row.tool_result_ratio` | 本轮输入中各工具历史结果的估算值，以及全部工具结果占本轮估算输入的比例。估算总量为 0 时比例记 0 |
| `row.budget` | 未开启时为 `None`。开启时提供 `input_budget_tokens`、`usage_ratio`、`status`、`remaining_tokens`、`exceeded_tokens` |
| `row.estimated_input_tokens_before_compression`、`row.estimated_input_tokens` | 同一轮使用完整工具结果和实际发送版本时的估算输入。其余消息、提示词和工具定义完全相同 |
| `row.compressed_result_count`、`row.saved_tokens`、`row.savings_ratio` | 本轮展示的精简结果数、节省的估算 Token 和占压缩前输入的比例 |
| `stats.cumulative_estimated_input_tokens_before_compression`、`stats.saved_tokens`、`stats.savings_ratio` | 按逻辑轮累计的压缩前输入、节省量和两者的比值。分母为零时比例记 0 |
| `stats.compressed_result_count` | 各轮精简结果的展示次数之和。同一历史结果随三轮输入发送计三次，同轮重试不再计入 |
| `stats.peak_budget_round` | 使用率最高的一行。通过其 `round_number` 和 `budget.usage_ratio` 查看峰值轮和使用率，并列取最早一轮 |
| `stats.warning_rounds`、`stats.exceeded_rounds` | 分别统计预警和超出预算的逻辑轮数。无预算样本时两项与峰值轮都为 `None` |
| `stats.peak_context` | 估算输入最大的一行，并列取最早一轮。CLI 展示这一轮的工具分布 |
| `stats.peak_reported_input_tokens` | 所有已报告输入的单轮最大值，可能与估算峰值来自不同轮次，全部缺报时为 `None` |
| `stats.cumulative_estimated_input_tokens` | 各逻辑轮次估算输入之和，不按重试次数放大 |
| `stats.usage`、`stats.usage_complete` | 每个字段只累加已报告数值。任一请求失败或字段缺报时完整性为假，缺失量不补算 |

同一轮重试后成功，行内用量来自成功回复。此前失败的请求可能产生消耗，仍按未知处理，`usage_complete` 为 `false`。若本轮最终失败，执行器使用 `LLMError.attempts` 记录该轮请求数和未知用量，继续抛出原异常，不追加助手消息。每次 `run()` 独立计数。下例沿用上面的结果，计算相邻两轮估算输入的增量。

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
python -m pytest -v tests/test_runner.py tests/test_llm_client.py tests/test_registry.py
python -m pytest -v tests/test_context.py tests/integration/test_diagnosis.py
python -m pytest -v tests/test_openai_compatible.py::test_agent_retry_keeps_http_history_and_configured_timeout
python -m pytest -v tests/test_openai_compatible.py::test_evidence_in_http_request_and_estimate
python -m pytest -v tests/test_evidence.py tests/integration/test_evidence.py
python -m pytest -v tests/test_compression.py tests/test_compression_sources.py
python -m pytest -v tests/test_openai_compatible.py::test_compression_in_http_request_and_retry
python -m pytest -v tests/test_cli.py tests/test_display.py
```

[联合调查回归](VALIDATION.md#离线回归)检查首轮即超出预算后能否继续取证、回填和回答。模拟 HTTP 测试从 SDK 发出的请求重算各部分，逐字节比较预算开启前后的请求正文，含同轮重试。离线结果不能替代真实模型的用量报告。

下表是本次离线对照。两组都启用证据，直接构造 `AgentLoop`，保持相同消息和工具定义，只改变压缩阈值。数字为各逻辑轮输入的本地估算之和，不能用于推算模型费用或其他调查的节省比例。

| 用例 | 阈值 | 关闭压缩 | 开启压缩 | 减少 |
| --- | ---: | ---: | ---: | ---: |
| [指标名发现与模拟 HTTP 重试](../tests/test_openai_compatible.py)，2 轮 | 128 | 2,880 | 2,054 | 826（28.68%） |
| [Loki → 回读第二条日志 → Tempo](../tests/integration/test_evidence.py)，4 轮 | 512 | 18,688 | 13,552 | 5,136（27.48%） |

第一组验证重试时请求正文逐字节一致。第二组的目标 `trace_id` 只出现在省略的日志中，回读后才用于查询 Tempo。两次调查各访问 Loki 一次，均保留 12 条原始日志。
