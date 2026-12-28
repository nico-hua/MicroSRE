# MicroSRE 命令行使用指南

MicroSRE 用 `ask` 发起一次问答或故障调查。同一工作目录的多次调用默认延续一个[本地会话](#继续对话和清空会话)。本文示例使用 Windows PowerShell，默认已按 [README](../README.md#安装) 安装项目。

**`ask` 会调用真实模型，可能产生费用。** 默认情况下，`ask` 提供系统时间、证据读取和三个终止工具。Prometheus、Loki、Tempo、Docker 和 MCP 都需显式启用，配置只从当前工作目录的 `tools.toml` 读取。

## 先确认安装

以下命令无需 `.env`，也不会请求模型。直接运行 `python -m microsre` 同样会显示根命令帮助。

```powershell
python -m microsre --help
python -m microsre --version
python -m microsre ask --help
python -m microsre tools list
```

如果 Python 的 Scripts 目录已在 PATH 中，可以把下文的 `python -m microsre` 换成 `microsre`，例如 `microsre ask --help`。

已安装开发依赖时，可在仓库根目录用 `FakeTool` 和模拟 HTTP 响应验证一次完整的 CLI 调用。测试会检查模型下一轮收到的工具结果与调用 ID 是否匹配。

```powershell
python -m pytest -v tests/test_openai_compatible.py::test_cli_investigates_payment_via_sdk
```

## 查看和选择工具

`python -m microsre tools list` 按注册顺序显示命令级工具的名称和描述。它不读取模型配置，不调用模型、Prometheus、Loki 或 Tempo，也不启动 Docker 子进程。若已启用 MCP，加载时会连接相应服务获取工具清单。

| 来源 | 工具 | 何时注册 |
| --- | --- | --- |
| 本机系统时钟 | `get_current_time` | 默认启用。返回 `source=system_clock`、`iso8601` 和秒级 Unix 时间戳 `unix_timestamp` |
| [内置终止工具](TOOLS.md#终止工具) | `submit_report`、`ask_user`、`reply_to_user` | 默认注册，用于提交诊断报告、请求澄清和直接回复，仅成功时结束执行 |
| [内置证据工具](TOOLS.md#read_evidence) | `read_evidence` | 默认注册，按证据编号分页复核当前会话的查询快照 |
| Prometheus | `list_metrics` | `[prometheus]` 显式启用后自动注册，仅发现指标名 |
| Prometheus | `query_prometheus` | 与 `list_metrics` 一起注册，按 PromQL 查询即时值或一段时间的样本 |
| Loki | `query_loki` | `[loki]` 显式启用后自动注册，按 LogQL 查询日志或聚合序列 |
| Tempo | `search_traces` | `[tempo]` 显式启用后自动注册，按 TraceQL 搜索调用链摘要 |
| Tempo | `get_trace` | 与 `search_traces` 一起注册，按 `trace_id` 查询调用树 |
| Docker | `get_containers` | `[docker]` 显式启用后自动注册，查看本机指定项目的容器状态 |
| Docker | `get_container_events` | 与 `get_containers` 一起注册，回查容器历史事件 |
| MCP | `服务名__工具原名` | 启用对应服务后，按服务声明顺序和 `allowed_tools` 顺序注册 |

缺少 `tools.toml` 时，`tools list` 依次列出 `get_current_time`、`submit_report`、`ask_user`、`reply_to_user`、`read_evidence`。省略 `[tools]` 下的 `builtin` 也会注册这五个工具。显式列表只按给定顺序注册所列内置工具，`builtin = []` 清空命令级内置清单，不影响数据源。

可将 [tools.example.toml](../tools.example.toml) 复制为当前目录下的 `tools.toml`。若已有配置，请编辑相应表，避免重复声明。修改后重新运行命令生效。

### 在会话中复核证据

`read_evidence` 默认显示在 `tools list`，列出工具时不会读取会话文件。`ask` 启动时会将它绑定到当前会话的证据库。若显式清单中没有它，模型就不能回读，程序仍保存证据并保留单条工具结果的完整内容。

例如，已启用 Loki 和 Tempo 时，可让模型从一次查询中挑选日志进行核对。以下命令会请求真实模型。

```powershell
python -m microsre ask "查看近 5 分钟的结账错误日志，选一条有 trace_id 的记录核对调用链。引用证据编号，必要时复核已查到的记录。" -v
```

成功查询后，工具记录可能显示 `query_loki 成功（E001）`。如果随后看到 `read_evidence 成功（E001）`，表示模型读取了同一份快照。会话中的编号连续递增，下次 `ask` 可以复核旧编号。清空会话后从 `E001` 重新开始。查询最新状态时仍要重新取证。

单条工具消息超过压缩阈值（默认 2,048 Token）时，模型可能收到标有 `compressed=true` 的[精简结果](CONTEXT.md#工具结果压缩)。模型可按原始记录位置请求 `read_evidence`，例如用 `offset=1`、`limit=1` 核对第二条日志。读取只访问当前会话的快照，无需重新查询 Loki。

### 启用 Prometheus

示例文件中的 Prometheus 默认关闭。要接入[本机实验环境](LAB.md#prometheus-监控)，将配置调整为以下内容，保留需要的其他顶层表。

```toml
[tools]
max_concurrency = 4
builtin = ["get_current_time"]

[prometheus]
enabled = true
url = "http://127.0.0.1:9090"
```

- `[prometheus]` 与 `[tools]` 同级。启用时必须填写 HTTP(S) 基础地址，可保留反向代理的路径前缀，省略 `/api/v1`。地址不能包含凭据、查询串或片段。默认实验端口为 `9090`，[独立演练示例](LAB.md#启动独立演练项目)使用 `http://127.0.0.1:19090`。宿主机端口改变时手动更新 `url`，Agent 不读取 Compose 环境变量。
- 示例中的 `builtin = ["get_current_time"]` 只保留系统时间。设置 `builtin = []` 并关闭所有数据源时，`tools list` 为空，`ask` 仅进行文本问答。
- 运行 `python -m microsre tools list`。按上面的配置且未启用 Loki、Tempo、Docker 或 MCP 时，应依次看到 `get_current_time`、`list_metrics`、`query_prometheus`。只想用 Prometheus 时，设置 `builtin = []`。不要将数据源工具名填入 `builtin`。
- 旧配置若含失效工具名，命令会提示未知工具并返回退出码 `2`。从 `builtin` 移除相应名称后重试。

### 验证指标发现

`tools list` 只验证注册。要验证真实查询，请启动实验服务，完成一次[结账](../README.md#微服务实验环境)，等 Prometheus 至少完成一次抓取。在含有上述 `tools.toml` 的目录运行以下 PowerShell 命令。它通过 `ToolRegistry` 直接执行一次查询，无需 `.env` 或模型。

```powershell
@'
from microsre.agent.messages import ToolCall
from microsre.tools.loader import load_tool_registry

call = ToolCall(
    tool_call_id="discover-1",
    name="list_metrics",
    arguments={"prefix": "microsre_", "limit": 50},
)
with load_tool_registry() as registry:
    result = registry.execute(call)
    print(result.model_dump_json(indent=2, exclude_none=True))
'@ | python -
```

`prefix` 可省略，默认不限制。指定时按字面前缀匹配，最多 256 个可打印字符，无需写正则表达式。`limit` 为 1 到 100 的整数，默认 50。查看返回的 `status` 和 `result`。

- `status="success"` 时，`result.source` 为 `prometheus`，`metrics` 是指标名称列表，`count` 为本次实际返回数量。结账后可查找 `microsre_http_requests_total` 等指标。
- `count=0` 且 `truncated=false` 表示查询成功但未找到匹配名称。检查前缀、实验端口和 [Prometheus 抓取状态](LAB.md#prometheus-监控)。
- `truncated=true` 表示还有未返回的名称。可细化前缀，或在允许范围内增大 `limit`。若已达到工具结果的 16 KiB 上限，单纯增大 `limit` 无法显示更多名称。
- `status="error"` 时查看 `error_code`。`unknown_tool` 表示未注册，`invalid_arguments` 表示参数不符合要求，`tool_timeout` 表示超时，`execution_error` 表示连接失败、HTTP 或 API 错误、响应过大或无效等。查询失败不能视为空结果。

### 直接执行 PromQL

以下 PowerShell 示例无需模型。第一条请求检查实验服务当前的抓取状态，第二条请求按接口查看最近 5 分钟的 QPS。先让[实验流量](LAB.md#本机流量工具)持续一段时间，以便计算速率。

```powershell
@'
from microsre.agent.messages import ToolCall
from microsre.tools.loader import load_tool_registry

calls = [
    ToolCall(
        tool_call_id="targets",
        name="query_prometheus",
        arguments={"query": 'up{job="microsre"}'},
    ),
    ToolCall(
        tool_call_id="qps",
        name="query_prometheus",
        arguments={
            "query": "sum by (service, method, route) (rate(microsre_http_requests_total[30s]))",
            "window_minutes": 5,
            "step_seconds": 15,
        },
    ),
]
with load_tool_registry() as registry:
    for result in registry.execute_batch(calls):
        print(result.model_dump_json(indent=2, exclude_none=True))
'@ | python -
```

`query` 必填，最多 4096 个字符，不能全为空白。`limit` 限制序列数，默认 10，取 1 到 50 的整数。选择下表中的一种时间方式，历史示例请换成实际有数据的时段。

| 需求 | 除 `query` 外的时间参数 |
| --- | --- |
| 当前值 | 全部省略 |
| 历史时刻 | `"time": "2026-01-15T10:00:00+08:00"` |
| 最近几分钟 | `"window_minutes": 5`，可取 1 到 60 的整数 |
| 指定区间 | `"start": "2026-01-15T01:55:00Z", "end": "2026-01-15T02:00:00Z"` |

时间须为带时区的 RFC3339 字符串，结果按 UTC 返回。绝对区间须成对提供起止时间，起点早于终点，跨度最多 60 分钟。相对窗口以工具实际执行时刻为终点。若要逐点对比多条表达式，建议共用同一组 `start` 和 `end`。

仅范围查询可用 `step_seconds`，默认 15 秒，至少 5 秒，须为整数。每条序列最多计算 300 点，包含起点。查询 60 分钟时，步长 5 秒会产生 721 点，改用 15 秒可降至 241 点。表达式中的 `[30s]` 是每次计算速率时回看的时长，独立于步长。

先检查 `status`。成功时 `result` 包含 `source="prometheus"`、实际查询时间 `time` 或 `start`、`end`、`step_seconds`，以及 `result_type`、`data`、`count` 和 `truncated`。

- `vector` 的每条序列有标签 `metric` 和单个样本 `value`，`matrix` 的每条序列有 `metric` 和样本数组 `values`。即时查询也可能返回 `matrix`，例如 `up[1m]`。`scalar` 和 `string` 直接返回一个样本。样本为 `[Unix 秒时间戳, 字符串]`，数值中的 `"NaN"`、`"+Inf"`、`"-Inf"` 保持字符串形式。
- `count` 为返回的序列数，完整的单值结果计 1。空列表且未截断表示没有匹配样本，与样本值 `"0"` 不同。检查时间范围、标签选择和抓取状态，不能仅凭空结果判定服务正常。
- `truncated=true` 表示序列或样本不完整。若连一个样本也放不下，`data` 为空且 `count=0`。检查实际返回的样本时间，必要时收紧标签筛选、缩短窗口或增大步长。增大 `limit` 仍受 16 KiB 结果上限约束。
- 失败时查看 `error_code` 和 `error`。遇到 `invalid_arguments`，按提示调整时间参数或 PromQL。范围查询若误用了 `up[1m]` 这类区间向量，可将表达式改为 `up`，用 `window_minutes` 控制回看时长。`tool_timeout` 和 `execution_error` 表示查询未成功，工具不会自动重试。

### 启用 Loki

在当前工作目录的 `tools.toml` 中设置独立的 `[loki]` 表。它与 `[prometheus]` 同级，两个数据源可分别启用。请填写不带凭据、查询串、片段或 API 后缀的 HTTP(S) 基础地址。默认端口为 `3100`，[独立演练项目](LAB.md#启动独立演练项目)使用 `13100`。

```toml
[loki]
enabled = true
url = "http://127.0.0.1:3100"
```

运行 `python -m microsre tools list` 确认有 `query_loki`。若只想注册这一个工具，在 `[tools]` 中设置 `builtin = []`，保持 Prometheus、Tempo、Docker 和 MCP 关闭。

### 直接执行 LogQL

在启用 Loki 且已产生业务请求的实验环境执行以下 PowerShell 示例，无需 `.env` 或模型。第一条查询取 Gateway 最新的 3 条日志，第二条统计各服务每分钟的日志条数，二者都默认回看最近 5 分钟。仅在允许查看日志的终端运行。

```powershell
@'
from microsre.agent.messages import ToolCall
from microsre.tools.loader import load_tool_registry

calls = [
    ToolCall(
        tool_call_id="recent",
        name="query_loki",
        arguments={"query": '{service_name="gateway"}', "limit": 3},
    ),
    ToolCall(
        tool_call_id="counts",
        name="query_loki",
        arguments={
            "query": (
                'sum by (service_name) '
                '(count_over_time({service_name=~"gateway|order|payment"}[1m]))'
            ),
            "step_seconds": 60,
        },
    ),
]
with load_tool_registry() as registry:
    for result in registry.execute_batch(calls):
        print(result.model_dump_json(indent=2, exclude_none=True))
'@ | python -
```

- 先看 `status`。若为 `error`，按 `invalid_arguments` 提示修正时间或表达式。遇到 `tool_timeout` 或 `execution_error` 时检查 Loki 地址、服务状态和查询范围。
- 成功后查看 `result.result_type`。`streams` 的 `count` 是日志条数，`data` 中每条包含纳秒时间戳、标签和正文。默认从新到旧，设置 `direction="forward"` 可从旧到新。`matrix` 只保留窗内求值点，`count` 是有窗内样本的序列数，样本时间以秒计。
- `truncated=true` 表示有内容未返回。先缩短时间窗口或按服务和请求标识缩小范围。空结果时核对时间、选择器和[日志导出状态](LAB.md#loki-业务日志)，记录缺失不能证明服务正常。
- 替换 `query` 即可运行[其他 LogQL 示例](LAB.md#logql-示例)。如需复查历史异常，给两个请求传入相同的 `start`、`end`，不要同时指定 `window_minutes`。详见[参数与返回格式](TOOLS.md#query_loki)。

### 启用 Tempo

在 `tools.toml` 中启用独立的 `[tempo]`。填写 HTTP(S) 基础地址，不含凭据、查询串、片段或 API 后缀。宿主机默认端口为 `3200`，[独立演练示例](LAB.md#启动独立演练项目)为 `13200`。

```toml
[tempo]
enabled = true
url = "http://127.0.0.1:3200"
```

运行 `python -m microsre tools list` 确认依次出现 `search_traces` 和 `get_trace`。列出工具不会探测 Tempo 的连通性。若同时查日志，确保 Loki 和 Tempo 指向同一个实验项目。

### 直接查询调用链

下面的 PowerShell 示例通过 `ToolRegistry` 调用工具，无需模型或 `.env`。从 [Loki 日志](LAB.md#从指标回查日志) 复制 `line.trace_id` 填入 `trace_id` 即可跳过搜索。留空时，示例会搜索近 5 分钟经过 Gateway 的调用链，取第一条作样本。搜索结果不保证按时间全局排序。

```powershell
@'
from microsre.agent.messages import ToolCall
from microsre.tools.loader import load_tool_registry

trace_id = ""
with load_tool_registry() as registry:
    if not trace_id:
        search_call = ToolCall(
            tool_call_id="search",
            name="search_traces",
            arguments={"query": '{ resource.service.name = "gateway" }', "limit": 3},
        )
        search = registry.execute(search_call)
        print(search.model_dump_json(indent=2))
        if search.status == "error":
            raise SystemExit(1)
        if not search.result["data"]:
            raise SystemExit(0)
        trace_id = search.result["data"][0]["trace_id"]

    detail_call = ToolCall(
        tool_call_id="detail",
        name="get_trace",
        arguments={"trace_id": trace_id},
    )
    detail = registry.execute(detail_call)
    print(detail.model_dump_json(indent=2))
    if detail.status == "error":
        raise SystemExit(1)
'@ | python -
```

- 若搜索结果的 `data` 为空，示例打印摘要后正常退出。复查历史请求时，给搜索参数加上带时区的 `start` 和 `end`，跨度最多 60 分钟。已知 ID 的 `get_trace` 不受搜索窗口限制。
- `found=false` 表示 Tempo 尚未找到该 ID。新请求可能仍在批量导出，稍后用同一 ID 重查。`partial=true` 提示父节点缺失或存在多个根，`truncated=true` 表示工具裁剪了结果。按[调用链核对步骤](LAB.md#使用工具核对调用链)比较日志和 SERVER Span。
- 遇到 `invalid_arguments` 时检查 TraceQL、时间参数或 ID 格式。若为 `tool_timeout` 或 `execution_error`，先检查地址、Tempo 状态和查询范围。详见[工具实现与返回示例](TOOLS.md#search_traces)。

### 启用 Docker

在 `tools.toml` 中设置目标 Compose 项目。下例用于[默认实验环境](LAB.md#启动与数据保留)。若用 `docker compose -p` 启动了[独立项目](LAB.md#启动独立演练项目)，请将 `project` 换成该参数的实际值。项目名必须以小写字母或数字开头，只包含小写字母、数字、连字符和下划线。

```toml
[docker]
enabled = true
project = "microsre-lab"
```

`python -m microsre tools list` 应列出 `get_containers` 和 `get_container_events`。注册无需 Docker。实际查询需已安装 Docker CLI，且当前用户能访问本机 Unix 套接字或 Windows 命名管道。TCP 和 SSH 端点会被拒绝。

### 直接查询容器状态和事件

下面的 PowerShell 示例通过 `ToolRegistry` 查询 Redis 的当前状态和最近 10 分钟的历史，无需模型。可将 `redis` 换成其他 Compose 服务名。执行前确认当前目录中的配置指向目标项目，关闭不需要的 MCP 服务。

```powershell
@'
from microsre.agent.messages import ToolCall
from microsre.tools.loader import load_tool_registry

calls = [
    ToolCall(tool_call_id="now", name="get_containers", arguments={"service": "redis"}),
    ToolCall(
        tool_call_id="history",
        name="get_container_events",
        arguments={"service": "redis", "window_minutes": 10, "limit": 50},
    ),
]
with load_tool_registry() as registry:
    results = registry.execute_batch(calls)
    for result in results:
        print(result.model_dump_json(indent=2))
    if any(result.status == "error" for result in results):
        raise SystemExit(1)
'@ | python -
```

- 对照两份结果的 `project` 和 `container_id`。同一服务可能有多个实例，当前运行的容器也可能刚恢复。按[实验步骤](LAB.md#核对容器状态和历史事件)对齐故障时段。
- 指定历史区间时，用成对的 `start`、`end` 替换 `window_minutes`。起止时间须带时区，终点不能在未来，跨度最多 60 分钟。事件按时间从新到旧排列。详见[参数和结果说明](TOOLS.md#get_container_events)。
- 遇到 `execution_error` 时检查本机 Docker CLI、引擎、上下文和访问权限。若查询成功但容器列表为空，核对项目和服务名。

### 设置同一轮的并发上限

在 `tools.toml` 的 `[tools]` 表中设置 `max_concurrency`，无需修改 `.env` 或传入命令行选项。默认值为 4，必须填写正整数。设为 1 时严格按模型请求顺序串行执行。`0`、`true`、`2.5` 和 `"4"` 都会触发配置错误。

例如设为 2，同轮查系统时间并分别请求两个不同前缀的指标名时，最多同时执行两项。不同 MCP 会话可与系统时间工具、Prometheus、Loki、Tempo 和 Docker 工具并发，同一 MCP 会话按请求顺序逐个执行。工具默认超时 30 秒，从开始执行时计时，排队不占用这个时限。

### 接入只读 MCP 工具

MCP（模型上下文协议）允许 MicroSRE 从外部服务发现工具并发起调用。当前只支持 Streamable HTTP。请先核实每个工具的实际行为，在服务端限制为只读权限，并确认查询结果可发送给模型服务。

假设已有服务在本机的 `/mcp` 端点提供两个只读工具，可在 `tools.toml` 中添加以下表。请使用实际的 HTTP(S) 地址，不能包含凭据、查询串或片段。

```toml
[mcp_servers.kubernetes]
enabled = true
url = "http://localhost:8001/mcp"
allowed_tools = ["list_pods", "get_pod_logs"]
```

1. `allowed_tools` 必须是非空数组，按服务端原名精确匹配，区分大小写，不接受重复名称或通配符。只填写已确认只读的工具。若服务明确将某个白名单工具标记为可写，加载会失败。
2. 运行 `python -m microsre tools list` 复核。MCP 工具排在内置工具、Prometheus、Loki、Tempo 和 Docker 工具之后。上例对应 `kubernetes__list_pods`、`kubernetes__get_pod_logs`。结果标为 `source=mcp`，可按 `server` 和 `tool` 追溯来源。
3. 配好[模型](#配置模型)后即可提问。示例中的命名空间须替换为你有权查看的范围。

```powershell
python -m microsre ask "请用 kubernetes__list_pods 查询 default 命名空间中未就绪的 Pod，说明证据来源。" -v
```

模型看到的名称为 `服务名__工具原名`，完整名称须匹配 `[A-Za-z0-9_-]{1,64}`。若白名单中的工具未被发现、名称冲突或参数定义无效，整次加载失败。要停用该服务，将对应的 `enabled` 改为 `false`，再运行命令。

没有可用的 MCP 服务时，可以在仓库根目录运行这项离线测试。它通过测试替身验证同一轮中远端工具与系统时间工具的结果配对，以及模型重试时的会话复用。

```powershell
python -m pytest -v tests/test_mcp.py::test_mixed_calls_and_retry_receive_paired_results
```

## 配置模型

`ask` 的模型配置仅来自**执行命令时所在目录**的 `.env`，不会向上查找，也不会从系统环境变量补齐配置。在仓库根目录执行以下命令可创建配置文件，已有文件会保留。

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

在本地编辑 `.env`，按模型服务商提供的信息填写前三项。不要将密钥写入命令行、问题文本或示例文件。

| 配置项                  | 用途                                                                                      |
| ----------------------- | ----------------------------------------------------------------------------------------- |
| `LLM_API_KEY`         | 必填，模型服务的访问密钥                                                                  |
| `LLM_BASE_URL`        | 必填，OpenAI 兼容服务的基础地址。保留服务要求的版本路径，省略末尾的 `/chat/completions` |
| `LLM_MODEL`           | 必填，服务端的模型名称。启用工具时需支持 Function Calling（工具调用）                     |
| `LLM_TIMEOUT_SECONDS` | 单次模型请求的网络超时，默认 30 秒，取有限正数                                            |
| `LLM_MAX_RETRIES`     | 每轮遇到可恢复错误时的额外重试次数，默认 2，设为 0 可关闭                                 |
| `LLM_CONTEXT_WINDOW` | 正整数，默认 128K（131,072 Token） |
| `LLM_RESERVED_OUTPUT_TOKENS` | 给模型输出预留的 Token 数，非负整数，默认 0 |
| `LLM_CONTEXT_SAFETY_MARGIN` | 给估算误差预留的 Token 数，非负整数，默认 0 |
| `LLM_TOOL_RESULT_COMPRESSION_THRESHOLD_TOKENS` | 单条工具消息的本地估算阈值，正整数。省略时使用 2,048 Token，留空无效 |
| `DEFAULT_SUMMARY_MAX_TOKENS` | 摘要消息的封装和正文合计上限，正整数，默认 1024 Token |
| `DEFAULT_RECENT_HISTORY_RATIO` | 近期历史的目标保留比例，默认 0.5，要求有限且严格大于 0、小于 1 |
| `AGENT_MAX_STEPS` | 单次调查的主模型决策轮数上限，默认 10，取正整数。摘要和重试不占用轮数 |

可按[配置示例](CONTEXT.md#配置单轮预算)调整窗口与预留。两项预留之和必须小于窗口。单独设置预留项或写空值会报配置错误。输出预留不会设置 API 生成上限。

[历史增量摘要](CONTEXT.md#历史压缩与增量摘要)始终启用，与单条工具结果压缩阈值无关。仅在主模型输入估算严格超预算时，程序才会额外调用同一模型总结早期历史，可能产生费用。保留当前输入及紧邻的澄清批次、系统提示词、全部工具定义和能放下的近期完整批次。摘要不能替代原始证据。

## `ask` 命令

```text
python -m microsre ask "问题" [--verbose | -v] [--max-steps 正整数]
```

问题必填，不能全为空白。方括号表示可选项，执行时省略括号。以下选项都放在 `ask` 之后。

| 选项                  | 作用                                                          |
| --------------------- | ------------------------------------------------------------- |
| `--verbose`、`-v` | 在调查结束后显示脱敏的工具调用记录、逐轮上下文和执行统计 |
| `--max-steps N`     | 仅覆盖本次调查的轮数上限。优先级为命令行、`.env`、默认值 10 |

### 继续对话和清空会话

`ask` 每次只处理一条输入。收到 `ask_user` 时，命令打印问题及编号选项后退出。下一次输入可以是选项编号或任意说明，程序不替换数字、不校验编号范围。若已有三个时间选项，下面的 `3` 就是一条内容为 `3` 的新用户消息。

```powershell
python -m microsre ask "请排查结账错误。"
python -m microsre ask "3"
python -m microsre ask "请解释前一份报告的证据和待核实事项。" -v
```

`submit_report` 成功后显示判断、摘要、受影响服务、事实与引用、候选根因、传播方向、待确认项和建议中的已填内容。报告校验失败时，工具错误交给模型在剩余轮次内处理，无额外修复轮次。

**会话文件位于当前目录的 `.microsre/session.jsonl`。** 已有交互或摘要可能发送给本次配置的模型。文件采用 UTF-8 明文，保存前会过滤常见凭据。请勿输入密钥或在不受信任的共享目录使用。独立实验应使用新的工作目录。

```powershell
python -m microsre clear
```

`clear` 删除当前会话的全部历史、摘要与证据，保留配置、其他文件和其他目录的会话。即使文件损坏或不存在也可执行，无需模型配置，不加载工具或连接 MCP。遇到损坏或不支持的版本时，先备份再决定是否清空。并发更新冲突时保留已写入的版本，本次不会自动重跑。

### 解释概念或查询当前时间

以下示例使用默认工具配置。即使工具可用，模型也可以直接作答。工具结果会随下一轮请求发送给配置的模型服务。

```powershell
python -m microsre ask "什么是微服务？请用订单和支付服务举例。"
python -m microsre ask "HTTP 502 和 503 有什么区别？分别应该先检查什么？" -v
python -m microsre ask "请调用 get_current_time，告诉我系统时间和 Unix 时间戳。" -v
```

### 查询指标并限制轮数

请先[启用 Prometheus](#启用-prometheus)，确认可以将指标名、标签与样本发送给配置的模型服务，再运行示例。不要把密钥或凭据写入查询表达式。

```powershell
python -m microsre ask "请用 list_metrics 查找 microsre_ 开头的指标名，最多返回 10 项。" -v
python -m microsre ask "先发现可用的请求指标，再用 PromQL 查询近 5 分钟各接口的 5xx 错误率。注明窗口、单位和数据缺口。" --verbose --max-steps 5
```

可参考[实验查询示例](LAB.md#近-30-秒的-promql)核对模型选择的口径。`list_metrics` 发现的名称可能来自历史序列，判断指定时段的变化需要结合 `query_prometheus` 返回的样本。

[启用 Loki](#启用-loki) 并确认允许发送相关日志给模型服务后，可继续用同一时间段的日志核实异常。下面的命令需要同时启用两个数据源。

```powershell
python -m microsre ask "用指标检查近 10 分钟的结账错误率。若有异常，用 LogQL 回查该时段，按 request_id 核对各服务错误并保留 trace_id。" -v
```

若同时[启用 Tempo](#启用-tempo)且允许发送调用链信息给模型服务，可让模型进一步核对单笔请求。

```powershell
python -m microsre ask "查近 5 分钟结账失败的日志。有 trace_id 就用 get_trace，否则按时间和错误状态搜索调用链。结合父子关系说明哪些是传播错误，哪些信息仍待确认。" -v
```

同时[启用 Loki](#启用-loki) 和 [Docker](#启用-docker) 后，确认允许将日志、容器名称、标识和事件发给模型服务，再结合业务日志调查。

```powershell
python -m microsre ask "结合最近 10 分钟的支付错误日志和 Redis 容器事件，核对故障与恢复时间，区分历史异常和当前状态。" -v
```

`--max-steps` 统计本次输入的主模型轮数。若只给 1 轮，直接回答或成功调用一个终止工具仍可正常结束。若该轮请求普通工具或终止失败，程序会完整回填并保存结果，以退出码 `3` 结束。

## 读懂输出

跨源调查建议给出带时区的绝对起止时间。参照[联合诊断验收](VALIDATION.md)先核对工具，再显式调用真实模型。上下文管理器会把 CLI 解析后的轮数上限写入系统提示词。即使模型给出回答，也要核对证据是否落在指定窗口。

`ask` 将回复、澄清问题或报告写入标准输出（stdout），将详细记录和错误写入标准错误（stderr）。开启 `-v` 后，重点查看以下信息。

- **工具记录**仅对本次输入按模型请求顺序列出工具名、脱敏参数和状态。参数摘要仅展示请求中 1 到 100 的整数 `limit`，隐藏 `prefix`、`query` 等自由文本。工具请求次数包含无效参数和被拒绝的重复请求，实际执行次数只统计进入工具实现的调用。
- **证据编号**仅在成功保存或读取时出现在状态栏。详细记录不打印证据正文。读取也计入工具统计，模型最终回答可能引用证据中的信息。
- **模型统计**区分调查内的逻辑轮次与客户端发出的实际请求。重试增加请求数和耗时，不占用新轮次。例如[两轮决策中第二轮重试两次](ARCHITECTURE.md#模型与工具交互时序)，统计为 2 轮、4 次请求、2 次重试，首轮工具只执行一次。
- **[逐轮上下文](CONTEXT.md)** 的 System、User、Assistant、工具定义、工具结果和出现时的摘要列均为本地估算，合计为实际发送版本的估算输入。实际输入取自主模型服务端，缺报显示“未知”。
- **输入峰值**标明估算输入最多的轮次、其中工具结果占比和各工具的估算 Token。累计估算把历史计入每个发送它的轮次，同轮重试不重复累计。实际峰值仅比较服务端已报告的输入。
- **工具结果压缩**在 `-v` 下始终展示。按逻辑轮累计精简结果的展示次数，以及压缩前后估算输入、节省量和比例。历史再次发送会再次计入，同轮重试不重复计入。服务端用量单独展示。
- **预算摘要**在 `-v` 下始终展示。显示可用输入预算、单轮估算使用率峰值及轮次、峰值轮的剩余或超出量，以及预警和超出预算的轮数。80% 至 100%（含两端）计入预警，超过 100% 单独计数。触发历史压缩时按压缩后的输入计量。
- **历史压缩**发生后，单列成功更新次数、摘要模型实际请求次数、重试次数和额外用量。一次更新可能分多批请求，不占用 `--max-steps`。调查总用量已包含摘要用量，被摘要覆盖的工具消息不再计入当轮单条压缩收益。
- **用量与耗时**分别显示输入、输出、总 Token 及调查总耗时。模型未完整报告用量时会标记未知或不完整。
- **停止原因**包括 `final_answer`、`reply_to_user`、`ask_user`、`submit_report` 和 `max_steps`。最后一种表示当前轮数已用完，完整交互仍会保存。历史工具不会重放，已发送的历史占用本次上下文。每次输入重新统计轮数、工具次数和费用相关用量。

### 在 PowerShell 中单独保存回答

下面的命令把详细记录留在终端，只有问答成功时才将回答写入 `diagnosis.txt`。`-NoClobber` 可防止覆盖同名文件。

```powershell
$answer = python -m microsre ask "解释 HTTP 502 与 504 的区别和排查方法。" -v
$code = $LASTEXITCODE
if ($code -eq 0) {
    $answer | Out-File -FilePath .\diagnosis.txt -Encoding utf8 -NoClobber
} else {
    Write-Warning "调查未完成，MicroSRE 退出码为 $code"
}
```

## 退出码与排查

| 退出码 | 含义 | 建议操作 |
| --- | --- | --- |
| `0` | 命令成功 | 核对回答中的证据与待确认项，命令成功不代表每个工具都成功 |
| `1` | 会话读写、工具装配、模型请求或历史压缩失败 | 会话错误先检查目录权限、文件和并发写入。上下文超限时核对窗口、预留和摘要上限。其他情况检查工具清单、模型认证、额度与协议兼容性 |
| `2` | 命令参数或配置文件错误 | 用 `Get-Location` 确认目录，核对 `tools.toml` 语法、字段和名称格式。若只有问答失败，再检查 `.env` 和 `ask --help` |
| `3` | 达到最大轮数，尚无最终答案 | 用 `-v` 检查工具失败或重复调用，缩小问题范围或适当增加 `--max-steps` |
| `130` | 用户中断 | 根据需要重新发起调查 |

若详细记录中出现 `duplicate_call`，说明按模型请求顺序已连续执行三次相同查询。可缩小指标前缀范围，或改用更具体的日志筛选条件。工具加载成功后，单次调用超时或执行异常会回填 `tool_timeout` 或 `execution_error`，其他调用仍可继续。`LLM_TIMEOUT_SECONDS` 只影响模型请求。

工具执行期间按下 `Ctrl+C`，程序会停止调度并取消未开始的任务。已启动的同步调用可能仍在等待 I/O，程序会等它们结束，回收线程池并释放连接后再退出。

[返回 README](../README.md) · [执行控制与统计](ARCHITECTURE.md#执行控制与统计)
