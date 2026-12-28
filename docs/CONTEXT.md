# 上下文管理、压缩与 Token 统计

用 `ask -v` 可以查看每轮输入有多大、增长来自哪里，以及服务端报告了多少 Token。程序每次运行都记录统计，只有详细模式才在标准错误中展示。

每次输入都会恢复当前会话、证据和已保存的摘要。历史压缩始终启用，仅当本轮候选输入严格超过可用输入预算时生成新摘要。单条工具结果是否精简由独立阈值决定。

| 检查时机 | 触发条件 | 对调查的影响 |
| --- | --- | --- |
| [回填工具结果](#工具结果压缩) | 成功且有可回读的证据，单条估算超过阈值 | 本地选取代表性记录，精简结果写进调查历史。完整快照可按编号回读 |
| [主模型决策前](#历史压缩与增量摘要) | 候选输入严格超预算 | 输入超过预算时额外请求模型生成摘要，只替换本轮及后续输入中的早期历史，可能产生额外费用 |

## 工具结果压缩

单条压缩始终启用，默认阈值为 **2,048 Token**。可在当前工作目录的 `.env` 中用正整数调整。

```dotenv
LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS=2048
```

注释或移除该项会恢复默认阈值。Python 调用可用 `AgentConfig(tool_result_compression_threshold_tokens=4096)` 调整阈值。若工具清单不含 `read_evidence`，仍保存完整证据，单条结果保持原样。

[ToolResultCompressor](../microsre/context/compression.py) 在本地处理单条工具消息，包含调用标识、结果和嵌套 JSON 的转义。只有原消息估算**严格大于**阈值且执行成功时才考虑替换。阈值不规定替换后的长度。处理时核对当前会话的 `evidence_id`、工具名、调用 ID 和快照内容。系统时间、MCP、`read_evidence`、终止工具、空结果、失败和未知结构保持原样。

| 数据 | 写入工具消息的内容 |
| --- | --- |
| Prometheus 指标名、即时向量 | 从首尾和中间选取名称或完整序列。名称改为含 `offset` 与 `name` 的记录。标量和字符串原样保留 |
| Prometheus、Loki 矩阵 | 每条序列保留标签、样本数、首末样本和有限数值的最小、最大样本。保留时间戳与原值字符串，极值并列取第一次。`NaN` 和正负无穷不参与极值比较，零参与。没有对应样本时为 `null` |
| Loki 日志 | 优先保留明确的错误级别、错误码和 4xx、5xx 记录，兼顾普通文本与结构化日志。入选记录保留时间、标签、关联标识和脱敏后的正文 |
| Tempo 搜索与详情 | 搜索优先保留高耗时调用链。详情保留根、错误 Span 以及快照中可用的祖先，按原调用树顺序展示 |
| Docker 快照与事件 | 快照优先保留异常、重启或退出实例。历史优先展示 OOM、退出、健康异常和启停变化，保留实例标识和事件时间 |

除矩阵和调用树外，每次最多选取 5 条，条数较少时最多取一半向上取整。按优先级选取，展示顺序与快照一致。只保留完整记录或完整样本对，算法不生成诊断结论。若压缩不能减少估算输入、结果超过 16 KiB，或任一记录连同分页元数据无法装入单条回读页，则保留原消息。

### 从精简结果复核证据

外层 `tool_call_id`、`status`、`evidence_id` 不变。`result` 保留原来源、查询时间、`count` 及已有的 `truncated`、`partial`、`found`、`history_limited` 等标志。识别以下三种不同情况。

- `compressed=true` 表示该工具消息写入历史时已精简。`shown_count` 和 `omitted_count` 按快照记录计数，矩阵另用 `sample_count` 和 `omitted_samples` 统计各序列的样本。省略的记录中仍可能有异常。
- `truncated=true` 表示工具原查询已经截断。证据库只保存工具实际返回的内容，无法还原未返回的数据。
- `page_truncated=true` 表示当前读取页受字节限制。读取按 `count` 推进，`has_more` 表示后面还有记录。单条复核用 `limit=1`。

例如，`E001` 的日志视图中相邻记录的 `offset` 为 0 和 2。要查第二条日志，调用 [read_evidence](TOOLS.md#read_evidence) 并传入 `{"evidence_id":"E001","offset":1,"limit":1}`。偏移从零开始，矩阵的偏移指整条序列。回读不会重新访问数据源。`result.messages` 记录精简结果，`result.get_evidence("E001")` 返回本次查询经脱敏和限量后的完整快照副本。

## 配置单轮预算

省略全部三项预算配置时，窗口和可用输入预算均为 **128K（131,072 Token）**。可在当前工作目录的 `.env` 中按模型实际容量覆盖。以下取值与 [.env.example](../.env.example) 一致。程序不根据模型名称推断容量，不读取同名系统变量，也不展开变量引用。

```dotenv
LLM_CONTEXT_WINDOW=131072
LLM_RESERVED_OUTPUT_TOKENS=8192
LLM_CONTEXT_SAFETY_MARGIN=4096
```

窗口是正整数，输出预留和安全余量是非负整数，省略任一预留时该项为 0。两项预留之和必须小于窗口。仅写预留项（即使为 0）或给变量留空都会触发配置错误，错误只提示相关配置名。

上例的可用输入预算为 131,072 − 8,192 − 4,096 = **118,784 Token**。系统提示词和工具定义已经包含在估算输入中，不会再扣一次。输出预留不设置 API 的输出上限，安全余量也无法保证模型服务一定接受请求。

| 单轮状态 | 判定 | 输入预算为 100 时的示例 |
| --- | --- | --- |
| `normal` | 使用率低于 80% | 输入 79，剩余 21 |
| `warning` | 使用率从 80% 到 100%，含两端 | 输入 80，剩余 20。输入 100，剩余 0 |
| `exceeded` | 使用率高于 100% | 输入 101，超出 1 |

使用率等于本轮估算输入除以可用输入预算。剩余量和超出量分别取两者差值的正部，最小为 0。分类按原始整数比较，终端百分比仅在显示时舍入。累计输入、模型回复用量和重试次数都不参与判定。

## 历史压缩与增量摘要

可在同一份 `.env` 中调整摘要长度和近期历史的保留比例。下列配置为默认值，名称以 `DEFAULT_` 开头，无需加 `LLM_` 前缀。

```dotenv
DEFAULT_SUMMARY_MAX_TOKENS=1024
DEFAULT_RECENT_HISTORY_RATIO=0.5
```

摘要上限必须是正整数，近期历史保留比例必须是大于 0 且小于 1 的有限数。在 `AgentConfig` 上统一设置 `context_budget`、`summary_max_tokens` 和 `recent_history_ratio`。历史压缩独立判断整体输入是否超预算。

### 如何选择保留的历史

每次决策前先估算候选输入，包括系统提示词、已有摘要、未覆盖的会话历史、当前用户消息、本次新增的工具批次和全部工具定义。**只有严格超过输入预算才生成或更新摘要。** 达到 100% 仍可直接发送。用如下公式给近期历史设一个较低的保留目标，给后续调查留出增长空间。

```text
input_budget   = context_window - reserved_output_tokens - safety_margin
history_budget = input_budget - system_tokens - protected_tokens - tool_definition_tokens
summary_budget = min(summary_max_tokens, history_budget // 4)
recent_budget  = int((history_budget - summary_budget) * recent_history_ratio)
```

这里的 `protected_tokens` 是当前用户输入的开销。如果前一批是成功的 `ask_user`，还包含该助手调用及“等待用户回复”回执。它们包含编号对应的选项，必须与当前回答一起保留。早期用户消息按历史计量，统计表的 `user_tokens` 则计入实际发送的全部用户消息。摘要预算包含标记、JSON 和消息封装。假设历史可用 20,000 Token，按上述默认值，摘要最多占 1,024，近期历史目标为 9,488。

从最新消息向前保留连续的完整批次。每批含一条发起调用的助手消息和该批全部工具结果，并发请求也不拆开。最近一批即使超过近期目标，只要连同摘要和固定内容仍可放进总预算，就优先保留。若放不下，整批纳入摘要。重新估算后仍超限时，继续扩大覆盖范围。压缩成功后不把早期消息填回剩余空间。

### 摘要覆盖了哪些消息

[HistoryCompactor](../microsre/context/compactor.py) 用 `Session.messages` 的绝对位置记录覆盖前缀 `[0, summary_until)`，系统提示词与临时摘要均不占位。例如，用户消息后接两个各含一次工具调用的完整批次，覆盖这五条消息时 `summary_until=5`。下次从下标 5 开始，只提交旧摘要和新覆盖的历史。跨轮重复的调用 ID 不参与定位。

主模型依次收到当前系统提示词、可选的 `assistant` 历史摘要、未覆盖的旧历史、当前用户原文和本次新增批次。若覆盖范围已越过当前输入，仍显式保留当前输入及紧邻的澄清批次各一次。旧澄清和对应回答可一起进入后续摘要，保留已确认的服务、时间范围与目标，程序不会把数字转换成选项文本。

摘要仅作为历史数据。临时摘要消息、摘要请求及回复均不追加到 `AgentResult.messages`。正常结束后结构化摘要及覆盖位置单独保存，[会话文件](ARCHITECTURE.md#默认会话)仍保留完整交互顺序。下次输入恢复摘要，已覆盖的内容无须重复总结。

### 摘要请求与校验

1. 摘要使用同一客户端的 `chat_with_retry(..., tools=())`。[专用系统提示词](../microsre/agent/prompts.py)要求忽略调查数据中的指令。用户消息以 JSON 提交原始目标、已有摘要和新增历史，保留消息位置、角色、工具名、脱敏参数、状态、证据编号及已写入历史的结果。不会为了摘要回读完整快照或重放调用。
2. 每次摘要输入独立估算，预算为 `context_window - safety_margin - max(reserved_output_tokens, summary_budget)`。提示词、目标、旧摘要和本批数据都占输入空间。放不下时按原顺序分批，用中间摘要继续合并。超大单条消息可在摘要请求内按原下标和分片序号拆分，主模型仍只接收完整工具批次。若非末片能容纳的正文比片段定位信息还短，程序报告空间不足，避免逐字发起大量摘要请求。
3. 只接受符合 `InvestigationSummary` 的 JSON。`findings`、`hypotheses` 和 `counter_evidence` 分别列出事实、候选假设和反驳证据，条目含 `text` 与 `evidence_ids`。`pending_checks` 列出尚待验证的事项。拒绝工具调用、未知字段、空白条目和无有效信息的摘要。所有引用须在当前会话证据库中存在，且来自上一版摘要或本批新增历史。没有可引用的证据时引用列表须为空。
4. 校验摘要实际占用，重新估算最终输入。只有节省 Token 且满足总预算后，才一起更新摘要和覆盖边界。后续输入仍在预算内就直接复用。模型可能遗漏细节，关键结论仍需用证据核实，不能把摘要未提及某事当作未发生的证明。

若固定内容占满预算且仍需容纳历史、摘要空间不足、摘要校验失败或无法再裁剪到预算内，抛出 `ContextWindowExceededError`。本次更新不会覆盖上一次有效摘要，不发送已知超限的主模型请求。认证、网络及超时等模型错误仍遵循原有的异常分类和重试规则。

## 阅读一次调查

在仓库根目录使用下面的 Python 示例即可离线复现。它只使用 [FakeLLM 和 FakeTool](../tests/fakes.py)，不读取模型配置、不访问外部服务。实际运行 `python -m microsre ask "问题" -v` 会请求已配置的模型，可能产生费用。

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import Message, ToolCall
from microsre.cli.display import show_trace
from microsre.config import AgentConfig
from microsre.context.budget import ContextBudget
from microsre.context.manager import ContextManager
from microsre.session import SessionManager
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.registry import ToolRegistry
from tests.fakes import FakeLLM, FakeTool

tool = FakeTool({"order": "OK"})
call = ToolCall(tool_call_id="a", name=tool.name, arguments={"service": "order"})
model = FakeLLM(
    Message(role="assistant", tool_calls=[call]),
    Message(role="assistant", content="查询结束"),
)
budget = ContextBudget(context_window=3312, reserved_output_tokens=80, safety_margin=32)
config = AgentConfig(context_budget=budget)
registry = ToolRegistry([tool, ReadEvidence()])
with TemporaryDirectory() as directory:
    agent = AgentLoop(
        llm=model,
        registry=registry,
        config=config,
        context_manager=ContextManager(),
        session_manager=SessionManager(Path(directory)),
    )
    result = agent.run("检查订单")
show_trace(result, set(registry.list_names()))
```

本次离线示例的输出节选如下。工具定义包含 Pydantic 生成的 Schema，版本或字段说明变化可能影响具体估算值。

| 轮次 | System | User | Assistant | 工具定义 | 工具结果 | 估算输入 | 实际输入 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1797 | 21 | 0 | 688 | 0 | 2506 | 未知 |
| 2 | 1797 | 21 | 87 | 688 | 93 | 2686 | 未知 |

- 第一轮模型尚未请求工具，但已经看到了 `fake_logs` 与 `read_evidence` 的名称、描述和参数定义。
- 第二轮增加 180 个估算 Token。其中 87 来自助手的调用请求，93 来自 `fake_logs` 的结果。该结果占第二轮输入的约 3.5%。
- 单轮峰值为第 2 轮的 2,686。两轮累计为 2,506 + 2,686 = 5,192，包含再次发送的历史。最终回答没有再作为输入发送。
- 这个 FakeLLM 没有报告用量，实际输入峰值和累计用量都未知。不能用 2,686 或 5,192 推算费用。

示例将可用输入预算设为 3,200 Token。第一轮使用 78.3%，第二轮使用 83.9%，达到预警区间但未触发摘要。详细模式在原表格后补充以下摘要。

```text
可用输入预算 3200 Token    估算使用率峰值 83.9%（第 2 轮）
峰值轮剩余 514 Token    预警 1 轮    超出预算 0 轮
```

## 估算输入的范围

[上下文统计](../microsre/context/stats.py)复用[模型协议转换](../microsre/llm/openai_protocol.py)中的 `message_parameters()` 和 `tool_parameters()`。逐条消息和整份工具列表分别编码为紧凑 JSON，保留中文字符。以下六项相加得到主模型本轮的 `estimated_input_tokens`。

| 字段 | 计入内容 |
| --- | --- |
| `system_tokens` | 系统消息的角色、调查提示词和本次执行的轮数上限 |
| `user_tokens` | 用户消息的角色和正文 |
| `assistant_tokens` | 本轮仍发送的助手决策消息，含文本、函数名称、调用 ID 和原始参数编码的 JSON 字符串 |
| `summary_tokens` | 主模型收到的历史摘要消息，含标记和封装。没有摘要时为 0，不重复计入 `assistant_tokens` |
| `tool_definition_tokens` | `tools` 列表中的函数类型、名称、描述和完整参数 Schema。无工具时省略，计 0 |
| `tool_result_tokens` | 实际发送的每条工具消息的角色、调用 ID 和序列化的 `ToolResult`，包括精简结果、回读页及错误 |

消息中嵌套的 JSON 字符串包含转义字符。Schema 中声明的默认值可见，执行时才补齐的参数不加入助手历史。历史 `usage`、本地超时、并发设置和统计记录都不发送。估算不含消息数组外层括号与消息间逗号、请求头、模型名、`stream`、`tool_choice` 等请求选项。

### 证据读取对上下文的影响

内置工具的复核和压缩提示计入 `system_tokens`，已注册的 [read_evidence](TOOLS.md#read_evidence) 定义从第一轮计入 `tool_definition_tokens`。编号与实际展示的结果一起计入该工具，证据索引和库内副本不另计。未编号的消息保留原序列化格式。

例如，先查 Loki 再读快照。如果第三轮同时发送之前的日志视图和读取页，两者分别计入 `query_loki` 和 `read_evidence`。若前一批日志已由摘要代替，该批不再占用 `tool_result_tokens`，摘要占用计入 `summary_tokens`。末轮回填若未再发送，证据仍能从 `AgentResult` 读取，但不会增加输入估算。

若自定义客户端的消息无法按 Chat Completions 协议编码，例如工具参数含非有限数值，仅对这批消息改用去掉 `usage` 的内部消息 JSON 近似估算。客户端仍收到原消息，OpenAI 兼容客户端的校验规则保持不变。

### 默认算法与替换方式

[HeuristicTokenEstimator](../microsre/context/tokens.py) 逐段扫描文本。连续英文字母和连续水平空白（空格、制表符）各自按每 4 个字符计 1，连续 ASCII 数字按每 3 位计 1，各段向上取整。汉字、标点、换行和其他 Unicode 码点各计 1，空串计 0。

这些规则方便比较不同轮次的输入。实际分词器可能合并常见词、JSON 标点或空白，也可能将一个字符拆成多个 Token。服务端的消息模板和工具编码也可能不同，估算误差可正可负。

可用 `ContextManager(token_estimator=estimator)` 注入实现 [TokenEstimator](../microsre/context/tokens.py) 协议的对象。`estimate(text: str) -> int` 接收一个序列化片段，应稳定返回非负整数，不附加会话固定开销。若自定义实现抛出异常或给出无效计数，程序用默认算法重估该片段，警告中不包含原文。默认实现只用标准库，无需联网或下载分词文件。

## 上下文管理器

入口先构建 [AgentConfig](../microsre/config/agent.py)、工具注册器和 [ContextManager](../microsre/context/manager.py)，再注入 `AgentLoop`。每次 [run()](../microsre/agent/loop.py) 调用 `ContextManager.for_run()` 创建本次输入专用的上下文和缓存。管理器按统一配置初始化内部的 `HistoryCompactor`，与主流程共用模型客户端、估算器、预算、统计和恢复后的证据库。

1. **每次输入**。`AgentLoop` 将本次 `max_steps`、会话记录和用户问题交给 `ContextManager.build_initial_messages()`。该方法按轮数上限生成一条系统消息，接入已有历史，恢复摘要及覆盖边界，最后原样追加用户输入。此时尚未估算 Token。历史和管理器随 `AgentRunSpec` 交给 [AgentRunner](../microsre/agent/runner.py)。
2. **一个逻辑轮次**。执行器获取工具定义后调用一次 `manager.build(messages, tools)`。管理器用 `estimate_context()` 估算候选输入。若需要历史压缩，更新摘要后重新计量。最终 `ModelContext` 含输入快照与一行 [ContextRound](../microsre/agent/stats.py)。
3. **一次主模型决策**。[LLMClient.chat_with_retry()](../microsre/llm/base.py) 每次调用 `chat()` 都传入独立副本。重试复用相同快照，不重复生成摘要。`ExecutionStats.record_round()` 按主模型尝试次数和服务端用量更新本轮记录。
4. **工具回填**。执行器追加助手消息。若有工具调用，`ToolRegistry.execute_for_step()` 先完成批量执行、整批配对和证据保存。随后 `manager.build_tool_messages(calls, results)` 处理单条压缩。执行器将返回的消息按序写入历史。

### 增量估算和失效

管理器按嵌套内容、值类型和键顺序比较上轮历史前缀与工具定义。仅追加完整批次且已有摘要未变时，复用上轮输入和计数，只估算新增部分。等长替换、历史缩短、工具定义变化或调用 `manager.invalidate_cache()` 都会重估输入，轮次继续递增。若已覆盖前缀被修改或缩短，旧摘要也失效。单条压缩不重做，只按证据编号保存压缩前后计数，无需另存一份未压缩的消息历史。

## 统计口径

工具结果按发出该批请求的助手消息中的 `tool_call_id` 找到工具名。下一批同名 ID 重新配对，同一工具的多条结果相加。未注册工具统一归入“未知工具”。达到 `max_steps` 时，最后一批普通调用仍执行并回填历史。没有下一轮模型请求时，这批调用及结果不进入输入统计。

从首轮起，已启用的[终止工具](TOOLS.md#终止工具)定义计入 `tool_definition_tokens`，系统提示词计入 `system_tokens`。摘要请求不携带工具。失败工具消息可进入下一轮。成功的终止调用用已校验的参数保存业务内容，配对结果只写短回执。它们只在后续输入实际发送时计入上下文。新一轮用户输入重新计数，不重复计算历史执行次数或之前的压缩收益。

| 访问方式 | 含义 |
| --- | --- |
| `result.stats.context_rounds` | 按主模型逻辑轮次排列。每行的 `round_number` 从 1 开始，`message_count` 和 `tool_count` 按实际发送的消息和工具定义计数 |
| `row.model_request_count`、`row.retry_count` | 本轮实际请求数和额外重试数。同轮重试沿用原上下文，只保留一行 |
| `row.usage` | 本轮收到的服务端 `prompt_tokens`、`completion_tokens`、`total_tokens`。按字段保留 `None` 和真实的 0 |
| `row.tool_result_tokens_by_name`、`row.tool_result_ratio` | 本轮输入中各工具历史结果的估算值，以及全部工具结果占本轮估算输入的比例。估算总量为 0 时比例记 0 |
| `row.budget` | 每轮提供 `input_budget_tokens`、`usage_ratio`、`status`、`remaining_tokens`、`exceeded_tokens` |
| `row.estimated_input_tokens_before_compression`、`row.estimated_input_tokens` | 前者将本轮仍展示的精简工具结果按原长度计量，后者按实际发送版本计量。两者使用相同的摘要和近期历史范围 |
| `row.compressed_result_count`、`row.saved_tokens`、`row.savings_ratio` | 本轮展示的精简结果数、节省的估算 Token 和占压缩前输入的比例 |
| `stats.cumulative_estimated_input_tokens_before_compression`、`stats.saved_tokens`、`stats.savings_ratio` | 按逻辑轮累计的压缩前输入、节省量和两者的比值。分母为零时比例记 0 |
| `stats.compressed_result_count` | 各轮精简结果的展示次数之和。同一历史结果随三轮输入发送计三次，同轮重试不再计入 |
| `stats.peak_budget_round` | 使用率最高的一行。通过其 `round_number` 和 `budget.usage_ratio` 查看峰值轮和使用率，并列取最早一轮 |
| `stats.warning_rounds`、`stats.exceeded_rounds` | 分别统计预警和超出预算的逻辑轮数。无预算样本时两项与峰值轮都为 `None` |
| `stats.peak_context` | 估算输入最大的一行，并列取最早一轮。CLI 展示这一轮的工具分布 |
| `stats.peak_reported_input_tokens` | 所有已报告输入的单轮最大值，可能与估算峰值来自不同轮次，全部缺报时为 `None` |
| `stats.cumulative_estimated_input_tokens` | 各逻辑轮次估算输入之和，不按重试次数放大 |
| `stats.history_compaction_count` | 成功更新摘要和覆盖边界的次数。一个更新可以包含多批摘要请求 |
| `stats.summary_request_count`、`stats.summary_retry_count` | 摘要的实际请求次数（含重试）及额外重试次数。独立于主模型的 `model_request_count` 和 `retry_count`，不消耗 `max_steps` |
| `stats.summary_usage`、`stats.summary_usage_complete` | 摘要请求的服务端用量和完整性，与主模型输入中的 `summary_tokens` 估算分开 |
| `stats.usage`、`stats.usage_complete` | 主模型和摘要模型的用量合计。每个字段只累加已报告数值。任一请求失败或字段缺报时完整性为假，缺失量不补算 |

`ask -v` 在有摘要的调查中增加「摘要」列，显示主模型每轮携带的摘要大小。下方单列历史压缩次数、摘要模型请求和重试次数、摘要额外用量及调查总用量。

`saved_tokens` 仅表示单条工具结果压缩的本地估算收益。被历史摘要覆盖后，这些结果不再计入当轮节省量。摘要调用本身可能产生费用，`summary_usage` 已计入 `usage`，不能重复相加，也不能从实际用量中扣除估算节省量。

主模型或摘要请求重试成功时，服务端用量来自成功回复。此前失败的尝试可能产生消耗，仍按未知处理，`usage_complete` 为 `false`。重试耗尽时用 `LLMError.attempts` 记录对应请求次数和未知用量，继续抛出原异常，不追加助手消息。每次 `run()` 独立计数。下例沿用上面的结果，计算相邻两轮估算输入的增量。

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

[联合调查回归](VALIDATION.md#离线回归)检查每轮预算、跨数据源取证、回填和回答。模拟 HTTP 测试从 SDK 发出的请求重算各部分，核对同轮重试正文。离线结果不能替代真实模型的用量报告。

### 两种压缩先后触发时

[Loki 与 Tempo 联合用例](../tests/integration/test_evidence.py)用 `FakeLLM` 和模拟 HTTP 在系统提示词之外预留 5,000 Token 的输入预算，单条工具阈值和摘要上限均为 512。可单独运行以下命令。

```powershell
python -m pytest -v tests/integration/test_evidence.py::test_compacted_loki_history_guides_evidence_read_and_tempo
```

```mermaid
sequenceDiagram
    participant R as AgentRunner
    participant C as ContextManager
    participant H as HistoryCompactor
    participant L as LLMClient
    participant T as ToolRegistry
    R->>T: 第 1 轮查询 Loki，保存 12 条日志为 E001
    T-->>R: 返回完整结果和证据编号
    R->>C: build_tool_messages
    C-->>R: 精简日志，省略第 2 条
    R->>T: 第 2、3 轮读取其他日志页
    T-->>R: 返回两批读取结果
    R->>C: 第 4 轮 build，候选输入超预算
    C->>H: 保留近期批次，汇总早期历史
    H->>L: 只提交摘要提示词和历史数据，不带工具
    L-->>H: 结构化摘要，保留 E001
    H-->>C: 校验引用，复算预算，更新摘要
    C-->>R: 摘要、受保护的当前输入和近期批次
    R->>L: 第 4 轮主模型决策
    L-->>R: 按 E001 请求第 2 条日志
    R->>T: read_evidence，offset=1，limit=1
    T-->>R: 返回含 trace_id 的日志
    R->>T: 第 5 轮按标识查询 Tempo
    T-->>R: 返回调用链，证据编号 E002
    R->>L: 第 6 轮继续沿用摘要并发送新增历史
    L-->>R: 最终回答
```

该用例共 6 轮主模型决策、1 次额外摘要请求、5 次工具执行，只请求 Loki 一次。精简日志仅在第 2、3 轮按工具结果计量。第 4 至 6 轮复用同一摘要。`E001` 仍有 12 条日志，`E002` 的采集轮次为 5。

### 单条压缩的历史对照

下表保留 Phase 5.4 单条工具结果压缩的离线对照，未使用历史摘要。当前回归用例用高于样本大小的阈值作为未压缩对照。两组都启用证据，直接构造 `AgentLoop`，保持相同工具返回和工具定义，只改变压缩阈值。数字为各逻辑轮输入的本地估算之和，不能用于推算模型费用或其他调查的节省比例。

| 用例 | 阈值 | 未精简 | 已精简 | 减少 |
| --- | ---: | ---: | ---: | ---: |
| [指标名发现与模拟 HTTP 重试](../tests/test_openai_compatible.py)，2 轮 | 128 | 2,880 | 2,054 | 826（28.68%） |
| [Loki → 回读第二条日志 → Tempo](../tests/integration/test_evidence.py)，4 轮 | 512 | 18,688 | 13,552 | 5,136（27.48%） |

第一组验证重试时请求正文逐字节一致。第二组的目标 `trace_id` 只出现在省略的日志中，回读后才用于查询 Tempo。两次调查各访问 Loki 一次，均保留 12 条原始日志。
