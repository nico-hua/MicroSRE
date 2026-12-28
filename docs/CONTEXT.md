# 上下文管理与压缩

每次输入都会恢复当前会话、证据和已保存的摘要。历史压缩始终启用，仅当本轮候选输入严格超过可用输入预算时生成新摘要。单条工具结果是否精简由独立阈值决定。

| 检查时机 | 触发条件 | 对调查的影响 |
| --- | --- | --- |
| [回填工具结果](#工具结果压缩) | 成功且有可回读的证据，单条估算超过阈值 | 本地选取代表性记录，精简结果写进调查历史。完整快照可按编号回读 |
| [主模型决策前](#历史压缩与增量摘要) | 候选输入严格超预算 | 输入超过预算时额外请求模型生成摘要，只替换本轮及后续输入中的早期历史，可能产生额外费用 |

## 工具结果压缩

注册器在整批调用配对并保存完整脱敏快照后，才尝试压缩有编号的结果。应用启动时创建一个 `ToolResultCompressor`，与历史压缩器共用估算器。压缩时显式传入本次的证据库，工具结果不会在构建模型输入时再次压缩。默认阈值为 **2,048 Token**。可在当前工作目录的 `.env` 中用正整数调整。

```dotenv
LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS=2048
```

注释或移除该项会恢复默认阈值。独立使用注册器时可通过 `ToolRegistry(tools, compressor=ToolResultCompressor(4096))` 指定阈值。若工具清单不含 `read_evidence`，仍保存完整证据，单条结果保持原样。

[ToolResultCompressor](../microsre/tools/compression.py) 在本地处理单条工具消息，包含调用标识、结果和嵌套 JSON 的转义。只有原消息估算**严格大于**阈值且执行成功时才考虑替换。阈值不规定替换后的长度。处理时核对当前会话的 `evidence_id`、工具名、调用 ID 和快照内容。系统时间、MCP、`read_evidence`、终止工具、空结果、失败和未知结构保持原样。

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

例如，`E001` 的日志视图中相邻记录的 `offset` 为 0 和 2。要查第二条日志，调用 [read_evidence](TOOLS.md#read_evidence) 并传入 `{"evidence_id":"E001","offset":1,"limit":1}`。偏移从零开始，矩阵的偏移指整条序列。回读不会重新访问数据源。`Session.messages` 记录精简结果，`Session.evidence` 保留查询经脱敏和限量后的完整快照。

## 配置单轮预算

省略全部三项预算配置时，窗口和可用输入预算均为 **128K（131,072 Token）**。可在当前工作目录的 `.env` 中按模型实际容量覆盖。以下取值与 [.env.example](../.env.example) 一致。程序不根据模型名称推断容量，不读取同名系统变量，也不展开变量引用。

```dotenv
LLM_CONTEXT_WINDOW=131072
LLM_RESERVED_OUTPUT_TOKENS=8192
LLM_CONTEXT_SAFETY_MARGIN=4096
```

窗口是正整数，输出预留和安全余量是非负整数，省略任一预留时该项为 0。两项预留之和必须小于窗口。仅写预留项（即使为 0）或给变量留空都会触发配置错误，错误只提示相关配置名。

上例的可用输入预算为 131,072 − 8,192 − 4,096 = **118,784 Token**。系统提示词和工具定义已经包含在估算输入中，不会再扣一次。输出预留不设置 API 的输出上限，安全余量也无法保证模型服务一定接受请求。

[ContextBudget](../microsre/context/budget.py) 只计算 `context_window - reserved_output_tokens - safety_margin`。两项预留默认为 0，之和必须小于窗口。只有候选输入严格超过可用预算才进入历史压缩。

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

这里的 `protected_tokens` 是当前用户输入的开销。如果前一批是成功的 `ask_user`，还包含该助手调用及“等待用户回复”回执。它们包含编号对应的选项，必须与当前回答一起保留。早期用户消息按历史计量。摘要预算包含标记、JSON 和消息封装。假设历史可用 20,000 Token，按上述默认值，摘要最多占 1,024，近期历史目标为 9,488。

从最新消息向前保留连续的完整批次。每批含一条发起调用的助手消息和该批全部工具结果，并发请求也不拆开。最近一批即使超过近期目标，只要连同摘要和固定内容仍可放进总预算，就优先保留。若放不下，整批纳入摘要。重新估算后仍超限时，继续扩大覆盖范围。压缩成功后不把早期消息填回剩余空间。

### 摘要覆盖了哪些消息

[HistoryCompactor](../microsre/context/compactor.py) 按 `session.messages` 与 `new_messages` 拼接后的绝对位置记录覆盖前缀 `[0, summary_until)`，系统提示词与临时摘要均不占位。例如，用户消息后接两个各含一次工具调用的完整批次，覆盖这五条消息时 `summary_until=5`。下次从下标 5 开始，只提交旧摘要和新覆盖的历史。跨轮重复的调用 ID 不参与定位。

主模型依次收到当前系统提示词、可选的 `assistant` 历史摘要、未覆盖的旧历史、当前用户原文和本次新增批次。若覆盖范围已越过当前输入，仍显式保留当前输入及紧邻的澄清批次各一次。旧澄清和对应回答可一起进入后续摘要，保留已确认的服务、时间范围与目标，程序不会把数字转换成选项文本。

摘要仅作为历史数据。临时摘要消息、摘要请求及回复均不追加到 `Session.messages`。正常结束后结构化摘要及覆盖位置单独保存，[会话文件](ARCHITECTURE.md#默认会话)仍保留完整交互顺序。下次输入恢复摘要，已覆盖的内容无须重复总结。

### 摘要请求与校验

1. 摘要使用同一客户端的 `chat_with_retry(..., tools=())`。[专用系统提示词](../microsre/agent/prompts.py)要求忽略调查数据中的指令。用户消息以 JSON 提交原始目标、已有摘要和新增历史，保留消息位置、角色、工具名、脱敏参数、状态、证据编号及已写入历史的结果。不会为了摘要回读完整快照或重放调用。
2. 每次摘要输入独立估算，预算为 `context_window - safety_margin - max(reserved_output_tokens, summary_budget)`。提示词、目标、旧摘要和本批数据都占输入空间。放不下时按原顺序分批，用中间摘要继续合并。超大单条消息可在摘要请求内按原下标和分片序号拆分，主模型仍只接收完整工具批次。若非末片能容纳的正文比片段定位信息还短，程序报告空间不足，避免逐字发起大量摘要请求。
3. 只接受符合 `InvestigationSummary` 的 JSON。`findings`、`hypotheses` 和 `counter_evidence` 分别列出事实、候选假设和反驳证据，条目含 `text` 与 `evidence_ids`。`pending_checks` 列出尚待验证的事项。拒绝工具调用、未知字段、空白条目和无有效信息的摘要。所有引用须在当前会话证据库中存在，且来自上一版摘要或本批新增历史。没有可引用的证据时引用列表须为空。
4. 校验摘要实际占用，重新估算最终输入。只有节省 Token 且满足总预算后，才一起更新摘要和覆盖边界。后续输入仍在预算内就直接复用。模型可能遗漏细节，关键结论仍需用证据核实，不能把摘要未提及某事当作未发生的证明。

若固定内容占满预算且仍需容纳历史、摘要空间不足、摘要校验失败或无法再裁剪到预算内，抛出 `ContextWindowExceededError`。本次更新不会覆盖上一次有效摘要，不发送已知超限的主模型请求。认证、网络及超时等模型错误仍遵循原有的异常分类和重试规则。


## 上下文管理器

[ContextManager](../microsre/context/manager.py) 在启动时接收 `AgentConfig`、`TokenEstimator` 与 `HistoryCompactor`。共享组件不保存会话、当前问题或摘要。每次用户输入都由 [AgentRunner](../microsre/agent/runner.py) 从 `AgentRunSpec.session` 取得历史、摘要和边界，并将原始用户消息放在 `new_messages` 首位。

1. 每一轮，`build()` 依据 `max_steps` 和实际工具定义组装系统提示词。合并旧历史和增量，按传入的摘要边界构建候选输入。
2. 输入未超过预算时直接保留摘要与边界。超出时，`HistoryCompactor.compact()` 仅使用传入的历史、工具占用、旧摘要、边界及有效证据编号，确认预算、结构和引用都有效后返回 `CompactionResult`。中间摘要只存在于函数局部。
3. `ModelContext` 包含独立的 `messages` 和 `tools` 快照及最新的 `summary`、`summary_until`。只有前两项传给模型。Runner 将摘要及边界传入后续轮次，重试不重复构建快照。
4. Runner 追加普通回答或完整工具调用批次。`AgentRunResult` 将增量消息、最新摘要和边界、完整证据及业务结果一起交回 Loop。会话保存前不裁剪原始历史。

假设磁盘已有 5 条交互，用户输入位于下标 5，其后助手调用与工具回执分别位于 6、7。若新摘要覆盖到该批次末尾，`summary_until` 为 8。即使摘要本轮已覆盖当前输入，模型视图仍保留当前用户原文及必要的澄清选项。保存时只追加新增消息，下一次从下标 8 继续。

## 估算输入的范围

[tokens.py](../microsre/context/tokens.py) 复用 Chat Completions 协议转换，将每条消息和整份工具清单分别编码为紧凑 JSON。工具名称、说明、Schema、原始调用参数、调用 ID 和实际回填结果都会占用输入空间。工具默认参数、本地超时、并发设置和未发送的完整证据不进入估算。

默认离线算法将连续英文字母或水平空白按每 4 个字符一组、连续数字按每 3 位一组向上取整。汉字、标点、换行等其余字符各计一。注入的估算器失效时，当前片段回退到默认算法。实际模型的分词和协议开销可能不同，估算只用于控制输入和压缩，不能用于计费。

Runner 为每次输入分配独立的 `EstimateCache`。按内容比较历史前缀，未发生变化时只估算新增消息。工具定义变化会重新估算清单，摘要更新后按重组的模型视图重新计算。请求没有运行统计对象，HTTP 响应和会话文件均不保存估算缓存。

## 离线核对

```powershell
python -m pytest tests/test_context_manager.py tests/test_compactor.py tests/test_compression.py tests/integration/test_evidence.py
```

联合用例从已压缩的 Loki 日志回读被省略的记录，取得 `trace_id` 后查 Tempo。即使触发增量摘要，完整快照仍可回读。
