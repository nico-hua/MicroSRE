# Agent 工具设计

MicroSRE 自带 **3 个只读工具**。默认可以查询系统时间。启用 Prometheus 后，Agent 还可以发现指标名、查询指标值和回看历史变化。

| 工具 | 适合回答的问题 | 数据来源 | 何时可用 |
| --- | --- | --- | --- |
| [`get_current_time`](#get_current_time) | 现在是几点？如何确定要回查的截止时间？ | 运行 Agent 的主机时钟 | 默认启用 |
| [`list_metrics`](#list_metrics) | 这个环境有哪些 HTTP 请求指标？ | Prometheus 指标名称索引 | 启用 Prometheus |
| [`query_prometheus`](#query_prometheus) | 当前抓取是否正常？过去 5 分钟结账接口的 QPS 如何变化？ | Prometheus 时间序列 | 启用 Prometheus |

还可以通过 [MCP 接入外部工具](#mcp-外部工具)。在当前工作目录运行 `python -m microsre tools list` 可查看实际启用的工具。该命令无需模型配置，不请求 Prometheus，但会连接已启用的 MCP 服务发现工具。

下文的输入是模型提交的 `arguments`，输出是工具成功时的 `result`。时间、指标和样本均用示例值说明格式。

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

### 实现过程

1. [`QueryPrometheusParams`](../microsre/tools/prometheus/tools.py) 在发送请求前检查时间组合和计算点数。每条序列最多计算 300 点，点数为 `向下取整(跨度秒数 / 步长秒数) + 1`。例如 25 分钟按 5 秒计算会得到 301 点，需增大步长或缩短区间。
2. `QueryPrometheus.execute_with_timeout()` 在实际执行时读取时钟，解析当前时刻或相对窗口。只查最近 5 分钟时直接传 `window_minutes=5` 即可，无需额外调用时间工具。
3. [`PrometheusClient`](../microsre/tools/prometheus/client.py) 根据模式调用对应接口。HTTPX 编码表达式，Prometheus 负责解析和求值。工具超时同时传给 HTTPX 和服务端的 `timeout` 参数。
4. 客户端的 `_query_data()` 按响应中的 `resultType` 校验标签、时间戳和样本。`_query_result()` 记录实际查询时间，按序列数和字节数裁剪。即使只保留矩阵中的部分样本，每个时间戳和值仍完整配对。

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

## MCP 外部工具

MCP（模型上下文协议）允许 Agent 调用外部服务提供的工具。**实际工具名、用途和参数由已启用的服务及本地白名单决定。** 例如，只有当名为 `kubernetes` 的服务提供 `list_pods`，且用户确认只读并将其加入白名单后，Agent 才能通过 `kubernetes__list_pods` 查询 Pod 列表。

1. [加载器](../microsre/tools/loader.py)通过 [MCP 客户端](../microsre/tools/mcp/client.py)建立 Streamable HTTP 会话，分页获取工具定义，按白名单精确匹配远端原名。
2. [`MCPTool`](../microsre/tools/mcp/adapter.py) 将服务名和工具名拼成注册名，使用远端 `inputSchema` 在本地校验参数。调用远端时仍发送 `list_pods` 这样的原始名称。
3. 优先读取结构化结果，否则合并文本。返回值标明 `source="mcp"`、`server`、`tool` 和 `content`。内容经[脱敏](../microsre/tools/mcp/sanitize.py)后超过 8192 个字符时，只返回文本预览并标记截断。

工具配置见 [tools.example.toml](../tools.example.toml)。要亲自运行，可参照 [CLI 指南中的直接查询示例](CLI.md#直接执行-promql)和 [MCP 配置示例](CLI.md#接入只读-mcp-工具)。工具注册、判重、并发和消息回填的通用机制见[架构设计](ARCHITECTURE.md#工具注册与调查状态)。
