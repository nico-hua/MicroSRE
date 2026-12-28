# Agent 工具设计

MicroSRE 默认依次注册五个内置工具，分别是 `get_current_time`、[三个终止工具](#终止工具)（`submit_report`、`ask_user`、`reply_to_user`）和 [read_evidence](#read_evidence)。Prometheus、Loki、Tempo 和 Docker 可独立启用。下表列出查询和证据读取工具。

| 工具 | 适合回答的问题 | 数据来源 | 何时可用 |
| --- | --- | --- | --- |
| [`get_current_time`](#get_current_time) | 现在是几点？如何确定要回查的截止时间？ | 运行 Agent 的主机时钟 | 默认启用 |
| [`list_metrics`](#list_metrics) | 这个环境有哪些 HTTP 请求指标？ | Prometheus 指标名称索引 | 启用 Prometheus |
| [`query_prometheus`](#query_prometheus) | 当前抓取是否正常？过去 5 分钟结账接口的 QPS 如何变化？ | Prometheus 时间序列 | 启用 Prometheus |
| [`query_loki`](#query_loki) | 哪一跳先报错？同一请求经过了哪些服务？每分钟有多少条错误日志？ | Loki 日志流和聚合结果 | 启用 Loki |
| [`search_traces`](#search_traces) | 没有请求标识时，哪些调用链包含错误或慢操作？ | Tempo 搜索摘要 | 启用 Tempo |
| [`get_trace`](#get_trace) | 给定一次请求，哪个服务在等待下游？错误如何向上传播？ | Tempo 调用树 | 启用 Tempo |
| [`get_containers`](#get_containers) | 哪些实例仍在运行？已停止的实例何时退出？ | 本机 Compose 项目容器 | 启用 Docker |
| [`get_container_events`](#get_container_events) | 异常窗口内哪些容器停止、启动或改变了健康状态？ | 本机 Docker 事件历史 | 启用 Docker |
| [`read_evidence`](#read_evidence) | 能否核对刚才查询里的一条记录，不重复访问数据源？ | 当前会话的证据快照 | 默认注册，执行时传入证据库 |

还可以通过 [MCP 接入外部工具](#mcp-外部工具)。服务启动时只装配已选择的工具。系统提示词按实际能力组装。每条用户输入复用已注册的工具、定义、校验器和数据源连接，使用独立的 `ToolRunState`。

下文的查询示例中，输入是模型提交的 `arguments`，输出是工具成功时的 `result`。

## get_current_time

**读取当前 UTC 时间。** 当用户说“刚才”或“最近十分钟”时，Agent 可以用它确定时间基准。若要对比多条查询，可以用同一时刻计算出固定的起止时间，避免每条查询的窗口略有偏移。

输入为 `{}`，不接受时区、偏移量或其他参数。返回的两种时间表示指向同一秒。

```json
{
  "source": "system_clock",
  "iso8601": "2026-01-01T00:00:30Z",
  "unix_timestamp": 1767225630
}
```

**实现过程**

1. [`_NoArguments`](../microsre/tools/builtin/current_time.py) 使用空的 Pydantic 模型拒绝额外字段。
2. 同文件的 `GetCurrentTime.execute()` 调用一次 `datetime.now(UTC)`，去掉微秒，再从同一个时间对象分别生成 ISO 8601 字符串和 Unix 秒时间戳。这样即使执行期间跨秒，两个字段也保持一致。

该工具不访问网络。它只能说明 Agent 主机上的时间，判断故障发生时刻要看监控样本的时间戳。

## list_metrics

**按名称前缀发现指标。** 如果只知道要排查 HTTP 请求，却不确定环境里用了什么指标名，先用这个工具缩小范围。已经知道准确指标名时，可以直接调用 [`query_prometheus`](#query_prometheus)。

| 参数 | 默认值 | 约束 |
| --- | --- | --- |
| `prefix` | `""` | 按字面前缀匹配，最多 256 个可打印字符。空串表示不限前缀。 |
| `limit` | `50` | 返回的名称数量上限，整数 1 至 100。 |

例如，查找名称以 `microsre_http_requests` 开头的指标。

```json
{"prefix": "microsre_http_requests", "limit": 10}
```

```json
{
  "source": "prometheus",
  "metrics": [
    "microsre_http_requests_in_progress",
    "microsre_http_requests_total"
  ],
  "count": 2,
  "truncated": false
}
```

**实现过程**

1. [`ListMetricsParams` 和 `ListMetrics`](../microsre/tools/prometheus/tools.py) 校验输入，向客户端请求 `limit + 1` 个名称。上例最多请求 11 个，以区分恰好 10 个和还有更多。
2. [`PrometheusClient.list_metrics()`](../microsre/tools/prometheus/client.py) 请求 `GET /api/v1/label/__name__/values`。Prometheus 用特殊标签 `__name__` 保存指标名。提供前缀时，客户端先转义正则特殊字符，再组成 `match[]` 选择器交给服务端筛选。比如前缀中的点号只匹配点号本身。
3. 客户端检查返回值是否为合法名称列表。工具按数量和字节上限保留完整名称，`count` 表示实际返回数，`truncated` 表示是否有名称被省略。

发现 `microsre_http_requests_total` 只说明索引中有这个名称。它可能来自历史数据。要判断当前是否有请求、每秒多少次或哪些接口报错，还要查询样本。

排查数据库时，分别传入 `{"prefix":"pg_"}` 和 `{"prefix":"redis_"}` 发现 PostgreSQL、Redis 指标。如果 `truncated=true`，可用更具体的前缀缩小范围。Agent 只查询 Prometheus，无需数据库账号，也不能执行 SQL 或 Redis 命令。

## query_prometheus

**用 PromQL 查询指标值。** PromQL 是 Prometheus 的查询语言。即时查询在一个时刻计算表达式，范围查询在一段时间内按固定步长反复计算同一表达式。QPS、错误率和 P95 延迟都可用这个工具查询，差别在于表达式。

### 参数与查询模式

`query` 必填，最长 4096 个字符，不能全为空白。`limit` 控制返回的**序列数**，默认 10，取 1 至 50 的整数。根据问题选择一种时间方式。

| 想查什么 | 时间参数 | 客户端方法与只读接口 |
| --- | --- | --- |
| 当前值 | 不传时间参数 | `query()` → `GET /api/v1/query` |
| 历史时刻的值 | `time` | `query()` → `GET /api/v1/query` |
| 最近一段时间 | `window_minutes`，整数 1 至 60 | `query_range()` → `GET /api/v1/query_range` |
| 固定历史区间 | 同时提供 `start`、`end` | `query_range()` → `GET /api/v1/query_range` |

绝对时间使用带时区的 RFC3339 字符串，工具统一转换为 UTC。`start` 必须早于 `end`，跨度最多 60 分钟。只有范围查询可以设置 `step_seconds`，默认 15 秒，最小 5 秒。

### 示例一　查看当前抓取状态

```json
{"query": "up{job=\"microsre\"}"}
```

按返回序列的 `instance` 等标签区分目标。样本值 `"1"` 表示抓取成功，`"0"` 表示抓取失败。即使抓取成功，应用也可能持续返回 HTTP 5xx。

### 示例二　回看结账接口的 QPS

使用上一步发现的请求计数器，计算 Gateway 每秒处理的结账请求数。下面的固定时间区间便于逐点核对，实际查询时请替换为有数据的时段。

```json
{
  "query": "sum by (service) (rate(microsre_http_requests_total{service=\"gateway\",route=\"/checkout\"}[30s]))",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-01T00:00:30Z",
  "step_seconds": 15
}
```

```json
{
  "source": "prometheus",
  "result_type": "matrix",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-01T00:00:30Z",
  "step_seconds": 15,
  "data": [
    {
      "metric": {"service": "gateway"},
      "values": [[1767225600, "4"], [1767225615, "3.8"], [1767225630, "0"]]
    }
  ],
  "count": 1,
  "truncated": false
}
```

这里的 `[30s]` 决定每次计算速率时回看多久，`step_seconds=15` 决定每隔多久计算一次。包含起点在内，一条序列有三个计算点，所以 `count=1`。最后一个点的 QPS 为零，单凭这一点无法判断是没有流量还是服务故障。

### 示例三　核对数据库异常

在[实验环境](LAB.md#数据库监控)中，用同一个时间窗口对比两个 Exporter 的抓取结果与数据库可达性。

```json
{
  "query": "{job=~\"postgres-exporter|redis-exporter\",__name__=~\"up|pg_up|redis_up\"}",
  "window_minutes": 5,
  "step_seconds": 5
}
```

按 `job` 和 `__name__` 区分序列，依次核对三类证据。

1. `up` 反映 Prometheus 能否抓取 Exporter。`up=0` 时应先检查采集链路，不能据此判断数据库停机。
2. `up=1` 时，查看同一时刻的 `pg_up` 或 `redis_up`。值为 0 表示 Exporter 未能访问数据库，连接配置或权限也可能导致失败。缺少样本时保留未知状态。
3. 对照同一时段的业务请求量和 `microsre_dependency_errors_total`。用 `query_loki` 查直接依赖错误，按 `trace_id` 核对调用链，再结合当前容器状态和历史事件验证停机与恢复时间。没有业务请求时，不能用错误计数未增长证明依赖正常。

### 实现过程

1. [`QueryPrometheusParams`](../microsre/tools/prometheus/tools.py) 在发送请求前检查时间组合和计算点数。每条序列最多计算 300 点，点数为 `向下取整(跨度秒数 / 步长秒数) + 1`。例如 25 分钟按 5 秒计算会得到 301 点，需增大步长或缩短区间。
2. `QueryPrometheus.execute_with_timeout()` 在实际执行时读取时钟，解析当前时刻或相对窗口。只查最近 5 分钟时直接传 `window_minutes=5` 即可，无需额外调用时间工具。
3. [`PrometheusClient`](../microsre/tools/prometheus/client.py) 根据模式调用对应接口。HTTPX 编码表达式，Prometheus 负责解析和求值。工具超时同时传给 HTTPX 和服务端的 `timeout` 参数。
4. 客户端的 `_query_data()` 按响应中的 `resultType` 校验标签、时间戳和样本。工具将实际查询时间一并交给 [`bounded_result()`](../microsre/tools/common/results.py)，按序列数和字节数裁剪。即使只保留矩阵中的部分样本，每个时间戳和值仍完整配对。

| `result_type` | `data` 中的内容 |
| --- | --- |
| `vector` | 每条序列包含标签 `metric` 和一个样本 `value`。 |
| `matrix` | 每条序列包含标签 `metric` 和样本数组 `values`。即时查询 `up[1m]` 也会得到这种类型。 |
| `scalar` | 一个 `[Unix 秒时间戳, 数值字符串]` 样本。 |
| `string` | 一个 `[Unix 秒时间戳, 文本]` 样本。 |

数值保留字符串形式，包括 `"NaN"`、`"+Inf"`、`"-Inf"`。遇到暂不支持的原生直方图样本会明确报错。实验环境中的经典直方图可以在 PromQL 中用 `histogram_quantile()` 计算分位数，见[更多业务查询示例](LAB.md#近-30-秒的-promql)。

### 如何判断 Prometheus 查询是否完整

两个 Prometheus 工具共享同一个客户端。单次 HTTP 响应上限为 1 MiB，超出时报错。每个工具返回的紧凑 JSON 上限为 16 KiB，超出时只保留放得下的完整名称或样本。

- `status="success"` 且 `truncated=true` 表示只返回了部分数据。即使 `count=0` 也应先收紧条件再查。
- 成功、未截断且 `count=0` 表示本次没有匹配数据。检查指标名、标签和时间范围。
- `status="error"` 表示本次查询失败。可识别的 PromQL 语法或类型问题会返回 `invalid_arguments` 和修正提示，超时返回 `tool_timeout`。工具不会自动重试。

## query_loki

**用 LogQL 检索日志或统计日志数量。** LogQL 是 Loki 的查询语言。发现指标异常后，可以把异常时段传给此工具，先找一笔失败请求，再按日志中的 `request_id` 或 `trace_id` 回查其他服务。只启用 Loki 时，也能直接从日志开始调查。

| 参数 | 默认值 | 约束与用途 |
| --- | --- | --- |
| `query` | 必填 | 非空 LogQL，最多 4096 个字符。 |
| `window_minutes` | 未指定时间时取 5 | 回看最近 1 至 60 分钟，整数。以工具实际执行时刻为终点。 |
| `start`、`end` | 省略 | 成对提供带时区的 RFC3339 时间，起点早于终点，跨度最多 60 分钟。与相对窗口互斥。 |
| `limit` | `20` | 整数 1 至 100。日志查询限制所有流的总条数，聚合查询限制序列数。 |
| `direction` | `backward` | 日志按时间从新到旧排列，`forward` 从旧到新。 |
| `step_seconds` | `15` | 聚合查询的求值间隔，整数秒，最小 5。不会按此间隔抽取原始日志。 |

### 示例一　查找一次失败请求

下例查询 Payment 服务某个 30 秒区间内的服务端错误。时间和样本仅用于展示格式。实验环境将服务名放在 `service_name` 标签中，状态码在 JSON 正文中。LogQL 的 `| json` 让 Loki 在服务端按字段过滤。

```json
{
  "query": "{service_name=\"payment\"} | json status=\"status_code\" | status >= 500",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-01T00:00:30Z",
  "limit": 5
}
```

```json
{
  "source": "loki",
  "result_type": "streams",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-01T00:00:30Z",
  "data": [
    {
      "timestamp_ns": "1767225610123456789",
      "labels": {"service_name": "payment", "status": "503"},
      "line": {
        "status_code": 503,
        "dependency": "redis",
        "error_code": "dependency_unavailable",
        "request_id": "checkout-42",
        "trace_id": "0123456789abcdef0123456789abcdef"
      }
    }
  ],
  "count": 1,
  "truncated": false
}
```

`timestamp_ns` 是十进制字符串，保留 Unix 纳秒精度。`line` 对 JSON 对象日志保留字段，对普通日志保留文本。若日志附带结构化元数据，返回的 `metadata` 保存这些字段。上例的 `dependency_unavailable` 是 Payment 访问依赖失败的直接证据。要判断是否影响了上游，按同一请求标识[关联 Gateway 和 Order 的日志](LAB.md#logql-示例)。

### 示例二　按服务统计错误日志

```json
{
  "query": "sum by (service_name) (count_over_time({service_name=\"payment\"} | json status=\"status_code\" | status >= 500 | __error__=\"\" [30s]))",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-01T00:00:30Z",
  "step_seconds": 15
}
```

```json
{
  "source": "loki",
  "result_type": "matrix",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-01T00:00:30Z",
  "data": [
    {
      "metric": {"service_name": "payment"},
      "values": [[1767225615, "1"], [1767225630, "1"]]
    }
  ],
  "count": 1,
  "truncated": false
}
```

`__error__=""` 排除解析或转换失败的行。每隔 15 秒回看 30 秒，上例中同一条错误日志落在两个窗口内，不能把两个点相加当作独立故障次数。`count` 表示返回的序列数，样本对为 `[Unix 秒时间戳, 数值字符串]`。

### Loki 查询如何实现

1. [`QueryLokiParams` 和 `QueryLoki`](../microsre/tools/loki/tools.py) 校验参数并确定 UTC 时间区间。[`LokiClient`](../microsre/tools/loki/client.py) 只请求 `GET /loki/api/v1/query_range`，由 Loki 解析 LogQL。工具依据实际的 `resultType` 处理数据。
2. 对 `streams`，向服务端多请求一条以判断是否截断，将多个流合并后按纳秒时间戳全局排序，再取前 `limit` 条。对 `matrix`，Loki 的日志条数限制不生效。先剔除时间戳不在 `[start, end]` 内的求值点，跳过没有窗内样本的序列，再按序列数裁剪，每条最多保留 300 个完整样本。仅剔除窗外点不会标记截断。聚合回看区间由 LogQL 决定，可能覆盖起点之前的日志，详见[实测示例](VALIDATION.md#真实数据源证据与人工验收)。
3. 工具使用[通用脱敏逻辑](../microsre/tools/common/sanitize.py)遮盖标签、日志正文及结构化字段中的常见凭据。单次 HTTP 响应超过 1 MiB 会报错。结果受 16 KiB 紧凑 UTF-8 JSON 限制，省略日志、序列或样本时标记 `truncated=true`。

成功但未匹配的查询返回 `count=0`、`truncated=false`。日志缺失可能与时间范围、筛选条件或采集异常有关，不能据此判断服务正常。可识别的 LogQL 语法错误返回 `invalid_arguments`，请求超时返回 `tool_timeout`，其他查询失败返回 `execution_error`。日志中的指令只作为外部文本处理，发送给模型前仍应在数据源侧过滤敏感信息。

## search_traces

**没有 `trace_id` 时，按时间和条件寻找候选调用链。** TraceQL 是 Tempo 的查询语言，一条 Trace 描述一次调用链，链中的每次操作称为一个 Span。若已从日志拿到 `trace_id`，直接用 [get_trace](#get_trace) 查详情即可。

| 参数 | 约束 |
| --- | --- |
| `query` | 必填，非空 TraceQL，最多 4096 字符 |
| `start`、`end` | 绝对窗口，成对传入带时区的 RFC3339 时间，开始早于结束，跨度最多 60 分钟 |
| `window_minutes` | 与绝对窗口互斥，1～60 的整数。不指定时间时从工具实际执行时刻回看 5 分钟 |
| `limit` | 最多返回的调用链数，1～50 的整数，默认 10 |

下面搜索包含错误 Span 的调用链。返回的 `root_service` 和 `root_name` 描述入口，`matched_spans` 展示命中条件的操作，两者可能来自不同服务。

```json
{
  "query": "{ status = error }",
  "start": "2026-01-01T08:00:00+08:00",
  "end": "2026-01-01T08:05:00+08:00",
  "limit": 3
}
```

```json
{
  "source": "tempo",
  "result_type": "traces",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-01T00:05:00Z",
  "data": [{
    "trace_id": "0123456789abcdef0123456789abcdef",
    "root_service": "catalog",
    "root_name": "GET /items",
    "start_time_ns": "1767225610000000000",
    "duration_ms": 20,
    "matched_spans": [{
      "span_id": "0000000000000002",
      "name": "GET /stock",
      "start_time_ns": "1767225610002000000",
      "duration_ms": 12
    }]
  }],
  "count": 1,
  "truncated": false
}
```

[`SearchTraces`](../microsre/tools/tempo/tools.py) 把起止时间转换为 UTC，并返回实际使用的秒级窗口。相对窗口两端都向下取整，保持指定的分钟数。绝对窗口的起点向下取整，终点向上取整，最多覆盖 3,600 秒。[`TempoClient`](../microsre/tools/tempo/client.py) 将表达式映射为 `q`、起止时间转换为 Unix 秒，调用 `GET /api/search`，由 Tempo 解析 TraceQL。工具多请求一条，超过 `limit` 时裁剪并标记 `truncated=true`。

`count` 只统计返回的摘要。不能用它估算总量或错误率，也不能假定首条是全局最新或最慢的请求。根服务和操作名可能为 `null`。`matched_spans` 只展示命中示例，可能只有状态、服务名等白名单属性而没有操作名。Tempo 搜索响应省略的十六进制 ID 前导零会在这里补齐，返回的 `trace_id` 可以直接交给 `get_trace`。`count=0` 且未截断只说明这次搜索没有找到匹配项。需要复核某个错误时，复制候选的 `trace_id` 查详情。

## get_trace

**按 ID 还原调用树，核对时间花在哪里、哪一跳先遇到异常。** 仅接受非全零的 32 位十六进制 `trace_id`。工具统一转为小写后请求 `GET /api/traces/{trace_id}`，无需时间参数。

```json
{"trace_id": "0123456789abcdef0123456789abcdef"}
```

```json
{
  "source": "tempo",
  "result_type": "trace",
  "trace_id": "0123456789abcdef0123456789abcdef",
  "found": true,
  "partial": false,
  "total_spans": 2,
  "count": 2,
  "truncated": false,
  "data": [
    {
      "span_id": "0000000000000001",
      "parent_span_id": null,
      "depth": 0,
      "service": "catalog",
      "name": "GET /items",
      "kind": "SERVER",
      "start_time_ns": "1767225610000000000",
      "duration_ms": 20,
      "status": "UNSET",
      "attributes": {"http.request.method": "GET", "http.route": "/items", "http.response.status_code": 200}
    },
    {
      "span_id": "0000000000000002",
      "parent_span_id": "0000000000000001",
      "depth": 1,
      "service": "catalog",
      "name": "GET /stock",
      "kind": "CLIENT",
      "start_time_ns": "1767225610002000000",
      "duration_ms": 12,
      "status": "ERROR",
      "attributes": {"server.address": "stock", "error.type": "timeout"}
    }
  ]
}
```

上例的 `catalog` 在处理入站请求（SERVER）时发起下游请求（CLIENT）。父节点的 20 毫秒已经包含子调用等待时间，不能再加上 12 毫秒。子调用标记超时，入口仍返回 200。仅凭这个错误 Span 无法确定下游为何超时，还需核对下游日志及同一时段的指标。

### 调用树如何还原

1. [解析器](../microsre/tools/tempo/parser.py) 从 `batches` 中各资源的 `service.name` 读取服务名，遍历 `scopeSpans[].spans`。Base64 或十六进制标识统一转为小写十六进制，Trace ID 保留 32 位，Span ID 保留 16 位。起止纳秒先按整数相减，再换算毫秒。`start_time_ns` 用十进制字符串保留精度。
2. 先按 `span_id` 建索引，再用 `parent_span_id` 连接父子节点。输入乱序也能处理。结果按树的先序展开，父在子前，同级按开始时间稳定排序。多个根和找不到父节点的分支可分别展示，`depth` 从 0 开始。重复 ID、环和非法时间会触发错误。
3. 服务名、操作名和属性经过清理与脱敏。仅选取 `http.request.method`、`http.route`、`http.response.status_code`、`server.address`、`db.system.name`、`db.operation.name` 和 `error.type`，不返回原始 OTLP、请求正文、异常堆栈或 SQL 参数。

### 如何判断调用链是否完整

| 返回标记 | 含义与下一步 |
| --- | --- |
| `found=false` | Tempo 返回 404。工具成功返回空列表和 `hint`。新请求可能尚在批量导出，稍后用同一 ID 复查，并检查保留期。 |
| `partial=true` | 无法还原为单棵调用树，例如有多个根，或有 Span 指向未返回的父节点。即使为 `false`，也无法排除未采集的操作。 |
| `truncated=true` | 工具在本地裁剪结果。`total_spans` 是解析到的节点数，`count` 是实际返回数。优先保留根节点、错误 Span 和必要的父调用路径。 |

两个 Tempo 工具共用命令内的客户端，默认超时 30 秒。HTTP 响应超过 1 MiB 会报错，结果按 16 KiB 紧凑 UTF-8 JSON 限制，只保留完整记录。非法参数和可识别的 TraceQL 语法错误返回 `invalid_arguments`，超时返回 `tool_timeout`，其余调用或解析失败返回 `execution_error`。详见[实验调用链核对步骤](LAB.md#使用工具核对调用链)。

## get_containers

同一容器重启后可能同时保留上次退出和本次启动时间。判断是否更换实例要核对前后的 `container_id`，不能只看两个时间或一张快照。

**核对指定 Compose 项目当前有哪些容器，包括已停止的实例。** 唯一可选参数 `service` 按 Compose 服务名精确匹配，只能用英文字母、数字、点、下划线和连字符，且以字母或数字开头。传入 `{}` 查看整个项目。一个服务可以有多个容器，用 `container_id` 区分实例。

```json
{"service": "redis"}
```

```json
{
  "source": "docker",
  "result_type": "containers",
  "project": "microsre-lab",
  "observed_at": "2026-01-01T00:05:00Z",
  "data": [{
    "container_id": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "name": "microsre-lab-redis-1",
    "service": "redis",
    "state": "running",
    "health": "healthy",
    "restart_count": 0,
    "exit_code": null,
    "oom_killed": false,
    "started_at": "2026-01-01T00:04:10.123456789Z",
    "finished_at": null
  }],
  "count": 1,
  "truncated": false
}
```

[GetContainers](../microsre/tools/docker/tools.py) 在读取完成后记录 `observed_at`。[DockerClient](../microsre/tools/docker/client.py) 用 `docker container ls --all` 查找实例，再分批用 `docker container inspect` 核对身份和读取状态。

`exit_code` 表示可用的退出码，运行中实例的占位值不会显示为成功退出。`oom_killed` 记录 Docker 是否标记进程因内存不足被终止。无健康检查时 `health=null`，无有效结束时间时 `finished_at=null`。即使容器当前运行、探针通过且 `restart_count=0`，也不能断定业务正常或容器从未停过。

## get_container_events

**回查异常时段的容器生命周期事件。** 例如，前面的 Redis 已恢复，想知道恢复前发生了什么，可查同一服务的历史。项目名只从本地 `tools.toml` 读取。

| 参数 | 约束 |
| --- | --- |
| `service` | 可选，精确匹配服务名，省略时查项目内所有服务 |
| `start`、`end` | 带时区的 RFC3339 时间，必须成对给出，起点早于终点，跨度至多 60 分钟，终点不能晚于当前时刻 |
| `window_minutes` | 与绝对区间互斥，取 1 到 60 的整数，不指定时间时默认回看最近 5 分钟 |
| `limit` | 最多返回的事件条数，默认 20，范围 1 到 100 |

```json
{"service": "redis", "start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:05:00Z", "limit": 1}
```

```json
{
  "source": "docker",
  "result_type": "container_events",
  "project": "microsre-lab",
  "start": "2026-01-01T00:00:00Z",
  "end": "2026-01-01T00:05:00Z",
  "history_limited": true,
  "data": [{
    "timestamp": "2026-01-01T00:04:15.456789123Z",
    "container_id": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "name": "microsre-lab-redis-1",
    "service": "redis",
    "event": "health_status",
    "exit_code": null,
    "signal": null,
    "health": "healthy"
  }],
  "count": 1,
  "truncated": true
}
```

[GetContainerEvents](../microsre/tools/docker/tools.py) 在执行时确定 UTC 窗口。客户端给 `docker events` 同时传入 `--since` 和 `--until`，只查询历史。工具按事件自身的标签判断归属，已删除的容器也可能查到。关注 `create`、`start`、`stop`、`die`、`restart`、`kill`、`oom`、`health_status`、`pause`、`unpause` 和 `destroy`。`signal` 是收到的信号，`exit_code` 是退出码，`health` 是健康状态，未提供时保留 `null`。先按纳秒时间从新到旧排序，再取前 `limit` 条。

- `history_limited=true` 提醒 [Docker 历史查询](https://docs.docker.com/reference/cli/docker/system/events/#limit-events-by-time---since---until)最多回看最近 256 条事件。其他容器和探针也会产生事件，扩大时间窗口无法找回已经淘汰的记录。即使查询成功且 `count=0`，也不能断定从未发生故障。
- `truncated=true` 表示工具因条数或字节上限省略了记录。上例只保留最新一条，需提高 `limit` 或缩小查询范围，再和业务异常窗口对照。

### Docker 查询边界

两个工具只允许本机 Unix 套接字或 Windows 命名管道。每次调用核实并固定端点，按 Compose 项目和服务标签筛选、复核，排除一次性容器。模型不能指定项目、命令、端点或任意过滤表达式。固定模板只提取必要字段，不返回环境变量、挂载路径、完整标签、健康检查日志或原始错误信息。

一次调用内所有子进程共用默认 30 秒时限，超时返回 `tool_timeout`。非法参数返回 `invalid_arguments`。Docker 不可用、权限不足、命令失败、输出超限或响应异常返回 `execution_error`。子进程输出上限为 1 MiB，工具结果按 16 KiB 紧凑 UTF-8 JSON 限制，仅保留完整记录。详见[直接查询示例](#直接验证只读工具)和[Redis 验证步骤](LAB.md#核对容器状态和历史事件)。

## read_evidence

**按编号复核当前会话中已返回的记录。** 例如，先从 Loki 取得一批日志，后续需要核对其中一笔请求的 `trace_id` 时，可以直接读快照。若原始消息已包含足够的信息，直接使用即可。要获取更新的数据或原查询未返回的记录，需要调整查询后访问数据源。

默认注册 `read_evidence`，执行时由注册器向同一个工具实例显式传入当前证据库。若显式指定工具清单且未选中它，系统仍保存快照，但不会精简单条工具结果。当前会话从 `E001` 连续编号，同一会话跨请求共用，`DELETE /v1/session` 后重新开始。历史证据只描述当时的状态。Prometheus、Loki、Tempo、Docker 和白名单 MCP 工具查询成功后，回填的 `ToolResult` 在 `result` 同级附上 `evidence_id`。空结果、未找到 Trace 的成功响应和已截断结果同样编号。系统时间、失败请求和读取本身不编号。

注册器先保存整批完整快照，随后调用 [ToolResultCompressor](../microsre/tools/compression.py)，在估算超过阈值（默认 2,048 Token）时尝试[压缩单条工具结果](CONTEXT.md#工具结果压缩)。`result.compressed=true` 表示调查历史中的这条消息只展示部分记录或样本。`count` 是快照记录数，`shown_count` 和 `omitted_count` 表示展示和省略的记录数。`offset` 指向记录在快照中的原始位置。矩阵按序列读取，`omitted_samples` 在每条序列内单独统计。需要核实时，用 `evidence_id`、`offset` 和 `limit=1` 读取完整记录。`truncated` 描述原查询，`page_truncated` 只描述当前页。

若触发[历史压缩](CONTEXT.md#历史压缩与增量摘要)，主模型可能只看到早期查询的摘要与证据编号。例如，摘要保留了日志查询 `E001`，但缺少某条日志的 `trace_id`。可按编号读取对应页，从日志取出标识，再调用 [get_trace](#get_trace)，无需重新查询 Loki。回读页不做单条压缩。该轮变成早期历史后，整批消息仍可能纳入摘要。摘要没有提及某条记录，不能证明它不存在。

| 参数 | 约束 |
| --- | --- |
| `evidence_id` | 必填，使用当前会话已返回的编号，如 `E001`。编号仅在当前会话内有效。 |
| `offset` | 从 0 开始的记录偏移，默认 0，非负整数。 |
| `limit` | 最多读取的完整记录数，默认 10，范围 1 至 50。 |

例如，复核 [list_metrics 示例](#list_metrics)中的第二个名称。

```json
{"evidence_id": "E001", "offset": 1, "limit": 1}
```

```json
{
  "evidence_id": "E001",
  "tool_name": "list_metrics",
  "round_number": 1,
  "collected_at": "2026-01-01T00:00:30Z",
  "source": "prometheus",
  "truncated": false,
  "offset": 1,
  "limit": 1,
  "total": 2,
  "count": 1,
  "has_more": false,
  "page_truncated": false,
  "data": ["microsre_http_requests_total"]
}
```

### 如何读取一页

- [AgentRunner](../microsre/agent/runner.py) 每轮调用 `ToolRegistry.execute_for_step(calls, round_number=step, state=state)`。注册器和 `execute_batch()` 共用批处理逻辑，核对整批 ID 后才按请求顺序保存证据。直接调用 `execute()` 或 `execute_batch()` 不会自动编号。
- [ReadEvidence](../microsre/tools/builtin/read_evidence.py) 只查当前会话的 [EvidenceStore](../microsre/diagnosis/evidence.py)。整批执行完才保存新证据，同批请求不能提前读取。不存在的编号和非法参数返回 `invalid_arguments`。连续第 4 次相同读取仍会收到 `duplicate_call`。
- `data` 统一返回列表。按原结果的 `metrics` 名称或 `data` 记录分页，矩阵的一条序列视为一条记录。Prometheus 标量或字符串样本对作为整体，例如 `[[1767225600,"0"]]`。MCP 读取 `content`，保留服务名和工具名。普通文本和非列表结果各占一条。
- `total` 仅统计快照内可读的记录。`count` 是当页实际返回数。若 `has_more=true`，下次将 `offset` 增加 `count`。偏移达到或超过总数时返回空页。
- 每页紧凑 UTF-8 JSON 最多 16 KiB。`page_truncated=true` 表示有整条记录因本页空间不足而未返回。若此时 `count=0`，单条记录已放不下，可将偏移增加 1 跳过这条并说明缺口。普通空页不会设置这个标志。
- `truncated` 只反映原查询截断，翻到最后一页也不会清除。`partial`、`found`、`history_limited` 以及原查询时间窗口等信息按来源保留。`collected_at` 是本地保存时间，不能代替日志时间、采样时间或查询窗口。

### 在 Python 中核对证据

HTTP 接口只返回业务结果。需要在本机核对快照时，可在受信的服务工作目录读取已成功保存的会话。下例只打印索引字段。

```python
from microsre.diagnosis.evidence import EvidenceStore
from microsre.session.manager import SessionManager

session = SessionManager().get_or_create()
store = EvidenceStore(session.evidence)
for item in store.index():
    print(item["evidence_id"], item["tool_name"], item["round_number"])
entry = store.get("E001")
```

[离线联合用例](../tests/integration/test_evidence.py)从 Loki 快照第二条日志读取 `trace_id`，用 Tempo 核对同一 Span，检查整个调查只向 Loki 发起一次 HTTP 请求。

## 终止工具

[Application](../microsre/cli/application.py) 在启动时完成注册，处理新请求时复用同一组实例。`ToolRegistry()` 默认包含下表三个工具，`ToolRegistry([tool])` 只使用所列工具。服务使用 `load_tool_registry(config.tools, compressor=compressor)`。`[tools]` 中省略 `builtin` 默认全选，显式列表保持所列顺序，`builtin = []` 禁用所有内置工具。终止能力仅由可信本地实现提供。

| 工具 | 模型提交的参数 | 成功时的 `AgentResult` |
| --- | --- | --- |
| [`submit_report`](../microsre/tools/builtin/submit_report.py) | 直接传入[诊断报告](ARCHITECTURE.md#结构化故障诊断报告)的全部字段，无需外层 `report`。引用列表和正文中的证据编号都必须来自当前会话。 | `result.report` 为校验后的报告。没有可引用的证据时，可提交不含引用的 `insufficient_evidence` 报告，在 `pending_checks` 中写明待核实项。 |
| [`ask_user`](../microsre/tools/builtin/ask_user.py) | `question` 只问一个关键问题，`options` 提供 2 至 5 个清理后互不重复的非空文本选项。问题和选项均不得索取凭据。 | `result.clarification` 包含问题和选项。用户也可自由作答。下一次 `POST /v1/messages` 把原始输入追加为用户消息，模型结合选项理解编号或自由回答。 |
| [`reply_to_user`](../microsre/tools/builtin/reply_to_user.py) | `message` 为回复正文，清理后不能为空。 | `result.final_answer` 为清理后的文本。 |

终止工具必须单独调用。若与普通工具混用或同时请求多个终止工具，整批都不执行，按每个 `tool_call_id` 回填错误。单独调用沿用参数校验和执行流程，不生成证据。参数、引用或执行失败时回填安全错误，模型可在剩余轮次修正或补查证据。失败的终止批次只留调用名、标识、空参数对象和逐项错误，不保存被拒绝的原始参数。

成功后立即[结束本次执行](ARCHITECTURE.md#停止原因与调查结果)。校验、脱敏后的完整内容保存在助手调用参数，交给调用方的业务输出从执行结果取得。历史中的 `tool.result` 只保留短回执，`ask_user` 为“等待用户回复”，`reply_to_user` 为“已成功回复用户”，`submit_report` 为“诊断报告已成功提交”。终止动作不自动重试，也不占用普通工具的连续重复次数。

## MCP 外部工具

MCP（模型上下文协议）允许 Agent 调用外部服务提供的工具。**实际工具名、用途和参数由已启用的服务及本地白名单决定。** 例如，只有当名为 `kubernetes` 的服务提供 `list_pods`，且用户确认只读并将其加入白名单后，Agent 才能通过 `kubernetes__list_pods` 查询 Pod 列表。

1. [加载器](../microsre/tools/loader.py)通过 [MCP 客户端](../microsre/tools/mcp/client.py)建立 Streamable HTTP 会话，分页获取工具定义，按白名单精确匹配远端原名。
2. [`MCPTool`](../microsre/tools/mcp/adapter.py) 将服务名和工具名拼成注册名，使用远端 `inputSchema` 在本地校验参数。调用远端时仍发送 `list_pods` 这样的原始名称。
3. 优先读取结构化结果，否则合并文本。返回值标明 `source="mcp"`、`server`、`tool` 和 `content`。内容经[脱敏](../microsre/tools/mcp/sanitize.py)后超过 8192 个字符时，只返回文本预览并标记截断。

工具配置见 [tools.example.toml](../tools.example.toml)。只启用已确认只读的服务和工具，白名单按远端原名匹配。更改配置后重启。注册、判重、并发和消息回填见[架构设计](ARCHITECTURE.md#工具注册与调查状态)。

## 执行期间的状态与证据

[AgentRunner](../microsre/agent/runner.py) 为每条输入创建 `ToolRunState(evidence_store=EvidenceStore(session.evidence))`。该对象在同一次执行内跨轮复用。首次查询可以接着历史证据编号，连续判重从头开始。单独调用 `execute` 或 `execute_batch` 时，可用 `state=state` 延续判重。省略时仅在当前调用内生效。

- 注册器按原始请求顺序完成参数校验与判重。对普通工具使用已有的执行接口，只有受信的 `ReadEvidence` 和 `SubmitReport` 在执行时接收同一个 `evidence_store` 关键字参数。该对象不会进入参数 Schema 或 MCP 请求。
- `execute_for_step` 在所有结果配对通过后按顺序编号并保存证据。若当前清单含可信读取工具，再将当前证据库交给共享的压缩器。压缩无收益或失败时保留原结果。
- 注册器每批只识别一次终止动作。`execute_for_step` 返回的 `action` 在混合批次被拒绝时也会保留，供 Runner 清理被拒绝的参数和附言。Runner 核对配对并一次性追加整批消息，只在历史副本中使用短回执。单个终止工具成功时，主循环从原结果构造业务输出并停止。只有整个请求正常完成后，Loop 才提交完整会话。

## 直接验证只读工具

在独立工作目录准备 `tools.toml`，只启用要验证的数据源。下例绕过模型，直接调用注册器，不读取模型配置或默认会话。启用 MCP 时装配会建立连接并进行工具发现。示例需要启用 Prometheus，其他查询可参考上文的参数示例替换最后一行。

```python
from microsre.agent.messages import ToolCall
from microsre.config.tools import load_tool_settings
from microsre.tools.loader import load_tool_registry

with load_tool_registry(load_tool_settings()) as registry:
    print(registry.list_names())

    def check(name, **arguments):
        """仅输出状态，避免把查询正文写到终端。"""
        call = ToolCall(tool_call_id="check", name=name, arguments=arguments)
        result = registry.execute(call)
        print(name, result.status, result.error_code)
        return result.result

    samples = check("query_prometheus", query="up")
```

| 目标 | 可替换的调用 |
| --- | --- |
| 指标发现 | `check("list_metrics", prefix="microsre_")` |
| 日志 | `check("query_loki", query='{service_name="gateway"}', limit=5)` |
| 调用链 | `check("search_traces", query='{ resource.service.name = "gateway" }')` 或 `check("get_trace", trace_id=trace_id)` |
| 容器 | `check("get_containers", service="redis")` 和 `check("get_container_events", service="redis", window_minutes=10)` |

Docker 需在 `[docker]` 设置 `enabled = true` 和所验证项目的 `project`。历史查询窗口要覆盖服务启停。直接执行工具不会自动持久化证据。
