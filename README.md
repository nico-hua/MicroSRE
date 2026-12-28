# MicroSRE

MicroSRE 是面向分布式微服务的智能故障诊断 Agent。项目目标是让大模型按需调用只读工具，关联监控指标、分布式调用链和日志，生成附有证据的故障诊断报告。

默认注册系统时间工具、[证据读取工具](docs/TOOLS.md#read_evidence)和三个[终止工具](docs/TOOLS.md#终止工具)。Python API 和 CLI 的 `ask` 都支持结构化诊断报告、澄清问题和文本回复，默认延续当前工作目录的会话。[按需启用数据源](#配置工具与数据源)后，Agent 可以用指标定位异常时段，检索相关日志，再按日志中的 `trace_id` 核对跨服务调用、耗时和错误传播路径。还可以查询本机 Compose 项目的容器状态和历史事件。通过 MCP（Model Context Protocol，模型上下文协议）还可接入外部只读工具。运行[离线测试](#工具调用)无需密钥或外部服务。

**`ask` 会请求真实模型，可能产生费用。** `tools list` 无需模型，不查询 Prometheus、Loki 或 Tempo，不启动 Docker 子进程，但会连接已启用的 MCP 服务获取工具清单。

想观察一次服务故障如何沿 HTTP 调用链传播，可以单独启动[微服务实验环境](#微服务实验环境)，无需安装 Agent 或配置模型。

[多数据源联合诊断验收](docs/VALIDATION.md)记录了正常运行、依赖停机、采集器失联和历史回溯六个场景，包含复现命令、实测证据和逐次模型用量。可先运行 `python -m pytest -v tests/integration/test_diagnosis.py` 离线验证 8 个工具的协作。真实模型仍可能越窗查询或耗尽轮数，报告中的时间和归因需要人工核对。

## 安装

需要 **Python 3.11+** 和 **pip**。在仓库根目录选择以下一种方式安装。项目包已移到根目录，使用旧目录布局做过可编辑安装的开发者需要重新执行一次可编辑安装，以便从其他目录启动命令。

只运行命令行工具时，从本地源码安装即可。

```powershell
python -m pip install .
```

参与开发时，使用可编辑安装并包含测试和代码检查工具。修改 Python 源码后，重新运行命令即可看到变化。

```powershell
python -m pip install -e ".[dev]"
```

## 使用

完整参数、按场景编写的命令示例、PowerShell 保存回答和退出码说明见 [CLI 使用指南](docs/CLI.md)。

### 继续或清空会话

每次 `ask` 处理一条输入，命令结束后仍能追问。若模型提供了三个候选项，可以直接发送编号，也可以自由补充说明。

```powershell
python -m microsre ask "帮我排查结账失败。"
# 若模型要求从三个时间范围中选择，按实际选项回答
python -m microsre ask "3"
python -m microsre ask "这个判断有哪些反驳证据？" -v
```

默认会话保存在当前目录的 `.microsre/session.jsonl`。下次提问时，相关历史会发送给当前配置的模型。文件仅做常见凭据脱敏，未加密，请勿输入敏感信息。切换任务或模型前，可运行 `python -m microsre clear` 删除历史、摘要和证据。清空不调用模型，也不需要加载工具。

```powershell
python -m microsre --help       # 查看帮助
python -m microsre --version    # 查看已安装的版本
python -m microsre tools list   # 查看当前启用的工具名称和说明
python -m microsre ask --help   # 查看问答选项
```

直接运行 `python -m microsre` 也会显示帮助。如果 Python 的脚本目录已在 PATH 中，可以使用 `microsre --help` 和 `microsre --version`。

### 配置工具与数据源

`tools list` 和 `ask` 都只从当前工作目录的 `tools.toml` 加载工具配置，无需在 `.env` 中填写数据源地址。没有 `tools.toml` 时，`tools list` 依次列出 `get_current_time`、`submit_report`、`ask_user`、`reply_to_user` 和 `read_evidence`。[配置示例](tools.example.toml)中的 Prometheus、Loki、Tempo 和 Docker 默认关闭，可独立启用。以下示例为 CLI 查询[微服务实验环境](#微服务实验环境)显式选择了一个内置工具。

```toml
[tools]
max_concurrency = 4
builtin = ["get_current_time"]

[prometheus]
enabled = true
url = "http://127.0.0.1:9090"

[loki]
enabled = true
url = "http://127.0.0.1:3100"

[tempo]
enabled = true
url = "http://127.0.0.1:3200"

[docker]
enabled = true
project = "microsre-lab"
```

[独立演练示例](docs/LAB.md#启动独立演练项目)将 Prometheus、Loki、Tempo 分别映射到 `19090`、`13100`、`13200`。请按实际映射填写 HTTP(S) 基础地址，勿包含凭据、查询串或片段。Docker 的 `project` 填实际 Compose 项目名，使用 `-p` 时改成该参数的值。

按上例运行 `python -m microsre tools list` 可依次看到 `get_current_time`、`list_metrics`、`query_prometheus`、`query_loki`、`search_traces`、`get_trace`、`get_containers`、`get_container_events`。可直接运行 [PromQL](docs/CLI.md#直接执行-promql)、[LogQL](docs/CLI.md#直接执行-logql)、[Tempo](docs/CLI.md#直接查询调用链) 和 [Docker 查询](docs/CLI.md#直接查询容器状态和事件)验证数据源，无需模型。

- `builtin` 仅筛选内置工具。省略该行即可注册全部五个工具。`builtin = []` 不加载内置工具。若希望模型能回读证据，需在显式清单中保留 `read_evidence`。
- 每次调查都可[按编号复核查询结果](docs/TOOLS.md#read_evidence)。`read_evidence` 默认出现在 `tools list` 中，开始调查后才绑定当前会话的证据库。
- `max_concurrency` 限制同一轮同时执行的工具调用数，须为正整数，默认 4。设为 1 时严格按请求顺序串行。整批结果始终按原始请求顺序回填。
- `list_metrics` 按字面前缀筛选，默认最多返回 50 个名字。名称可能来自历史序列。
- `query_prometheus` 默认查询当前值。可指定历史时刻、起止时间，或用 `window_minutes` 回看最近 1 到 60 分钟。默认最多返回 10 条序列。对照[实验查询示例](docs/LAB.md#近-30-秒的-promql)时请核对时间、单位和截断标志，空结果不能当作零值或健康证明。
- `query_loki` 默认回看最近 5 分钟，最多返回 20 条日志或 20 条聚合序列。可[按指标异常窗口回查日志](docs/LAB.md#从指标回查日志)，再用 `request_id` 或 `trace_id` 关联同一次请求。
- 已知 `trace_id` 时用 `get_trace` 查看按父子关系排列的 Span（一次操作的追踪记录）。没有标识时可用 `search_traces` 按 TraceQL 搜索候选调用链。详见[工具示例](docs/TOOLS.md#search_traces)。
- [Docker 只读工具](docs/TOOLS.md#get_containers)要求本机 Docker CLI 和本地引擎访问权限。`get_containers` 查看当前状态，`get_container_events` 回查指定时段的启停等事件。事件历史有限，空结果不能排除故障。

### 接入只读 MCP 工具

MCP 默认禁用，当前仅支持 Streamable HTTP。下面的示例需要已有的 MCP 服务。请确认服务可信、工具只读且服务端已限制写权限，再在 `tools.toml` 中填写实际端点并启用服务。

```toml
[mcp_servers.kubernetes]
enabled = true
url = "http://localhost:8001/mcp"
allowed_tools = ["list_pods", "get_pod_logs"]
```

`allowed_tools` 必须精确填写服务端工具原名。运行 `python -m microsre tools list` 核对注册结果，无需 `.env` 或模型服务。上例会在系统工具和已启用的指标、日志、调用链和容器工具之后列出 `kubernetes__list_pods` 和 `kubernetes__get_pod_logs`。服务发现失败时命令会报错退出。

使用 `ask` 前，请确认允许把工具描述和查询结果发送给配置的模型服务。远端日志应在数据源侧脱敏。命名限制、调用示例和排查步骤见 [CLI 使用指南](docs/CLI.md#接入只读-mcp-工具)。

### 提问与故障调查

按[模型配置](#模型配置与文本问答)填写当前工作目录的 `.env`。启用工具时请选择支持 Chat Completions Function Calling（工具调用）的模型。每次执行都是独立的一次问答。

```powershell
python -m microsre ask "什么是微服务？"
python -m microsre ask "请查询当前系统时间，并给出 Unix 时间戳。" -v
# 以下命令需要先启用 Prometheus
python -m microsre ask "请调用 list_metrics 列出 microsre_ 开头的指标名，说明结果是否截断。" -v --max-steps 5
python -m microsre ask "请先发现可用指标，再用 PromQL 检查近 5 分钟各接口 QPS，指出缺少样本的时段。" -v
python -m microsre ask "检查近 5 分钟 PostgreSQL 和 Redis 的可达性，分别核对 Exporter 抓取状态、数据库指标和业务依赖错误。" -v
# 同时启用 Prometheus、Loki 和 Tempo，并确认查询结果可发送给模型服务
python -m microsre ask "检查最近 10 分钟的结账错误率。若有异常，查同一时段的日志，按 trace_id 核对调用链，区分直接错误和上游传播。" -v
```

工具结果用 `source` 标明来源。`system_clock` 表示本机系统时间，`prometheus`、`loki` 和 `tempo` 分别表示指标、日志和调用链服务，`mcp` 结果还包含具体服务名和工具名。

`ask -v` 会标出成功查询的编号，如 `E001`。需要复核时模型可按页读取当前会话的脱敏快照，无需再次访问数据源。同一会话连续编号，清空后重新从 `E001` 开始。历史证据只代表采集时的状态。原始查询已经截断的部分无法通过翻页补回。读取页进入调查历史，即使原查询已被摘要覆盖也能按编号复核。

| 选项 | 作用 |
| --- | --- |
| `--verbose`、`-v` | 调查结束后显示脱敏工具记录、逐轮上下文、模型轮数与实际请求数、工具请求与执行数、重试次数、Token 用量、总耗时及停止原因。 |
| `--max-steps` | 限制模型调用轮数，必须为正整数。命令行优先于 `.env` 中的 `AGENT_MAX_STEPS`，均未指定时为 10 轮。 |

`ask` 的标准输出展示文本、带编号的澄清选项或诊断报告，详细记录和错误写入标准错误。退出码 `0` 表示成功，`1` 表示会话操作、工具装配或模型请求失败，`2` 表示参数或配置错误，`3` 表示已达到最大轮数且调查未完成，`130` 表示用户中断。

## 模型配置与文本问答

客户端仅从**当前工作目录下的 `.env`** 读取模型配置，不使用系统环境变量、变量插值或其他目录的配置。查看帮助、版本和运行离线测试均无需创建该文件。

在仓库根目录运行示例时，如果还没有 `.env`，可复制 [.env.example](.env.example) 为 `.env`，然后在本地填写以下字段。不要将密钥写入示例文件或提交到 Git。

| 配置项 | 说明 |
| --- | --- |
| `LLM_API_KEY` | 必填，模型服务的 API Key |
| `LLM_BASE_URL` | 必填，服务的 HTTP(S) 基础地址。例如 `https://example.invalid/v1`，请换成实际地址，保留所需版本路径，省略 `/chat/completions`、凭据和查询参数 |
| `LLM_MODEL` | 必填，服务端支持的模型名称 |
| `LLM_TIMEOUT_SECONDS` | 单次模型请求的网络超时，默认 30 秒。必须是有限正数，允许小数。每次重试使用同一设置 |
| `LLM_MAX_RETRIES` | 每轮模型请求的额外重试上限，默认 2 次。必须是非负整数，填 0 关闭 |
| `LLM_CONTEXT_WINDOW` | 上下文窗口为正整数，默认 128K（131,072 Token） |
| `LLM_RESERVED_OUTPUT_TOKENS` | 输出预留，非负整数 Token，默认 0 |
| `LLM_CONTEXT_SAFETY_MARGIN` | 安全余量，非负整数 Token，默认 0 |
| `LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS` | 单条工具消息压缩阈值，正整数，默认 2,048 Token |
| `DEFAULT_SUMMARY_MAX_TOKENS` | 摘要消息的估算 Token 上限，正整数，默认 1024 |
| `DEFAULT_RECENT_HISTORY_RATIO` | 扣除固定输入和摘要预算后保留近期历史的目标比例，默认 0.5，严格介于 0 和 1 之间 |
| `AGENT_MAX_STEPS` | 最大模型轮数，默认 10。必须是正整数，命令行 `--max-steps` 可覆盖 |

`AGENT_MAX_STEPS` 限制主模型决策轮数。工具请求数、累计 Token 和总耗时仅用于统计。旧版 `.env` 中的这三项上限和全局工具超时配置会被忽略。

[单轮输入预算](docs/CONTEXT.md#配置单轮预算)等于窗口减去两项预留。使用预留项须同时指定窗口，预留之和必须小于窗口。`ask -v` 会显示预算使用率峰值、预警与超出轮数。使用示例中的两项预留后，可用输入预算为 118,784 Token。

会话持久化、证据保存及以下两种压缩始终启用。

- **[精简单条工具结果](docs/CONTEXT.md#工具结果压缩)**。默认阈值为 2,048 Token，可用 `LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS` 调整。先保存完整的安全快照，再把超过阈值、可逐条回读且估算确有节省的结果精简后写入 `AgentResult.messages`。此步骤完全在本地执行。
- **[历史增量摘要](docs/CONTEXT.md#历史压缩与增量摘要)**。按模型实际容量调整 `LLM_CONTEXT_WINDOW`。决策前若输入严格超预算，程序会额外调用同一模型，可能产生费用。早期完整工具批次由结构化摘要替代，调查历史和证据不变。无法安全满足预算时报告错误，避免发送已知超限的主请求。

以下 Python 示例只进行文本问答。`AgentLoop` 本身不会加载 `tools.toml`。运行示例会发出真实请求，可能产生费用。修改 `.env` 后，重新加载配置并创建客户端。

```python
from microsre.agent.loop import AgentLoop
from microsre.config import load_run_settings
from microsre.context.manager import ContextManager
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.tools.registry import ToolRegistry

settings, config = load_run_settings()
registry = ToolRegistry([])
with OpenAICompatibleClient(settings=settings) as client:
    agent = AgentLoop(
        llm=client, registry=registry, config=config, context_manager=ContextManager()
    )
    result = agent.run("请简单介绍微服务架构。")
    print(result.final_answer)
```

客户端复用同步连接，使用非流式 Chat Completions。SDK 自动重试始终关闭。[LLMClient.chat_with_retry()](microsre/llm/base.py) 对连接失败、请求超时、临时限流及可恢复的服务故障按轮重试，默认依次等待 1 秒、2 秒。认证、配置、额度耗尽、永久请求和协议错误直接抛出，调用方可捕获 [LLMError](microsre/llm/exceptions.py)。

### 一次调查如何执行

1. [AgentLoop](microsre/agent/loop.py) 加载或新建默认会话，创建本次调查的统计，分别调用 `ToolRegistry.for_run()` 和 `ContextManager.for_run()` 隔离执行状态。上下文管理器组装初始消息后，调用一次 [AgentRunner.run(spec)](microsre/agent/runner.py)。
2. 每个逻辑轮次，执行器用 `ContextManager.build()` 准备一次输入，交给客户端获取决策。客户端可在本轮内多次尝试，每次使用独立副本。`ExecutionStats.record_round()` 汇总尝试次数和用量。
3. 若模型请求工具，`ToolRegistry.execute_for_step()` 执行整批、核对调用标识并按需保存证据。`ContextManager.build_tool_messages()` 按需精简结果，执行器按请求顺序追加全部工具消息。执行器正常返回后，`AgentLoop` 原子保存会话并记录总耗时。详见[执行流程图](docs/ARCHITECTURE.md#agent-loop-执行流程)。

自定义模型客户端继承 `LLMClient` 并实现 `chat(messages, tools)`，每次只发一个请求。重试次数由 `AgentConfig.max_retries` 指定，等待策略由模型客户端管理。离线测试可向客户端注入 `sleep`，向 `ToolRegistry` 注入工具计时用的 `clock`。

### 如何读执行统计

- 重试增加实际模型请求数和总耗时，沿用本轮消息，不重复执行已完成的工具。模型轮数只统计每轮的首次请求。
- 工具请求数包含未知工具、无效参数及重复请求。实际执行数只统计进入工具实现的次数，包含执行失败和超时。
- [逐轮上下文表](docs/CONTEXT.md)并列显示本地估算输入和服务端实际输入。用峰值轮的分工具统计定位占用较大的结果。按轮累计估算包含重复发送的历史，同轮重试只计一次。
- 摘要请求、重试和用量单独展示，不占决策轮次。调查总用量包含服务端报告的摘要用量，缺报时显示未知或不完整。总耗时包含模型请求、重试等待和工具处理。
- 无工具请求时使用 `final_answer`。终止工具成功后按[工具类型](docs/ARCHITECTURE.md#停止原因与调查结果)立即结束。其他情况按顺序完整回填，末轮仍无输出时返回 `max_steps`。

每个工具默认超时 30 秒，从实际执行开始计时，校验和排队时间只计入调查总耗时。开发者可在工具类或实例上设置 `timeout_seconds = 60.0` 等有限正数。模型无法通过查询参数修改时限。支持超时的工具可把秒数传给底层 I/O，普通同步调用需要等函数返回才能判定超时。迟到的结果会被丢弃并回填 `tool_timeout`。详见[执行控制与统计](docs/ARCHITECTURE.md#执行控制与统计)。

## 工具调用

各工具的用途、参数、返回示例和实现过程见 [Agent 工具设计](docs/TOOLS.md)。

在仓库根目录运行以下离线测试。它们使用测试替身和 `httpx.MockTransport`，验证指标、日志、调用链和容器查询、工具加载，以及模型下一轮收到的工具结果是否与原 `tool_call_id` 配对。

```powershell
python -m pytest -v tests/test_prometheus.py tests/test_prometheus_loader.py
python -m pytest -v tests/test_prometheus_query.py tests/test_prometheus_results.py
python -m pytest -v tests/test_loki.py tests/test_loki_loader.py
python -m pytest -v tests/test_tempo.py tests/test_tempo_loader.py
python -m pytest -v tests/test_docker.py tests/test_docker_loader.py
python -m pytest -v tests/test_evidence.py tests/integration/test_evidence.py
python -m pytest -v tests/test_terminal.py tests/integration/test_terminal_flow.py
python -m pytest -v tests/test_openai_compatible.py::test_cli_investigates_payment_via_sdk
```

要在 Python 中使用与 CLI 相同的工具配置，在 [`load_tool_registry()`](microsre/tools/loader.py) 的 `with` 块内完成调查。退出时释放客户端和连接。以下示例需要[启用 Prometheus](#配置工具与数据源)，会请求真实模型，可能产生费用。

```python
from microsre.agent.loop import AgentLoop
from microsre.config import load_run_settings
from microsre.context.manager import ContextManager
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.tools.loader import load_tool_registry

settings, config = load_run_settings()
with load_tool_registry() as registry, OpenAICompatibleClient(settings=settings) as client:
    agent = AgentLoop(
        llm=client, registry=registry, config=config, context_manager=ContextManager()
    )
    result = agent.run("先查找 microsre_http_ 开头的指标名，再用 PromQL 查询各接口 QPS。")
    if result.report:
        print(result.report.model_dump_json(indent=2))
    elif result.clarification:
        print(result.clarification.question, result.clarification.options)
    else:
        print(result.final_answer or result.stop_reason)
```

每次 `run()` 开始时，`ContextManager` 根据本次 `max_steps` 组装系统提示词。CLI 和 Python 调用使用同一套规则。

[load_run_settings()](microsre/config/__init__.py) 读取一次当前目录的 `.env`，分别生成客户端配置与 [AgentConfig](microsre/config/agent.py)。后者统一管理最大轮数、重试次数、输入预算、工具结果压缩阈值、摘要长度和近期历史保留比例，不含模型凭据。离线使用时可以直接构造 `AgentConfig()`。

`AgentLoop` 接收已装配的注册器。`ToolRegistry()` 默认注册五个内置工具，`ToolRegistry([tool])` 只注册指定的[本地工具](microsre/tools/base.py)。未注册 `read_evidence` 时仍保存证据，单条结果保持完整，以免模型无法回读被省略的记录。

如需提交报告，保留 `submit_report`。没有可引用的证据时，报告只能说明证据不足并给出核实方法。澄清请求会结束本次执行，下一次 `agent.run(question)` 接收原样回答。用 `agent.clear_session()` 清空，隔离调查可传入 `session_manager=SessionManager(path)`，从 `microsre.session.manager` 导入。

有工具时客户端设置 `tool_choice="auto"`。模型可以直接回答或同时请求多个普通工具，终止工具必须单独调用。普通工具的结果会发送给配置的模型服务，请先脱敏。

系统时间、Prometheus、Loki、Tempo、Docker 工具与不同 MCP 会话之间可以并发。同一 MCP 会话内的调用按原顺序串行。自定义工具默认独占执行，只有确认线程安全后才应声明 `supports_concurrency = True`。

客户端支持 `tool_calls`，旧版 `function_call` 会触发 `LLMUnsupportedToolError`。调用标识重复、参数无法解析为 JSON 对象等协议错误会触发 `LLMInvalidResponseError`。普通工具的参数校验失败会回填 `invalid_arguments` 供模型修正。终止工具失败也会回填具体错误，交给剩余轮次自行修正。

普通工具在一次输入内按请求顺序跨轮判重。同名同参的连续请求从第 4 次起收到 `duplicate_call`。遇到截断时，可缩小查询范围，例如将前缀从 `microsre_` 细化为 `microsre_http_`。以下命令可离线检查并发上限、同一会话排队及最后一轮的回填顺序。

```powershell
python -m pytest -v tests/test_concurrency.py tests/test_mcp_concurrency.py
python -m pytest -v tests/test_execution.py::test_all_requests_run_even_when_last_batch_exceeds_thirty
```

## 微服务实验环境

[lab/](lab/) 用 Docker Compose 启动 Gateway、Order、Payment、PostgreSQL 和 Redis。可以结账、查单、重放请求，在 Grafana 中对照 Prometheus 指标、Loki 业务日志和 Tempo 调用链，定位单笔请求失败的环节。Payment 只模拟支付，不扣款。Agent 还可[核对容器状态与历史事件](docs/LAB.md#核对容器状态和历史事件)，不读取 `lab/runs/` 演练报告。

在仓库根目录打开 PowerShell，启动 Docker，使用支持 [`post_start`](https://docs.docker.com/reference/compose-file/services/#post_start) 的 Docker Compose 2.30.0 或更高版本。第一次运行时用 Python 在已忽略的 `lab/.env` 中生成随机数据库密码。后续沿用该文件，不要提交、展示或覆盖它。PostgreSQL 监控使用独立的非超级用户账号。已有数据卷请按[数据库监控升级步骤](docs/LAB.md#数据库监控)操作，无需在 `lab/.env` 中增加监控密码。

下列端口只绑定 `127.0.0.1`。如有冲突，在启动前设置对应的环境变量，并替换下文链接中的端口。Grafana 允许匿名查看和查询，仅限本机实验使用。

| 服务 | 默认端口 | 环境变量 |
| --- | ---: | --- |
| Gateway | 18080 | `LAB_GATEWAY_PORT` |
| Grafana | 3000 | `LAB_GRAFANA_PORT` |
| Prometheus | 9090 | `LAB_PROMETHEUS_PORT` |
| Loki | 3100 | `LAB_LOKI_PORT` |
| Tempo | 3200 | `LAB_TEMPO_PORT` |

Compose 默认通过 OpenTelemetry Collector 导出业务日志和调用链。启动前可分别设置 `$env:LAB_LOGS_ENABLED = 'false'` 或 `$env:LAB_TRACING_ENABLED = 'false'` 关闭对应导出。关闭追踪后仍能按 `request_id` 关联日志。关闭日志导出后仍保留容器标准输出。

```powershell
if (-not (Test-Path -LiteralPath lab/.env)) {
    python -c "from secrets import token_hex; open('lab/.env', 'x', encoding='ascii').write('LAB_POSTGRES_PASSWORD=' + token_hex(32) + '\n')"
}
docker compose --env-file lab/.env -f lab/compose.yaml up --build -d --wait

$port = if ($env:LAB_GATEWAY_PORT) { $env:LAB_GATEWAY_PORT } else { '18080' }
$gateway = "http://127.0.0.1:$port"
Invoke-RestMethod -Uri "$gateway/health"
$checkout = @{
    Method = 'Post'
    Uri = "$gateway/checkout"
    ContentType = 'application/json'
    Headers = @{ 'Idempotency-Key' = [guid]::NewGuid().ToString() }
    Body = '{"amount_cents":2599,"currency":"CNY"}'
}
$order = Invoke-RestMethod @checkout
$order
Invoke-RestMethod -Uri "$gateway/orders/$($order.order_id)"
```

结账和查单都应返回 `paid`。保持 `$checkout` 不变，再执行 `Invoke-RestMethod @checkout` 应得到相同的订单号和支付号。继续在同一窗口[验证重复支付与冲突](docs/LAB.md#验证重复支付与冲突)或[复现依赖故障](docs/LAB.md#按请求标识定位故障)。

打开 [MicroSRE Overview](http://127.0.0.1:3000/d/microsre-overview/microsre-overview)，按服务对照 QPS、5xx 比例、P95 延迟和依赖错误。正常请求可在 [Explore](http://127.0.0.1:3000/explore) 中选择 Loki，用 [LogQL 示例](docs/LAB.md#logql-示例)查找。发生错误时，展开仪表盘底部的日志，点击「查看调用链」，再从目标 Span 回查同一服务的日志。详见 [Grafana 关联查询](docs/LAB.md#grafana-关联查询)。

Prometheus 每 5 秒抓取三个应用及两个 Exporter（指标导出器）。在[目标页](http://127.0.0.1:9090/targets)核对五个目标，再到[查询页](http://127.0.0.1:9090/query)执行[监控示例](docs/LAB.md#prometheus-监控)。若已改端口，请替换链接中的 9090。

打开 [MicroSRE Databases](http://127.0.0.1:3000/d/microsre-databases/microsre-databases)，对照 Exporter 的抓取状态 `up` 与数据库可达性 `pg_up`、`redis_up`。若抓取失败，数据库状态仍需核实。点击顶部的「业务概览」，检查同一时段的依赖错误。Agent 可用 `list_metrics` 发现 `pg_`、`redis_` 指标，再用 `query_prometheus` [查询数据库指标](docs/LAB.md#数据库监控)，无需直连数据库。

启用追踪后，从 Gateway 结账日志复制 `trace_id`，通过 Tempo 的 `GET /api/traces/{trace_id}` 回查调用树。首次启动请先等 [Tempo 就绪](http://127.0.0.1:3200/ready)，批量导出也需要几秒。可通过 [ToolRegistry](docs/LAB.md#使用工具核对调用链) 或 [PowerShell](docs/LAB.md#从日志查询-tempo) 查看每一跳的父节点、耗时和错误类型。

本机 Python 环境有 HTTPX 时，可用[流量工具](docs/LAB.md#本机流量工具)生成一分钟混合流量，**会写入实验订单**。

```powershell
python -m lab.traffic --port $port --rps 5 --duration 60
```

实验结束后执行以下命令。PostgreSQL 订单、Prometheus 指标、Loki 日志和 Tempo 追踪数据分别保留在独立命名卷中。日志和追踪的保留期均为 24 小时。Redis 的临时回执会丢失。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml down
```

### 自动故障演练

[演练工具](lab/scenarios/)仅操作显式指定的本地独立项目，拒绝默认项目 `microsre-lab`。在默认端口空闲时，可沿用上面的 `lab/.env`，在仓库根目录运行以下示例。**停止 Redis 会丢失该实验项目的临时支付回执。**

```powershell
python -m lab.scenarios list
$project = 'microsre-drill-' + [guid]::NewGuid().ToString('N')
docker compose --env-file lab/.env -f lab/compose.yaml -p $project up --build -d --wait
python -m lab.scenarios run redis-down --project $project
```

演练自动生成流量，正常、故障、恢复阶段默认各 60 秒。查看终端汇总和 `lab/runs/<run_id>.json`，确认恢复成功后，可将 `redis-down` 换为 `postgres-down` 或 `payment-down`。参见[场景对照与复现步骤](docs/LAB.md#自动故障演练)和[手动演练](docs/LAB.md#持续流量下停止和恢复-redis)。

查看完 Grafana 后，在同一窗口关闭该独立项目并保留数据卷。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project down
```

## 本地开发

Agent 源码位于 [microsre/](microsre/)，测试位于 [tests/](tests/)。Agent 依赖、命令行入口和开发检查配置统一在 [pyproject.toml](pyproject.toml) 中维护。`microsre` 是隐式命名空间包，根目录仅用 [`__main__.py`](microsre/__main__.py) 启动 CLI。

| 子包 | 职责 |
| --- | --- |
| [cli](microsre/cli/) | Typer 命令、依赖组装、终端展示与脱敏 |
| [config](microsre/config/) | 读取当前目录的 `.env` 和 `tools.toml`，校验轮数、模型和工具设置 |
| [agent](microsre/agent/) | 调查生命周期、同步决策循环、消息、统计与系统提示词 |
| [context](microsre/context/) | 回填时精简工具结果，决策前估算 Token、按预算生成增量摘要并构建输入快照 |
| [diagnosis](microsre/diagnosis/) | 管理会话内的证据快照、按编号读取、诊断报告模型和引用校验 |
| [session](microsre/session/) | 校验并原子保存当前目录的单个默认会话 |
| [llm](microsre/llm/) | 模型客户端基类、请求重试、OpenAI 兼容客户端与协议转换 |
| [tools](microsre/tools/) | 按配置加载系统、Prometheus、Loki、Tempo、Docker 和 MCP 工具，管理连接，统一注册、校验和执行 |

在仓库根目录运行 Agent 离线测试并查看覆盖率。默认不收集 `lab/tests/`，无需安装实验服务依赖。

```powershell
python -m pytest -v --cov=microsre
```

使用 Ruff 检查代码和格式，使用 mypy 检查类型。

```powershell
python -m ruff check .
python -m ruff format --check .
python -m mypy microsre
python -m pip check
```

### 单独验证实验服务

镜像构建只安装[实验运行依赖](lab/requirements.txt)。本地[实验开发依赖](lab/requirements-dev.txt)另含解析配置的 PyYAML 和 mypy 所需的 `asyncpg-stubs`、`types-PyYAML` 类型声明。[实验测试](lab/tests/)在进程内调用服务，替换数据库和 Redis 驱动调用，无需 Docker。先按[安装说明](#安装)安装开发工具，再在仓库根目录执行以下命令。

```powershell
python -m pip install -r lab/requirements-dev.txt
python -m pytest -v lab/tests
python -m mypy lab
```

### 可选的在线测试

文本问答和工具调用两项在线测试默认跳过。配置好 `.env` 后，以下命令会访问真实模型服务，可能产生费用。工具调用测试注入 `FakeTool`，不连接监控系统。

```powershell
python -m pytest -v tests/integration/test_llm_live.py --run-llm-live
```

如需单独验证工具调用，将命令中的测试路径替换为 `tests/integration/test_llm_live.py::test_live_function_calling`。

[开发进度](docs/PROGRESS.md) · [协作规范](AGENTS.md)
