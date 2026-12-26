# 微服务实验环境设计

结账请求超时，能否再提交一次？[lab/](../lab/) 用三个 FastAPI 服务、PostgreSQL 和 Redis 演示订单落库、模拟支付与故障恢复。用[本机流量工具](#本机流量工具)产生请求，在 [Prometheus](#prometheus-监控) 中观察错误率和延迟，再用[分布式追踪](#分布式追踪)定位单笔结账失败的环节。Payment 不扣款，实验无需模型。实验服务与 Agent 互不导入，容器故障不会改变 Agent 的[内置样本](../microsre/tools/builtin/data.py)。

## 启动与数据保留

先在仓库根目录按 [README](../README.md#微服务实验环境) 启动服务并结账一次。下文在同一个 PowerShell 窗口使用 `$gateway`、`$checkout` 和 `$order`，故障示例另需 `curl.exe`。暂时不要执行 `down`。

- 首次创建的 `lab/.env` 只保存实验用 `LAB_POSTGRES_PASSWORD`。保留原文件，避免同名环境变量覆盖它。不要打印该文件或包含密码的完整 Compose 配置。
- [Compose](../lab/compose.yaml) 在空的 `pgdata` 命名卷上初始化 PostgreSQL，并执行 [orders.sql](../lab/sql/orders.sql)。重启或重建容器会复用已有数据，修改 SQL 或密码文件不会自动修改现有数据库。
- Prometheus 在独立的 `promdata` 命名卷中保存抓取历史。应用进程重启会重置自身计数器，Prometheus 中的历史样本仍在。
- Tempo 使用独立的 `tempodata` 命名卷保存追踪数据，块保留期为 24 小时。过期数据由后台任务清理。
- Redis 关闭快照和追加日志，数据只驻留内存。停止 Redis 会丢失所有临时回执，以下故障实验只应在本地实验环境执行。

## 服务拓扑与部署

三个应用共用 [Dockerfile](../lab/Dockerfile) 和[实验依赖](../lab/requirements.txt)，由 Uvicorn 加载各模块的 `app`，在容器内监听 8000。Gateway、Prometheus 和 Tempo 查询接口仅绑定宿主机 `127.0.0.1`，默认端口依次为 18080、9090 和 3200。可在启动前分别设置 `LAB_GATEWAY_PORT`、`LAB_PROMETHEUS_PORT` 和 `LAB_TEMPO_PORT`。

| 服务 | 接口或地址 | 职责 |
| --- | --- | --- |
| [Gateway](../lab/services/gateway.py) | `POST /checkout`、`GET /orders/{order_id}` | 校验请求，转发到 `ORDER_URL=http://order:8000` |
| [Order](../lab/services/order.py) | `POST /orders`、`GET /orders/{order_id}` | 管理订单状态，向 `PAYMENT_URL=http://payment:8000` 请求支付 |
| [Payment](../lab/services/payment.py) | `POST /payments` | 生成或复用模拟支付回执 |
| PostgreSQL | `postgres:5432`，镜像 `postgres:17.12-bookworm` | 在内部网络 `orders` 为 Order 保存订单 |
| Redis | `redis:6379`，镜像 `redis:7.4-alpine` | 在内部网络 `payments` 为 Payment 缓存回执 |
| Prometheus | `prometheus:9090`，镜像 `prom/prometheus:v3.5.1` | 在默认网络抓取三个应用的 `/metrics`，不接入 `orders` 或 `payments` 网络 |
| [OpenTelemetry Collector](../lab/observability/otel-collector/config.yaml) | `otel-collector:4318`，镜像 `otel/opentelemetry-collector:0.137.0` | 接收应用导出的 OTLP/HTTP 数据，批量转发给 Tempo |
| [Tempo](../lab/observability/tempo/tempo.yaml) | `tempo:4317` 接收 OTLP/gRPC，`tempo:3200` 提供查询 | 镜像 `grafana/tempo:2.9.0`，单体运行，使用本地存储 |

应用启动时等待直接业务依赖健康，无需等待追踪后端。运行中，应用的 `GET /health` 只检查本进程能否响应。即使支付或查单失败，Gateway 仍可返回 `{"service":"gateway","status":"ok"}`。

## 一次结账如何完成

```mermaid
sequenceDiagram
    autonumber
    participant C as 客户端
    participant G as Gateway
    participant O as Order
    participant D as PostgreSQL
    participant P as Payment
    participant R as Redis
    C->>G: POST /checkout，金额、币种及可选幂等键
    G->>O: POST /orders
    O->>D: 创建 pending 订单或按键取回已有订单
    D-->>O: 订单快照
    alt pending 且参数一致
        O->>P: POST /payments，附 order_id
        P->>R: SET NX GET，首份回执有效 86400 秒
        R-->>P: 首次写入或返回已有回执
        P-->>O: 200，支付回执
        O->>D: 核对回执后将 pending 改为 paid
    else paid 且参数一致
        O->>O: 从订单还原回执，跳过 Payment
    end
    O-->>G: 201，支付回执
    G-->>C: 200，返回相同回执
    C->>G: GET /orders/{order_id}
    G->>O: 按订单号查询
    O->>D: 读取订单状态
    D-->>O: 订单快照
    O-->>G: 200，订单详情
    G-->>C: 200，订单详情
```

上图展示成功路径。三个服务复用 [Pydantic v2 模型](../lab/services/models.py)。成功时 Payment 和 Gateway 返回 200，Order 的 `POST /orders` 保持原有的 201，查单返回 200。

- 结账和创建订单接收 `{"amount_cents":2599,"currency":"CNY"}`。金额为正整数分，最大 `2^63 - 1`，拒绝字符串、浮点数和布尔值。币种限三个大写英文字母，默认 `CNY`。支付还要提供 UUID 格式的 `order_id`。请求体拒绝额外字段。
- 成功回执包含 `amount_cents`、`currency`、`order_id`、`payment_id` 和 `status="paid"`。上游校验下游响应结构、金额和币种，Order 另核对订单号。
- 结账通过幂等校验后，Order 在响应头中返回 `X-Order-ID`，Gateway 收到后回传。即使支付结果未知，也可用它查单。查询只读 PostgreSQL，返回上述五个字段及 `created_at`、`updated_at`。`pending` 和 `failed` 的 `payment_id` 为 `null`。订单不存在返回 404，订单号格式错误返回 422。

### 两层幂等与订单状态

`Idempotency-Key` 可选，由 1 至 128 个可见 ASCII 字符组成，不含空格。重复传该请求头或格式不合法返回 422。**一次业务操作使用一个键，手动重试保留原键和原参数。** 省略时每次结账都会新建订单。同键换金额或币种返回 409，原订单不变。Gateway 只把键转给 Order，Payment 按订单号去重。

| 同键同参数命中的订单 | Order 如何处理 |
| --- | --- |
| `pending` | 复用原订单号请求支付。超时、依赖不可用或回执无法确认时，不据此标记失败 |
| `paid` | 直接从订单返回已保存的回执，不访问 Payment 和 Redis |
| `failed` | 返回 409，不再次支付。只有 Payment 明确返回业务冲突 409 才会触发此状态 |

[订单存储](../lab/services/postgres.py)通过唯一约束防止同键重复建单。创建和更新各自提交，等待 HTTP 支付时不持有数据库事务。仅 `pending` 可进入终态，并发更新以数据库中先写入的终态为准。

[支付回执存储](../lab/services/receipts.py)使用单条 `SET payment:<order_id> <回执> EX 86400 NX GET`。首次写入后 24 小时过期，重复请求原子地取回已有值，不覆盖也不续期。同订单号、同金额和币种返回原支付号，参数不一致返回 409。

PostgreSQL 和 Redis 之间没有分布式事务。若 Payment 已成功而 Order 未记录结果，订单可能仍为 `pending`。这时同键重试依赖 Redis 中的回执。过期或重启 Redis 后可能生成新支付号，无法保证支付只发生一次。服务不自动重放请求。

### 验证重复支付与冲突

在 README 的原幂等键下将金额改为 2600 分，Gateway 应返回 409。

```powershell
$originalKey = $checkout.Headers['Idempotency-Key']
'{"amount_cents":2600}' | curl.exe -sS -i -H 'Content-Type: application/json' `
    -H "Idempotency-Key: $originalKey" --data-binary '@-' "$gateway/checkout"
```

在停止 Redis 前，用 Order 容器访问内部 Payment，复用 README 中刚生成的订单号。这样能绕过 Order 对 `paid` 订单的直接返回。首次请求应返回 200 和原支付号，改金额后应返回 409。两次查看的 TTL（剩余秒数）应为正数，重放不会刷新它。

```powershell
$receipt = "payment:$($order.order_id)"
docker compose --env-file lab/.env -f lab/compose.yaml exec -T redis redis-cli TTL $receipt
@'
import sys
import httpx

for amount in (2599, 2600):
    body = dict(order_id=sys.argv[1], amount_cents=amount, currency="CNY")
    result = httpx.post("http://payment:8000/payments", json=body)
    print(result.status_code, result.json())
'@ | docker compose --env-file lab/.env -f lab/compose.yaml exec -T order python - $order.order_id
docker compose --env-file lab/.env -f lab/compose.yaml exec -T redis redis-cli TTL $receipt
```

## 连接超时与错误映射

[公共处理逻辑](../lab/services/common.py)用 FastAPI 的 `lifespan` 管理客户端和连接池。每一跳只报告自己直接访问的服务或依赖。HTTPX 连接超时为 1 秒，读写和等待连接池的超时在 Gateway 各为 5 秒，在 Order 各为 3 秒。PostgreSQL 每次存储操作限时 1 秒，Redis 写入及查重限时 2 秒。这些限制分别生效。

| 当前服务遇到的情况 | HTTP 状态码 | 说明 |
| --- | --- | --- |
| 入参校验失败 | 422 | 未调用下游 |
| 查无订单或业务冲突 | 404 或 409 | 查询 404、冲突 409 沿链路保留 |
| 直接访问 PostgreSQL 或 Redis 失败 | 503 或 504 | 不可用为 `dependency_unavailable`，超时为 `dependency_timeout` |
| 到下游的 HTTP 连接失败 | 503 | `downstream_unavailable` |
| 本跳 HTTP 超时或下游返回 504 | 504 | `downstream_timeout` |
| 其他下游错误，包括下游 503 | 502 | `downstream_error` |
| 下游成功响应无法解析或回执不匹配 | 502 | `invalid_response` |

## 按请求标识定位故障

每次 HTTP 请求使用独立的 `X-Request-ID`，用于关联各跳日志。可传 1 至 128 个英文字母、数字或 `._:-` 字符。缺失或无效时生成 UUID。各服务向下转发并在响应头回传。重试时可改变请求标识，同时保持幂等键不变。

每次请求结束都输出 JSON 日志。按 `request_id` 对照 `timestamp`（UTC）、`service`、`method`、`path`、`status_code` 和 `duration_ms`。上游耗时已包含等待下游的时间。通过 `downstream` 和 `downstream_status` 追踪 HTTP 调用，再看 `dependency` 和 `error_code` 识别依赖故障。用 `order_id` 关联同一订单的不同尝试，避免将幂等键写入日志。

启用追踪后，同一调用链各跳的业务日志共享 `trace_id`，每跳的 `span_id` 对应本服务接收请求的 SERVER Span。用 `request_id` 筛选日志，用 `trace_id` [查询 Tempo](#分布式追踪)。两个追踪标识都不作为 Prometheus 标签。

以下是本机 Compose 实测中的三次独立停机。客户端都收到了 504，但沿请求标识找到的最后一跳不同。其他环境也可能立即报告连接失败，此时按上表解读 503 和 502。

| 停止的服务 | 最后收到该请求的应用 | 该应用记录的错误 | 对订单的影响 |
| --- | --- | --- | --- |
| PostgreSQL | Order | `dependency_timeout`，依赖为 `postgresql` | 本次未写入订单，未调用 Payment |
| Redis | Payment | `dependency_timeout`，依赖为 `redis` | 原订单保留 `pending` |
| Payment | Order | `downstream_timeout`，下游为 `payment` | 原订单保留 `pending` |

### Redis 或 Payment 停止时恢复同一订单

以下示例先停止 Redis。要单独测试 Payment，可在完成一轮恢复后将 `$target` 换成 `'payment'`，从生成新键开始重复执行。**请使用新幂等键**，以免命中已支付订单而跳过故障点。

```powershell
$target = 'redis'
$key = [guid]::NewGuid().ToString()
$trace = [guid]::NewGuid().ToString()
docker compose --env-file lab/.env -f lab/compose.yaml stop $target
Invoke-RestMethod -Uri "$gateway/health"
$reply = $checkout.Body | curl.exe -sS -i -H 'Content-Type: application/json' -H "Idempotency-Key: $key" `
    -H "X-Request-ID: down-$trace" --data-binary '@-' "$gateway/checkout"
$reply
docker compose --env-file lab/.env -f lab/compose.yaml logs --no-log-prefix gateway order payment |
    Select-String -SimpleMatch "down-$trace"
```

- Redis 不可用时，Payment 可能记录 `dependency_unavailable` 并返回 503，Order 和 Gateway 返回 502。若依赖超时，504 沿链路传递。
- Payment 停止时，Order 连接失败会返回 503，Gateway 将其映射为 502。若连接超时，两者都返回 504。只看 Gateway 的响应无法区分这些原因。

从响应头取出订单号，查单确认 `pending`。若网关未收到 Order 响应，可能缺少该响应头。恢复后仍按原键和原参数重试，核对返回的订单号和 `paid` 状态。

```powershell
$pendingId = ($reply -match '^X-Order-ID:') -replace '^X-Order-ID:\s*', ''
if ($pendingId) { Invoke-RestMethod -Uri "$gateway/orders/$pendingId" }

docker compose --env-file lab/.env -f lab/compose.yaml up -d --wait $target
$retry = $checkout.Clone()
$retry.Headers = @{ 'Idempotency-Key' = $key; 'X-Request-ID' = "retry-$trace" }
$recovered = Invoke-RestMethod @retry
Invoke-RestMethod -Uri "$gateway/orders/$($recovered.order_id)"
```

### PostgreSQL 停止时查询已有订单

使用最初成功的订单，排除新订单创建和支付的影响。数据库停机期间，Order 直接访问 PostgreSQL 失败，Gateway 应返回 502 或 504。恢复后应能查询到原支付号。

```powershell
$probe = [guid]::NewGuid().ToString()
docker compose --env-file lab/.env -f lab/compose.yaml stop postgres
curl.exe -sS -i -H "X-Request-ID: db-$probe" "$gateway/orders/$($order.order_id)"
docker compose --env-file lab/.env -f lab/compose.yaml logs --no-log-prefix gateway order |
    Select-String -SimpleMatch "db-$probe"
docker compose --env-file lab/.env -f lab/compose.yaml up -d --wait postgres
Invoke-RestMethod -Uri "$gateway/orders/$($order.order_id)"
```

### 停止和重新启动

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml down
```

上述命令移除容器和网络，保留 `pgdata`、`promdata` 和 `tempodata`。不要加 `-v`，它会删除实验订单、监控历史和追踪数据。要验证持久化，在同一窗口重新启动并查原订单。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml up -d --wait
Invoke-RestMethod -Uri "$gateway/orders/$($order.order_id)"
docker compose --env-file lab/.env -f lab/compose.yaml down
```

## 分布式追踪

按 [README](../README.md#微服务实验环境) 启动后，Compose 默认开启追踪。要关闭应用埋点，设置 `$env:LAB_TRACING_ENABLED = 'false'` 并重新执行启动命令。恢复时改为 `'true'` 后再次启动。直接运行 Python 服务时，未设置开关则关闭追踪。

一次请求及其子调用组成一条 Trace，每个 Span 记录其中一次操作。OTLP（OpenTelemetry 协议）接收端口只在 Compose 内部使用。[追踪数据流](ARCHITECTURE.md#追踪数据流)分两跳。

1. 各服务的 [OpenTelemetry SDK](../lab/services/tracing.py) 默认全量采样。`BatchSpanProcessor` 最多缓存 2048 条 Span，每秒或满 256 条时在后台导出，退出时刷新队列。Compose 将 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` 设为 `http://otel-collector:4318/v1/traces`。
2. Collector 每秒或满 256 条触发转发，单批上限 512 条，发送队列容量为 128 批。Tempo 不可用时，单批重试时间上限为 30 秒。队列满或重试耗尽时可能丢失追踪数据，业务请求无需等待导出。

### 读懂一次结账

应用从 W3C `traceparent` 请求头提取父上下文。收到业务请求时创建 SERVER Span，访问下游时创建 CLIENT Span，并在出站 HTTP 请求中注入当前 CLIENT 的上下文。以一次成功的新订单为例，预期调用树包含 8 个 Span。

```text
gateway  SERVER  POST /checkout
└─ gateway  CLIENT  POST /orders
   └─ order    SERVER  POST /orders
      ├─ order    CLIENT  postgresql create_or_get
      ├─ order    CLIENT  POST /payments
      │  └─ payment  SERVER  POST /payments
      │     └─ payment  CLIENT  redis SET
      └─ order    CLIENT  postgresql finish
```

存储 Span 按一次存储方法调用计数，`postgresql create_or_get` 可能包含多条 SQL，`redis SET` 对应原子写入或取回回执。重放已支付订单时，Order 只执行 `create_or_get`。查单时使用 `GET /orders/{order_id}` 模板，Order 只执行 `postgresql get`。这两条路径都不会访问 Payment 或 Redis。健康检查、指标抓取和未匹配路径不产生业务 Span。

HTTP Span 记录方法、路由模板和响应状态，出站调用还记录目标服务。存储 Span 记录 `db.system.name` 和 `db.operation.name`。失败时用 `error.type` 区分本地依赖异常和上游传播错误。追踪数据不包含请求正文、幂等键、数据库凭据、SQL 参数、Redis 键值或原始异常文本。

### 从日志查询 Tempo

在运行了结账请求的 PowerShell 窗口中定义以下函数。它使用日志中的 32 位十六进制 `trace_id` 请求 `GET /api/traces/{trace_id}`，将返回的 Base64 Span 标识转换为十六进制，便于与日志对照。使用自定义端口时，确保当前窗口的 `LAB_TEMPO_PORT` 与启动值一致。

```powershell
function ConvertTo-LabSpanId([string]$Value) {
    if (-not $Value -or $Value -match '^[0-9a-f]{16}$') { return $Value }
    $bytes = [Convert]::FromBase64String($Value)
    return [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
}

function Get-LabTrace([string]$TraceId) {
    if ($TraceId -notmatch '^[0-9a-f]{32}$') { throw '请输入日志中的 trace_id' }
    $port = if ($env:LAB_TEMPO_PORT) { $env:LAB_TEMPO_PORT } else { '3200' }
    $uri = "http://127.0.0.1:$port/api/traces/$TraceId"
    $trace = Invoke-RestMethod -Uri $uri -Headers @{ Accept = 'application/json' }
    foreach ($batch in $trace.batches) {
        $service = $batch.resource.attributes | Where-Object key -eq 'service.name'
        foreach ($span in $batch.scopeSpans.spans) {
            $attrs = @{}
            foreach ($attr in $span.attributes) { $attrs[$attr.key] = $attr.value }
            [pscustomobject]@{
                Service = $service.value.stringValue
                Kind = $span.kind -replace '^SPAN_KIND_', ''
                Span = $span.name
                Id = ConvertTo-LabSpanId $span.spanId
                Parent = ConvertTo-LabSpanId $span.parentSpanId
                HTTP = $attrs['http.response.status_code'].intValue
                Error = $attrs['error.type'].stringValue
                Ms = [math]::Round(([long]$span.endTimeUnixNano - [long]$span.startTimeUnixNano) / 1e6, 2)
            }
        }
    }
}
```

从 Gateway 结账日志中选择一条请求。若使用下文的独立项目，给 `docker compose` 加上 `-p $project`。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml logs --no-color --no-log-prefix --tail 100 gateway |
    Select-String -SimpleMatch '"/checkout"'
$traceId = Read-Host '输入选中请求的 trace_id'
Get-LabTrace $traceId | Format-Table -AutoSize -Wrap
```

按 `Parent` 与 `Id` 配对，每条业务日志的 `span_id` 应与对应服务的 SERVER 标识一致。查单时，Gateway 的入站和出站节点都叫 `GET /orders/{order_id}`，可通过 `Kind` 区分 SERVER 和 CLIENT。`Ms` 为该操作的起止时间差，父节点耗时已包含等待子调用的时间。

新请求可能暂时返回 404 或缺少部分 Span，等待几秒后用同一 `trace_id` 重查。持续缺失时检查开关及 Collector、Tempo 的运行状态，单凭缺失的 Span 无法判断该操作是否执行。

## Prometheus 监控

准备好 [README](../README.md#微服务实验环境) 中的 `lab/.env` 后，从仓库根目录启动整个实验环境并检查配置。若已启动，直接执行第二行。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml up --build -d --wait
docker compose --env-file lab/.env -f lab/compose.yaml exec -T prometheus promtool check config /etc/prometheus/prometheus.yml
```

[抓取配置](../lab/observability/prometheus/prometheus.yml)每 5 秒通过 Compose 服务名访问 `gateway:8000/metrics`、`order:8000/metrics` 和 `payment:8000/metrics`。打开[抓取目标](http://127.0.0.1:9090/targets)查看最近一次抓取和错误，在[查询页](http://127.0.0.1:9090/query)逐条运行下文的 PromQL。自定义宿主机端口后，相应替换两个链接的端口。

```promql
up{job="microsre"}
```

先确认三个 `instance` 的 `up` 值均为 1。`up` 由 Prometheus 生成，只表示上次抓取成功与否。即使 Redis 停机，只要三个应用的 `/metrics` 仍能正常响应，三条序列就应保持为 1。若某个目标为 0 或缺失，先排查抓取，避免把缺少错误样本解读为业务正常。

### 指标定义

[公共中间件](../lab/services/common.py)复用请求日志的计时，每个应用用独立的 [CollectorRegistry](../lab/services/metrics.py) 通过 `GET /metrics` 导出以下指标。

| 指标 | 类型 | 应用标签 | 含义 |
| --- | --- | --- | --- |
| `microsre_http_requests_total` | Counter | `service`、`method`、`route`、`status_code` | 每跳按状态码累计完成的业务请求，含校验失败、业务错误与未处理异常 |
| `microsre_http_request_duration_seconds` | Histogram | `service`、`method`、`route` | 从进入中间件到获得响应或抛出异常的秒数，包含本跳等待下游的时间 |
| `microsre_http_requests_in_progress` | Gauge | `service` | 抓取瞬间正在处理的业务请求数，短请求可能落在两次抓取之间 |
| `microsre_dependency_errors_total` | Counter | `service`、`dependency`、`error_code` | Order 直接捕获的 PostgreSQL 异常，或 Payment 直接捕获的 Redis 异常，按超时和不可用区分 |

`route` 使用 `/orders/{order_id}` 等模板。请求标识、订单号、幂等键、原始 URL 和异常文本均不进入标签。健康检查、抓取、接口文档和未匹配路径不计入业务流量。依赖错误只在捕获 `DependencyError` 时计数。例如，Order 成功落库后收到 Payment 的 504，尽管 Order 日志有 `dependency="postgresql"`，此时也不会增加 PostgreSQL 错误数。

### 近 30 秒的 PromQL

用[持续流量演练](#持续流量下停止和恢复-redis)产生请求。每次切换状态后至少等 45 秒，让在途请求完成并覆盖一个稳定的 30 秒窗口。`rate` 至少需要同一序列的两次采样，会处理计数器重置并向窗口边界外推。新状态码或错误类别的首次计数可能发生在首次采样之前，错误率补零时仍需结合原始计数和日志核对。

**每个接口的 QPS** 为每秒完成的请求数。对照客户端时只看 `service="gateway"`，跨服务求和会把同一笔结账重复计入。已采集的接口停止接收请求后速率降为 0，未出现过的接口可能没有序列。

```promql
sum by (service, method, route) (rate(microsre_http_requests_total[30s]))
```

**各接口 5xx 错误率（%）**。有请求但从未产生 5xx 时，用同组请求速率乘 0 补齐分子。分母的 `> 0` 保留正值、过滤零值，无流量时不显示百分比。查单还要对照客户端成功数或 200 状态码，避免漏掉 4xx。

```promql
100 * (
  sum by (service, method, route) (rate(microsre_http_requests_total{status_code=~"5.."}[30s]))
  or
  0 * sum by (service, method, route) (rate(microsre_http_requests_total[30s]))
) / (sum by (service, method, route) (rate(microsre_http_requests_total[30s])) > 0)
```

**平均延迟（秒）**。用直方图总耗时的增速除以请求数增速，包含失败请求。平均值和下方分位数都只显示有流量的接口。

```promql
sum by (service, method, route) (rate(microsre_http_request_duration_seconds_sum[30s]))
/
(sum by (service, method, route) (rate(microsre_http_request_duration_seconds_count[30s])) > 0)
```

**P95 与 P99 延迟（秒）**。`le` 表示累计桶的上界，聚合时要保留。有限桶覆盖 1 毫秒至 10 秒，含依赖和 HTTP 超时附近的 1、2、3、5 秒，另有 `+Inf` 桶。`histogram_quantile` 在桶内插值，分位数落在 `+Inf` 桶时只会返回最大有限上界 10 秒。

```promql
histogram_quantile(0.95,
  sum by (service, method, route, le) (rate(microsre_http_request_duration_seconds_bucket[30s]))
)
and (sum by (service, method, route) (rate(microsre_http_request_duration_seconds_count[30s])) > 0)
```

```promql
histogram_quantile(0.99,
  sum by (service, method, route, le) (rate(microsre_http_request_duration_seconds_bucket[30s]))
)
and (sum by (service, method, route) (rate(microsre_http_request_duration_seconds_count[30s])) > 0)
```

**在途请求数**。Gauge 直接读取最近一次抓取值。

```promql
microsre_http_requests_in_progress{job="microsre"}
```

**Payment 访问 Redis 的错误频率（次/秒）**。合计 `dependency_timeout` 和 `dependency_unavailable`。只在 Payment 有请求时展示，没有错误序列时补 0。要检查 PostgreSQL，把两处 `payment` 改为 `order`，`redis` 改为 `postgresql`。

```promql
(
  sum(rate(microsre_dependency_errors_total{service="payment", dependency="redis"}[30s]))
  or vector(0)
)
and (sum(rate(microsre_http_requests_total{service="payment"}[30s])) > 0)
```

### 对照客户端与服务端

流量工具按 10 秒窗口统计本次运行实际完结的请求，耗时包含网络往返和回执校验，连接失败、客户端超时、取消和无效回执也算失败。服务端按每一跳实际处理的请求统计所有客户端的流量，HTTP 200 即使未通过客户端校验也仍计为 200。客户端可能在服务返回前超时，连接失败的请求也可能根本没到 Gateway。

比较时注意窗口、单位和算法。客户端按毫秒计算样本的最近秩，Prometheus 根据周期抓取的累计桶估算近 30 秒的分位数，单位为秒。两者适合对照趋势，无法逐条对应。排查单笔请求时用 `X-Request-ID` [关联日志](#按请求标识定位故障)。

## 本机流量工具

在仓库根目录用 Python 3.11+ 运行[流量工具](../lab/traffic/)，无需增加容器或修改服务。工具只依赖标准库和 HTTPX，已安装 Agent 或实验依赖的本机环境可直接使用。若只构建了 Docker 镜像，本机可先用 `python -m pip install -r lab/requirements.txt` 安装实验依赖。

工具只访问 `http://127.0.0.1:<端口>`，不读取 `.env`、不使用环境代理、不跟随重定向。确认端口属于实验 Gateway。**每次结账都会尝试写入真实的实验订单**，持续运行会增加数据库与日志占用。

```powershell
python -m lab.traffic --help
python -m lab.traffic --port 18080 --rps 5 --duration 60 --concurrency 16 --timeout 10 --query-ratio 0.2 --seed 42
```

第二条命令使用全部默认参数，等同于 `python -m lab.traffic`。修改 Compose 的 `LAB_GATEWAY_PORT` 后，运行工具时也要显式修改 `--port`。参数无效时工具以退出码 2 结束，不会发起请求。

| 参数 | 默认值 | 作用与范围 |
| --- | ---: | --- |
| `--rps` | 5 | 两个接口合计每秒计划发出的请求数，正有限数 |
| `--duration` | 60 | 调度时长，单位秒。非负有限数，可用小数，0 表示持续运行 |
| `--concurrency` | 16 | 最大在途请求数，正整数 |
| `--timeout` | 10 | 单个请求的超时时间，单位秒，正有限数 |
| `--port` | 18080 | Gateway 的本机端口，整数 1 到 65535 |
| `--query-ratio` | 0.2 | 从已有订单中查单的概率，范围 0 到 1，包含两端 |
| `--seed` | 42 | 整数种子，用于复现请求类型选择和金额的随机序列。运行标识、幂等键、服务响应与耗时独立于种子 |

每次结账使用新的 `Idempotency-Key`，向 `POST /checkout` 提交 1 至 100000 分的随机金额，币种为 `CNY`。只有收到 HTTP 200 且[回执校验](../lab/traffic/workload.py)通过才加入订单池。查单从本次运行最近 1024 笔成功订单中随机选择，访问 `GET /orders/{order_id}`，核对订单号、支付号、金额、币种和状态。订单池为空时改为结账，因此 `--query-ratio 1` 也可能写入订单。

### 如何读统计

[统计模块](../lab/traffic/stats.py)分开报告结账和查单。每 10 秒输出一个窗口，结束时汇总全程。请求按完成时间归入窗口，恢复后第一个窗口仍可能包含故障期发出的请求。

- **实际 RPS** 等于该接口的完结请求数除以实际经过的秒数。[调度器](../lab/traffic/runner.py)在并发已满时跳过调度机会，调度延迟时也不集中补发。`并发跳过` 不算请求失败。稳定运行时，若目标 RPS 乘以平均耗时（秒）超过并发上限，就很难维持目标速率。
- **成功率**等于成功数除以完结数。失败分为 HTTP 错误、超时、连接错误、无效响应和取消，每次失败只计一类。状态码另计。收到 504 算 HTTP 错误，客户端先超时则没有状态码。收到 200 但回执不符仍算失败。
- **平均耗时**以毫秒计，包含全部完结请求，异常与取消也计时。
- **P95 和 P99** 使用最近秩法。将耗时从小到大排列，取样本数乘以相应百分比后向上取整的位置。每个接口在每个窗口和全程各保留最多 4096 条耗时，超过后用蓄水池抽样，让每条记录等概率入样，此时分位数为估算值。

单次请求失败后不重试，后续请求按计划继续。调度时长到期后停止发新请求，等待在途请求结束。总耗时包含这段收尾时间。按一次 `Ctrl+C` 会取消在途请求并汇总，以退出码 130 结束。客户端取消不能撤销已经提交的订单。

### 持续流量下停止和恢复 Redis

在仓库根目录打开两个新的 PowerShell 窗口。沿用 [README](../README.md#微服务实验环境) 创建的 `lab/.env`。在窗口 A 先复制运行[查询函数](#从日志查询-tempo)的定义，再启动独立的 Compose 项目。若端口已被占用，请改用空闲端口，并同步修改窗口 B 的网关端口或浏览器中的监控地址。

```powershell
$project = 'microsre-traffic-' + [guid]::NewGuid().ToString('N')
$env:LAB_GATEWAY_PORT = '18082'
$env:LAB_PROMETHEUS_PORT = '19090'
$env:LAB_TEMPO_PORT = '13200'
$env:LAB_TRACING_ENABLED = 'true'
docker compose --env-file lab/.env -f lab/compose.yaml -p $project up --build -d --wait
docker compose --env-file lab/.env -f lab/compose.yaml -p $project exec -T prometheus promtool check config /etc/prometheus/prometheus.yml
Invoke-RestMethod -Uri "http://127.0.0.1:$env:LAB_TEMPO_PORT/ready"
```

如果 `/ready` 在启动时暂时返回 503，稍等几秒再执行最后一行。确认 Tempo 就绪且[本次实验的抓取目标页](http://127.0.0.1:19090/targets)显示三个目标都已成功抓取后，在窗口 B 发出持续流量，全程保持运行。

```powershell
python -m lab.traffic --port 18082 --duration 0 --rps 5 --query-ratio 0.2
```

正常运行至少 45 秒，确认结账和查单都有成功记录。在[本次实验的查询页](http://127.0.0.1:19090/query)执行[上述 PromQL](#近-30-秒的-promql)，记录基线。在窗口 A 取最近一笔流量工具发起的结账，按日志中的 `trace_id` 查询 Tempo，核对正常调用树。

```powershell
function Show-LabCheckoutTrace {
    $line = docker compose --env-file lab/.env -f lab/compose.yaml -p $project logs --no-color --no-log-prefix --tail 100 gateway |
        Where-Object { $_ -match '^\s*\{' -and $_.Contains('"/checkout"') -and $_.Contains('"traffic-') } |
        Select-Object -Last 1
    if (-not $line) { throw '未发现结账日志，请检查窗口 B 的流量' }
    $entry = $line | ConvertFrom-Json
    $entry | Format-List request_id, trace_id, span_id, status_code
    Start-Sleep -Seconds 5
    Get-LabTrace $entry.trace_id | Format-Table -AutoSize -Wrap
}
Show-LabCheckoutTrace
```

停止 Redis，等待 45 秒后重复查询指标和调用链。`redis SET` 的 `Error` 应显示 `dependency_timeout` 或 `dependency_unavailable`。沿 `Parent` 向上查看错误传播。例如，Redis 超时时，Payment 返回 504，Order 和 Gateway 的 SERVER Span 标记 `downstream_timeout`。支付结果未知时不会执行 `postgresql finish`。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project stop redis
Start-Sleep -Seconds 45
Show-LabCheckoutTrace
```

每个请求使用 `X-Request-ID: traffic-<run_id>-<序号>`，其中 `run_id` 见窗口 B 的启动输出。复制上一步失败结账的完整 `request_id`，在窗口 A 核对三跳的日志和 Span。恢复 Redis 后选择一笔新结账，确认 `redis SET` 成功且 `postgresql finish` 重新出现。

```powershell
$requestId = Read-Host '输入失败结账的完整 request_id'
docker compose --env-file lab/.env -f lab/compose.yaml -p $project logs --no-log-prefix gateway order payment |
    Select-String -SimpleMatch ('"' + $requestId + '"')
docker compose --env-file lab/.env -f lab/compose.yaml -p $project up -d --wait redis
Start-Sleep -Seconds 45
Show-LabCheckoutTrace
```

恢复后再次查询。以下是三个稳定窗口的预期变化，先确认两个接口的 QPS 都大于 0，再比较错误率。

| 观察项 | 正常运行 | Redis 停机 | Redis 恢复 |
| --- | --- | --- | --- |
| Gateway `POST /checkout` 的 5xx 错误率 | 0% | 上升，持续故障时可达 100% | 回落至 0% |
| Payment 的 Redis 依赖错误频率 | 0 | 上升 | 回落至 0 |
| Gateway `GET /orders/{order_id}` | 查单成功 | 已有订单仍可查 | 查单成功 |
| 三个应用的 `up` | 均为 1 | 均为 1 | 均为 1 |

查单只读 PostgreSQL。对照 Payment 的 `dependency`、`error_code` 和 Gateway 的 502 或 504，按[错误映射](#连接超时与错误映射)判断结账失败的来源。停机期间留下的 `pending` 订单不会自动重试。

### 验证 Collector 停机

沿用上一步的独立项目，保持流量运行。窗口 A 仅停止 Collector，等待一个稳定窗口。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project stop otel-collector
Start-Sleep -Seconds 45
```

确认窗口 B 中结账和查单都在成功完成。在本次实验的 Prometheus 查询页核对三个 `up` 均为 1、两个 Gateway 接口的 QPS 大于 0 且 5xx 比例为 0%。即使此时业务日志仍带有追踪标识，Tempo 也可能缺少这些请求。恢复 Collector 后，按新请求的标识检查追踪恢复。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project start otel-collector
Start-Sleep -Seconds 10
Show-LabCheckoutTrace
```

在窗口 B 按 `Ctrl+C` 查看汇总。最后在窗口 A 关闭本次独立项目，以下命令保留其订单、监控和追踪数据卷。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project down
```

## 离线验证

按[本地测试说明](../README.md#单独验证实验服务)准备依赖，在仓库根目录运行 `python -m pytest -v lab/tests` 和 `python -m mypy lab`。无需 Docker 或真实凭据。

- [服务链路](../lab/tests/test_services.py)和[日志测试](../lab/tests/test_request_logs.py)在进程内调用 FastAPI 应用。
- [指标测试](../lab/tests/test_metrics.py)直接读取各应用的 `/metrics`，验证计数、耗时、在途请求、标签和独立注册表，无需启动 Prometheus。
- [追踪测试](../lab/tests/test_tracing.py)使用内存导出器核对出站 `traceparent`、父子关系、错误标记和日志关联，无需启动 Collector 或 Tempo。
- [幂等测试](../lab/tests/test_idempotency.py)覆盖并发请求、明确失败和支付成功但订单回写失败后的手动重试。
- [PostgreSQL](../lab/tests/test_postgres.py) 和 [Redis](../lab/tests/test_receipts.py) 测试替换驱动调用。容器网络、SQL 初始化和实际数据保留行为仍需用 Compose 验证。
- 只检查流量工具时，运行 `python -m pytest -v lab/tests -k traffic`。测试用虚拟时钟和模拟 HTTP 响应验证调度、故障恢复、统计和取消，避免写入实验订单。
