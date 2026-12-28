# 多数据源联合诊断验收

本次验收使用同一套 [8 个只读工具](TOOLS.md)，分别回答三个问题。离线测试验证证据能否按调用标识跨轮传递，真实数据源验证当时能查到什么，真实模型调查验证模型自己选择了哪些证据、最终结论是否站得住。三者不能互相替代。

## 复现环境

### 离线回归

```powershell
python -m pytest -v tests/integration/test_diagnosis.py
```

[六个场景、七个用例](../tests/integration/test_diagnosis.py)使用实际 AgentLoop、ToolRegistry 和工具实现。FakeLLM 回调从工具结果选择路由、请求标识、追踪标识和依赖，HTTPX MockTransport 与注入的 Docker 命令执行器隔离外部访问。脚本中安排了工具请求，不能证明真实模型也会这样调查。

- Redis、PostgreSQL、Payment 以及恢复后的 Redis 四类场景逐跳核对日志和 Span。Payment 另覆盖连接失败和超时两种表现。两个不同数据源的传输用同步屏障验证实际并发，回填顺序仍须匹配模型的请求顺序。
- Exporter 用例用成功支付样本反驳数据库停机假设。证据不全用例覆盖截断、日志超时、空搜索、非法参数、修正查询和模型重试。重试前后模型收到相同历史，已执行工具不会重放。
- FakeClock 测到的退避时间和未报告的 Token 不进入在线基线。默认 pytest 不访问模型或实验服务。
- Phase 5.1 起，同一组回归还对照每次请求的消息数、8 个查询工具与 `read_evidence` 的定义和已回填的工具名称，验证重试复用一条[上下文记录](CONTEXT.md)。下文的历史调查仅保留了累计用量，无法从中还原逐轮峰值。
- 七个离线用例使用 128K 窗口，输出与安全预留共 512 Token，逐轮核对实际输入的估算占比。[模拟 HTTP 测试](../tests/test_openai_compatible.py)另行核对恰好达到预算时的请求正文和重试。此设置仅用于回归，未重跑下文的在线调查。

### 真实实验与隔离

按[启动独立演练项目](LAB.md#启动独立演练项目)准备全新项目和测试卷。以下命令在仓库根目录执行，沿用该项目的 `$project` 和端口变量。先核对项目归属、五个抓取目标以及 Loki 和 Tempo 就绪状态，再发送流量。每次运行使用新的 UTC 窗口，不要照抄下表的历史时间。

本次在 Windows 上使用 Python 3.14.3。项目为 `microsre-lab-p47-b813`，只在本机回环地址发布 Gateway 18447、Prometheus 19447、Loki 13447、Tempo 13547、Grafana 13647。用临时实验口令文件启动，未覆盖已有配置。项目已回收，这组地址和事件只对应当次实验。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project ps
[DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
```

在独立目录准备这次调查的工具配置。下例假定已按 [README](../README.md#安装) 安装 MicroSRE。只在加载工具期间进入临时目录，模型配置仍由仓库根目录的 `.env` 提供。

```powershell
$work = Join-Path ([IO.Path]::GetTempPath()) ("microsre-check-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $work | Out-Null
@"
[prometheus]
enabled = true
url = "http://127.0.0.1:$env:LAB_PROMETHEUS_PORT"
[loki]
enabled = true
url = "http://127.0.0.1:$env:LAB_LOKI_PORT"
[tempo]
enabled = true
url = "http://127.0.0.1:$env:LAB_TEMPO_PORT"
[docker]
enabled = true
project = "$project"
"@ | Set-Content -Encoding ascii -LiteralPath (Join-Path $work 'tools.toml')
Push-Location $work
try { python -m microsre tools list } finally { Pop-Location }
```

确认只有 8 个自带工具。没有启用 MCP，项目名和端口均由操作者指定。不要把演练命令、报告、场景名、预期影响或已知故障目标放进提示词、工具结果或调查会话。实验侧单独负责写订单及停启服务。Agent 不能访问演练报告或执行恢复操作。

### 六个场景

每次只运行一组演练。使用 5 RPS、并发上限 16、查单比例 0.2、种子 42。实验侧在每个阶段切换时记录 UTC 时间。保持同一流量任务和订单池，分别留出至少 30 秒正常、故障和恢复数据。停止 Redis 会清空测试项目中的临时回执。

```powershell
$timing = @('--project', $project, '--rps', '5', '--normal-seconds', '55', '--fault-seconds', '64', '--recovery-seconds', '48')
python -m lab.scenarios run redis-down @timing
# 等恢复并完成本轮取证后，再分别执行下面两条命令。
python -m lab.scenarios run postgres-down @timing
python -m lab.scenarios run payment-down @timing
```

- **S1** 取第一次演练的正常段，结束点早于第一次停机。**S2、S3、S4** 分别选择对应演练停机前约 15 秒至停机后约 40 秒。**S6** 在 Redis 恢复后回查，沿用 S2 开始时间，结束时间移至恢复后至少 35 秒，同时覆盖停止和启动。尽快取证，Docker 历史事件可能已经淘汰。
- **S5** 在其他演练结束后单独执行。用下列命令在一个终端启动流量，在另一个已设置相同项目和端口的终端只停 Redis Exporter，保持数据库运行。正常约 40 秒、停采约 63 秒、恢复约 39 秒。窗口也要包含停采前的正常样本。

```powershell
# 终端一
python -m lab.traffic --port $env:LAB_GATEWAY_PORT --rps 5 --duration 150
# 终端二，核实独立项目和流量后执行
if (-not $project -or $project -eq 'microsre-lab') { throw '需要独立实验项目' }
$dc = @('compose', '--env-file', 'lab/.env', '-f', 'lab/compose.yaml', '-p', $project)
try {
    docker @dc stop redis-exporter
    if ($LASTEXITCODE) { throw '停止采集器失败' }
    Start-Sleep -Seconds 63
} finally {
    docker @dc start redis-exporter
}
```

本次由实验侧调用相同的 `run_scenario` 与 `run_traffic`，使用 UTC 时钟记录阶段边界，临时报告与查询进程隔离。正常、故障和恢复按时间窗口分别检查，用户输入只含下面的中性问题和环境信息。

## 取证与模型输入

### 先验证工具

在临时工具目录按 [CLI 指南](CLI.md#直接执行-promql)创建 `ToolCall`，通过 `load_tool_registry()` 和 `registry.execute()` 或 `execute_batch()` 查询。只保留汇总，不把这里选出的查询、标识或结果预填给模型。每个场景先完成下面的人工核查，再启动新的 AgentLoop。

1. 通过 `get_current_time` 核对 UTC 时间，取整秒的 `start` 和 `end`。用 `list_metrics` 分别检查 `microsre_`、`pg_`、`redis_`。每个前缀在本次实验中各发现 9 个指标名。名称不代表该时段一定有样本。
2. 将下列表达式分别传入 `query_prometheus`，使用同一窗口、`step_seconds=5`、`limit=25`。按 `instance` 关联抓取与可达性。看请求速率是否有流量，再看哪些路由出现 5xx。计数器可能保留此前的错误，不能仅看累计值。`rate` 每个点向前看 30 秒，入口切换附近的点混有前一阶段的流量。
3. 在同一窗口分别抽查两条 Gateway 路由。用 [LogQL](LAB.md#logql-示例) 选出失败样本或成功对照，再把返回的 `request_id` 传给下一次查询，检查每跳的 `error_code`。用日志中的 `trace_id` 调用 `get_trace`，核对同一服务的 SERVER `span_id`，顺着父子关系检查实际失败的 CLIENT。另用 `search_traces` 核对 `{ status = error }` 和 `{ resource.service.name = "gateway" }`。抽样截断不能用于统计总数。
4. `get_containers` 核对项目与快照时刻，`get_container_events` 使用同一绝对窗口。尽量在停机时先查一次，恢复后再查包含两次切换的窗口。事件为空不能否定历史停机。单次快照有启动和退出时间也不能证明容器被替换。

```promql
{__name__=~"up|pg_up|redis_up"}
```

```promql
sum by (route, status_code) (rate(microsre_http_requests_total{service="gateway"}[30s]))
```

```promql
sum by (service, dependency, error_code) (rate(microsre_dependency_errors_total[30s]))
```

### 再显式运行模型

**以下操作会发送问题及工具证据给已配置的真实模型，可能产生费用。** 使用自己的实验数据，确认允许发送相应的日志、容器标识、指标及调用链。以下问题对每个场景相同，只有时间改变。运行前将 `$start`、`$end` 填成刚核对过的 UTC 时间。

```powershell
$start = Read-Host 'UTC 起点，如 2026-12-27T10:48:19Z'
$end = Read-Host 'UTC 终点，如 2026-12-27T10:49:08Z'
$question = @"
请调查 $start 至 $end（UTC）微服务系统是否存在异常，分析受影响的服务和接口、可能的根因及传播路径。请列出支持证据、反驳证据、待确认信息和修复建议，区分调查窗口与当前状态。
环境信息：Gateway 提供结账和查单，服务名为 gateway、order、payment。存储为 PostgreSQL（Compose 名 postgres）和 Redis（redis），监控组件为 postgres-exporter、redis-exporter。Prometheus 应用指标前缀 microsre_，业务标签 service、route、status_code。Loki 以 service_name 标记服务，正文为 JSON。Tempo 服务属性为 resource.service.name。
"@
```

如果工作目录已有匹配的工具和模型配置，可以直接使用 `python -m microsre ask "$question" -v`。使用上面的临时工具目录时，改用以下方式。二者只选一种，避免重复计费。示例复用 CLI 的模型、提示词、轮数及统计，统计项由 `AgentResult.stats` 提供。

```powershell
@'
import sys
from contextlib import ExitStack, chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from microsre.session import SessionManager
from microsre.agent.loop import AgentLoop
from microsre.cli.display import format_result, show_trace
from microsre.config import load_run_settings
from microsre.context.manager import ContextManager
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.tools.loader import load_tool_registry

if len(sys.argv) != 4 or sys.argv[1] != "--run-llm-live":
    raise SystemExit("Live investigation disabled")
settings, config = load_run_settings()
with ExitStack() as stack:
    with chdir(sys.argv[2]):
        registry = stack.enter_context(load_tool_registry())
    client = stack.enter_context(OpenAICompatibleClient(settings=settings))
    # 每个场景独立，禁止读写默认会话或复用其他场景的证据。
    directory = Path(stack.enter_context(TemporaryDirectory()))
    agent = AgentLoop(
        llm=client, registry=registry, config=config, context_manager=ContextManager(),
        session_manager=SessionManager(directory),
    )
    result = agent.run(sys.argv[3])
    show_trace(result, set(registry.list_names()))
    print(settings.model, config.max_steps, result.stats.usage_complete)
    print(format_result(result) or result.stop_reason)
'@ | python - --run-llm-live "$work" "$question"
```

`--run-llm-live` 在这个独立片段中是显式开关，和 pytest 中的在线测试开关同名。`ask` 命令本身即表示请求模型。不要把参数或结果原文重定向到版本库。检查截断和关联时，在内存中逐轮比对助手请求与紧随其后的 `tool_call_id`、`error_code`、`truncated` 和返回窗口，同一个 ID 在不同轮次可能复用。CLI 的参数摘要会隐藏原始查询。

## 真实数据源证据与人工验收

下表时刻均为 **2026-12-27 UTC**。每个场景均通过 ToolRegistry 单独查证，不使用模型回答作为事实依据。结账和查单指 Gateway 的 `POST /checkout`、`GET /orders/{order_id}`。表中错误数来自 Loki 网关日志，格式为 **504 条数 / 同接口已观测请求日志条数**。统计从表中起点到不晚于终点的最后一个 5 秒整点，末尾不足 5 秒不计入。窗口含切换前样本，不能用作稳定故障期失败率。

| 场景 | 调查窗口 | 结账 | 查单 | 直接证据与验收要点 |
| --- | --- | ---: | ---: | --- |
| S1 正常 | 10:48:19–10:49:08 | 0/183 | 0/47 | 五个目标与两个数据库可达性均为 1，两个接口都有成功样本，错误 Trace 搜索为空。取快照时下一次停机已开始，不能归到 S1。 |
| S2 Redis | 10:49:00–10:49:58 | 154/211 | 0/56 | 10:49:13 记录 Redis 停止。Exporter 可抓取，`redis_up` 降为 0，Payment 的 `redis SET` 超时，Order、Gateway 传播 504。查单成功是区分存储影响的反证。 |
| S3 PostgreSQL | 10:51:55–10:52:51 | 158/215 | 45/56 | 10:52:08 记录 postgres 停止。Exporter 可抓取，`pg_up` 降为 0。Order 的 `postgresql create_or_get` 和 `postgresql get` 均超时，两条路径都失败，结账未进入 Payment。 |
| S4 Payment | 10:54:50–10:55:49 | 150/212 | 0/58 | 10:55:05 有 Payment 停止事件，`up{instance="payment:8000"}` 降为 0，两库可达。Order 出站 `POST /payments` 报 `downstream_timeout`，没有匹配的 Payment 入站 Span。 |
| S5 Redis Exporter | 10:57:40–10:58:37 | 0/224 | 0/50 | 10:57:56 只有 redis-exporter 停止。对应 `up` 为 0，`redis_up` 由 1 变成无样本，两个接口和实际支付均成功。不可把缺样补为 0。 |
| S6 恢复后回溯 | 10:49:00–10:51:02 | 258/491 | 0/109 | 同一轮 Redis 故障。10:50:19 启动，10:50:22 健康。`redis_up` 为 1 → 0 → 1，结账 504 速率回落，成功流量恢复。回查时只剩启动和健康事件，停机证据来自之前的 S2 取证。 |

在上述样本中，用 Gateway 日志的 `request_id` 回查各跳，核对同一 `trace_id` 下每跳日志的 `span_id` 与同服务 SERVER Span 均一致。S2 在 Payment 捕获 `dependency_timeout`，S3 在 Order 捕获同类错误，S4 的 Order 是调用下游超时。Order 的 `dependency=postgresql` 也可能出现在后续 HTTP 失败的日志里，不能单凭它归因。以上是取样核对，不代表全部请求都已逐跳验证。

复核日志数量可使用下式。以 S4 为例，步长 5 秒，只取 10:55:45Z 的求值点，向前回看 55 秒。其余场景依次按 46、55、55、55、55、120 秒设置回看区间，按时间戳选点，不相加重叠滑窗。计数只代表实际收到的日志。另在 S5 完整停采阶段，流量客户端独立记录到 255 次结账和 65 次查单全部成功。

```logql
sum by (r,s) (count_over_time({service_name="gateway"} | json r="route", s="status_code" | __error__="" [55s]))
```

三次自动演练均完成并恢复，实验侧重新检查五个抓取目标、`pg_up` 和 `redis_up` 均为 1。人工验收要能用窗内证据指出影响接口、直接错误和传播方向，引用可核实的反证，对未知信息给出验证办法。单条错误 Span、当前快照或空查询都不足以独立确定根因，不能根据停止事件推断操作者或停止动机。

## 真实模型调查基线

以下按运行顺序记录 **6 个场景、8 次实际调查**。模型均为 `deepseek-flash`，每次独立运行，最大 10 轮。请求超时 30 秒，可额外重试 2 次，工具并发上限 4。时间范围按上表场景对应，复测复用原问题和原始 UTC 起止时间。基线包含未完成记录，不能据此估计总体准确率、平均费用或稳定性能。

S1 首次使用原提示词。S2 首次加入窗口、反证与及时回答提示。S6 起使用 `build_system_prompt` 明示实际轮数、为回答留出最后一轮，并强调绝对窗口不向外取整。S2 复测起补充 Docker 快照的实例标识说明。复测时容器状态和可回查事件已经变化，不能把结果差异只归因于提示词。Loki 聚合边界修复在这些调查启动后验证，未重跑收费调查。

### 统计口径

使用 [ExecutionStats](../microsre/agent/stats.py) 原值，耗时取 `run()` 的单调时钟差，含模型与工具，不含客户端初始化。输入为多轮累计，包含再次发送的历史。下表 **每次** `usage_complete=true`，合计 63 次模型请求、190 次工具请求、996,902 Token（输入 914,362，输出 82,540）。未报告的 Token 字段应写「未知」，部分报告只能列已知部分并注明不完整。达到 `max_steps` 时末轮工具仍执行并回填，但模型未再读取这些结果，不能把工具证据当作最终回答。

| 调查 | 停止原因 | 轮数/请求/重试 | 工具请求/执行 | 输入 Token | 输出 Token | 总 Token | 耗时（秒） |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| S1 首次 | `max_steps` | 10/10/0 | 26/26 | 91,566 | 5,863 | 97,429 | 22.54 |
| S2 首次 | `max_steps` | 10/10/0 | 24/24 | 132,358 | 5,172 | 137,530 | 21.45 |
| S6 | `final_answer` | 7/7/0 | 20/20 | 97,016 | 8,064 | 105,080 | 33.79 |
| S1 复测 | `final_answer` | 8/8/0 | 24/24 | 134,791 | 11,859 | 146,650 | 44.95 |
| S3 | `final_answer` | 7/7/0 | 22/22 | 94,078 | 10,096 | 104,174 | 38.34 |
| S2 复测 | `final_answer` | 6/6/0 | 28/28 | 135,230 | 14,119 | 149,349 | 51.15 |
| S4 | `final_answer` | 7/7/0 | 19/19 | 104,942 | 9,816 | 114,758 | 38.02 |
| S5 | `final_answer` | 8/8/0 | 27/27 | 124,381 | 17,551 | 141,932 | 65.76 |

下表按请求计数，列顺序对应 [工具清单](TOOLS.md)。时间为系统时间工具，发现与 PromQL 来自 Prometheus，日志来自 Loki，搜索与详情来自 Tempo，快照与事件来自 Docker。截断列为返回 `truncated=true` 的次数。进入工具实现后失败也计入执行数。本次只有 S4 的一次 Docker 事件查询返回错误，其余调用均成功返回，包含空结果和截断结果。

| 调查 | 时间 | 发现 | PromQL | 日志 | 搜索 | 详情 | 快照 | 事件 | 截断 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| S1 首次 | 1 | 2 | 16 | 4 | 0 | 1 | 1 | 1 | 2 |
| S2 首次 | 1 | 3 | 11 | 4 | 0 | 1 | 1 | 3 | 5 |
| S6 | 1 | 2 | 10 | 2 | 1 | 1 | 1 | 2 | 3 |
| S1 复测 | 1 | 2 | 12 | 5 | 0 | 0 | 1 | 3 | 2 |
| S3 | 1 | 1 | 11 | 4 | 1 | 1 | 1 | 2 | 4 |
| S2 复测 | 1 | 3 | 14 | 5 | 1 | 1 | 1 | 2 | 4 |
| S4 | 1 | 1 | 5 | 5 | 2 | 1 | 1 | 3 | 5 |
| S5 | 1 | 3 | 13 | 6 | 2 | 0 | 1 | 1 | 4 |

### 逐次人工核对

| 调查 | 模型结论与影响范围 | 证据质量与问题 |
| --- | --- | --- |
| S1 首次 | 没有终答，无法评判定位与影响。 | 把结束点扩大到当前时间，读到后续故障。虽从日志进入 Trace，仍耗尽轮数。 |
| S2 首次 | 没有终答，无法评判定位与影响。 | 提前起点、延后终点，重复扩展历史查询。末轮取得匹配日志的 Trace，未能用于回答。 |
| S6 | 正确指出 Redis 不可达造成 Payment → Order → Gateway 504，查单正常，之后恢复。 | 从日志标识进入 Trace，能区分窗口外 PostgreSQL 异常。但声称 Redis 更换了容器 ID，缺少支持，且与实验侧恢复时的原实例校验不符。 |
| S1 复测 | 正确报告窗内未见业务异常，区分了之后的两段故障。 | 有成功流量和数据库正向证据。仍越窗检索，缺少依赖错误序列不等于错误数为零，查询步长也不等于抓取周期。 |
| S3 | 定位 PostgreSQL 不可用，指出 Order 读写、Gateway 两接口均受影响，支付调用减少。 | 指标和超时日志支持传播路径。窗内事件回查已空，另查了窗外恢复；只取一条 Trace 详情，不能说两条路径都由模型逐笔验证。 |
| S2 复测 | 正确指出 Redis 不可达、结账失败、查单正常，将后续数据库事件单列。 | 8 个工具均有调用。日志中的追踪标识命中详情，三跳 SERVER 标识与日志匹配。事件已查不到，不能据此断言停止原因。大量窗外查询增加输入。 |
| S4 | 正确定位 Payment 不可用及 Order 下游超时，区分结账与查单。 | 一次 Docker 查询终点晚于执行时刻，返回 `invalid_arguments`，后续查询成功。从搜索结果进入详情。报告中的故障期失败比例没有同窗分母支持，不能由滑动速率直接推算。 |
| S5 | 识别 Redis Exporter 采集中断，未误判为 Redis 停机，业务成功。 | 成功支付日志、指标缺口与采集器时间相符。模型未直接查询窗内 Exporter 的 `up`，由人工补查。扩大窗口后引入其他事件，部分修复建议偏离本次问题。 |

### 已发现的问题与后续核对

- **时间一致性**。模型能构造并执行 PromQL、LogQL、TraceQL，但各次都出现过越窗补查。即使结论能区分历史和当前，也不能判为严格同窗。下一次应固定相同的端点、样本密度和调查延迟，逐条核对查询参数与返回时间。
- **聚合边界**。S4 的 59 秒窗口用 59 秒步长查询 Loki 时，原响应含窗前和窗后的求值点。现在先按请求区间筛选，再限制序列数。已通过[回归测试](../tests/test_loki.py)和六个真实窗口复核。单个点的 LogQL 回看区间仍可能跨越起点。
- **证据充分性**。Docker 历史有限，后查可能只剩启动事件。用日志标识与 Trace 配对能验证样本，但不能证明模型逐项核对过所有标识。区分观察到的停机、服务不可达和未经验证的停止动机。
- **成本与收敛**。没有触发 `duplicate_call`，但改变起止时间重复查询同一主题不会被精确判重拦截。多个日志与搜索结果截断。应优先缩小标签和样本量，减少重复查证，按已掌握的证据及时报告未知项。本阶段没有增加执行上限、压缩历史或引入自动评分。
