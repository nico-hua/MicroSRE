# 微服务实验环境设计

结账请求超时，能否再提交一次？[lab/](../lab/) 用三个 FastAPI 服务、PostgreSQL 和 Redis 演示订单落库、模拟支付与故障恢复。用[本机流量工具](#本机流量工具)产生请求，在 [Grafana](#grafana-关联查询) 中从 Prometheus 的错误率和延迟找到异常时段，再从 Loki 的错误日志进入 Tempo，定位单笔结账失败的环节。Payment 不扣款，实验无需模型。实验服务与 Agent 互不导入，Agent 可通过 [Prometheus](#prometheus-监控) 发现指标名、查询样本，用 [Loki](#从指标回查日志) 关联业务日志，再用 [Tempo](#使用工具核对调用链) 核对调用树，必要时[查询容器状态与历史事件](#核对容器状态和历史事件)。

## 启动与数据保留

先在仓库根目录按 [README](../README.md#微服务实验环境) 启动服务并结账一次。下文在同一个 PowerShell 窗口使用 `$gateway`、`$checkout` 和 `$order`，故障示例另需 `curl.exe`。暂时不要执行 `down`。

- 首次创建的 `lab/.env` 只保存实验用 `LAB_POSTGRES_PASSWORD`。保留原文件，避免同名环境变量覆盖它。不要打印该文件或包含密码的完整 Compose 配置。
- [Compose](../lab/compose.yaml) 在空的 `pgdata` 命名卷上初始化 PostgreSQL，并执行 [orders.sql](../lab/sql/orders.sql)。重启或重建容器会复用已有数据，修改 SQL 或密码文件不会自动修改现有数据库。
- Prometheus 在独立的 `promdata` 命名卷中保存抓取历史。应用进程重启会重置自身计数器，Prometheus 中的历史样本仍在。
- Tempo 使用独立的 `tempodata` 命名卷保存追踪数据，块保留期为 24 小时。过期数据由后台任务清理。
- Loki 在 `lokidata` 命名卷中保存日志，保留期为 24 小时。Compactor 在后台清理过期数据，磁盘空间不会立即释放。
- Redis 关闭快照和追加日志，数据只驻留内存。停止 Redis 会丢失所有临时回执，以下故障实验只应在本地实验环境执行。

## 服务拓扑与部署

三个应用共用 [Dockerfile](../lab/Dockerfile) 和[实验依赖](../lab/requirements.txt)，由 Uvicorn 加载各模块的 `app`，在容器内监听 8000。对外端口仅绑定宿主机 `127.0.0.1`。如有冲突，在启动 Compose 前设置对应变量，容器之间的地址保持不变。

| 本机入口 | 默认端口 | 端口变量 |
| --- | ---: | --- |
| Gateway | 18080 | `LAB_GATEWAY_PORT` |
| [Prometheus](http://127.0.0.1:9090/query) | 9090 | `LAB_PROMETHEUS_PORT` |
| [Tempo 就绪检查](http://127.0.0.1:3200/ready) | 3200 | `LAB_TEMPO_PORT` |
| [Loki 就绪检查](http://127.0.0.1:3100/ready) | 3100 | `LAB_LOKI_PORT` |
| [Grafana 概览](http://127.0.0.1:3000/d/microsre-overview/microsre-overview) | 3000 | `LAB_GRAFANA_PORT` |

| 服务 | 接口或地址 | 职责 |
| --- | --- | --- |
| [Gateway](../lab/services/gateway.py) | `POST /checkout`、`GET /orders/{order_id}` | 校验请求，转发到 `ORDER_URL=http://order:8000` |
| [Order](../lab/services/order.py) | `POST /orders`、`GET /orders/{order_id}` | 管理订单状态，向 `PAYMENT_URL=http://payment:8000` 请求支付 |
| [Payment](../lab/services/payment.py) | `POST /payments` | 生成或复用模拟支付回执 |
| PostgreSQL | `postgres:5432`，镜像 `postgres:17.12-bookworm` | 在内部网络 `orders` 为 Order 保存订单 |
| Redis | `redis:6379`，镜像 `redis:7.4-alpine` | 在内部网络 `payments` 为 Payment 缓存回执 |
| PostgreSQL Exporter | `postgres-exporter:9187`，镜像 `prometheuscommunity/postgres-exporter:v0.19.1` | 在 `orders` 连接 PostgreSQL，在内部网络 `monitoring` 接受抓取 |
| Redis Exporter | `redis-exporter:9121`，镜像 `oliver006/redis_exporter:v1.80.0` | 在 `payments` 连接 Redis，在 `monitoring` 接受抓取 |
| Prometheus | `prometheus:9090`，镜像 `prom/prometheus:v3.5.1` | 在默认网络抓取三个应用，在 `monitoring` 抓取两个 Exporter，不接入 `orders` 或 `payments` 网络 |
| [OpenTelemetry Collector](../lab/observability/otel-collector/config.yaml) | `otel-collector:4318`，镜像 `otel/opentelemetry-collector:0.137.0` | 接收 OTLP/HTTP，分别转发追踪到 Tempo、业务日志到 Loki |
| [Tempo](../lab/observability/tempo/tempo.yaml) | `tempo:4317` 接收 OTLP/gRPC，`tempo:3200` 提供查询 | 镜像 `grafana/tempo:2.9.0`，单体运行，使用本地存储 |
| [Loki](../lab/observability/loki/loki.yaml) | `loki:3100`，镜像 `grafana/loki:3.5.7` | 单体运行，通过 OTLP/HTTP 接收业务日志，支持 LogQL 查询 |
| [Grafana](../lab/observability/grafana/) | `grafana:3000`，镜像 `grafana/grafana:12.3.1` | 自动加载三个数据源和 MicroSRE Overview、MicroSRE Databases 两个仪表盘 |

应用启动时等待直接业务依赖健康，无需等待监控、日志、追踪或展示组件。运行中，应用的 `GET /health` 只检查本进程能否响应。即使支付或查单失败，Gateway 仍可返回 `{"service":"gateway","status":"ok"}`。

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

每次请求结束都输出 JSON 日志。按 `request_id` 对照 `timestamp`（UTC）、`service`、`method`、`path`、`status_code` 和 `duration_ms`。业务请求还记录与指标一致的 `route` 模板。上游耗时已包含等待下游的时间。通过 `downstream` 和 `downstream_status` 追踪 HTTP 调用，再看 `dependency` 和 `error_code` 识别依赖故障。用 `order_id` 关联同一订单的不同尝试，避免将幂等键写入日志。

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

上述命令移除容器和网络，保留 `pgdata`、`promdata`、`tempodata` 和 `lokidata`。不要加 `-v`，它会删除实验订单、监控历史、追踪和日志数据。要验证持久化，在同一窗口重新启动并查原订单。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml up -d --wait
Invoke-RestMethod -Uri "$gateway/orders/$($order.order_id)"
docker compose --env-file lab/.env -f lab/compose.yaml down
```

## 分布式追踪

按 [README](../README.md#微服务实验环境) 启动后，Compose 默认开启追踪。要关闭应用埋点，设置 `$env:LAB_TRACING_ENABLED = 'false'` 并重新执行启动命令。恢复时改为 `'true'` 后再次启动。直接运行 Python 服务时，未设置开关则关闭追踪。

一次请求及其子调用组成一条 Trace，每个 Span 记录其中一次操作。OTLP（OpenTelemetry 协议）接收端口只在 Compose 内部使用。[可观测性数据流](ARCHITECTURE.md#可观测性数据流)中的追踪导出分两跳。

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

### 使用工具核对调用链

在宿主机通过 `ToolRegistry` 直接执行[日志查询](TOOLS.md#直接验证只读工具)和[调用链查询](TOOLS.md#直接验证只读工具)，无需模型。将 `tools.toml` 的 `[loki]` 和 `[tempo]` 指向同一个项目。默认地址分别为 `http://127.0.0.1:3100` 和 `http://127.0.0.1:3200`。[独立演练项目](#启动独立演练项目)对应端口为 `13100` 和 `13200`，若要同时[查询指标](TOOLS.md#直接验证只读工具)，Prometheus 端口为 `19090`。

1. 用 [LogQL](#logql-示例) 选择目标时间段内一笔请求的日志，复制 `line.trace_id`，直接交给 `get_trace`。若没有 ID，先用 `search_traces` 搜索，例如 `{ status = error }`，再按候选 ID 取详情并反查同一时间段的日志。搜索摘要不保证全局排序。
2. 对照 `get_trace` 返回的 `trace_id` 和各跳日志。按 `line.service` 和 `line.span_id` 在 `data` 中找同服务、同标识且 `kind=SERVER` 的节点。核对 `line.route`、`line.status_code` 与节点属性 `http.route`、`http.response.status_code`。出站 CLIENT 有自己的标识，下游 SERVER 的 `parent_span_id` 应指向这个 CLIENT。
3. 对照[追踪测试](../lab/tests/test_tracing.py)和下表核对路径。结账选新订单，避免重放已支付的订单时跳过支付。查单选已持久化的订单。只使用可观测性数据，不把演练报告传给 Agent。

| 样本 | 预期的调用路径与证据 |
| --- | --- |
| 正常新结账 | Gateway → Order → Payment 三跳 SERVER 均能与日志配对。Order 的 `postgresql create_or_get` 在支付之前，Payment 执行 `redis SET`，支付成功后 Order 执行 `postgresql finish`。 |
| Redis 不可用时结账 | 核对 Payment 下的 `redis SET` 是否标记 `ERROR`，`error.type` 是否为 `dependency_unavailable` 或 `dependency_timeout`。对照 Payment 直接依赖错误与 Order、Gateway 的 `downstream_*` 传播错误。支付结果未知时不应写入终态。 |
| PostgreSQL 首次写入失败 | 对照 Order 的 `postgresql create_or_get` 和本跳依赖错误日志。正常的提前返回路径不会进入 Payment，Gateway 记录传播错误。 |
| 成功查单 | 仅 Gateway、Order 有业务日志。核对 `GET /orders/{order_id}` 和 Order 下的 `postgresql get`，查单不应触发支付或访问 Redis。 |

先检查 [`found`、`partial` 和 `truncated`](TOOLS.md#如何判断调用链是否完整)，再结合请求日志、指标和父子关系判断。不能把缺失的 Span 当成操作未发生的证据，也不能用固定节点数或单个状态码推断根因。父 Span 包含对子调用的等待时间，不能沿路径累加耗时。

## Loki 业务日志

Compose 默认开启日志导出。启动前设置 `$env:LAB_LOGS_ENABLED = 'false'` 并重新执行启动命令可单独关闭导出，恢复时改为 `'true'`。直接运行 Python 服务时默认关闭导出。该开关与 `LAB_TRACING_ENABLED` 独立，关闭追踪后仍能按 `request_id` 查日志，但新请求没有可跳转的追踪标识。

[日志模块](../lab/services/logs.py)将一条请求记录序列化一次，所有请求都写 stdout。只有命中业务路由的请求才把同一条 JSON 交给 OpenTelemetry，包括校验失败和服务异常。导出时将 5xx 标为 `ERROR`，4xx 标为 `WARN`，其余响应标为 `INFO`。`/health`、`/metrics`、文档页和未匹配请求只留在本地。日志不记录请求正文、查询串、凭据、幂等键和原始异常。

应用独立管理 `LoggerProvider`，后台队列最多容纳 2048 条日志，每秒或满 256 条触发批量导出，退出时刷新并释放资源。SDK 通过 `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` 向 `http://otel-collector:4318/v1/logs` 发送，超时为 2 秒。Collector 的 `logs` 管道通过 OTLP/HTTP 写入 `http://loki:3100/otlp/v1/logs`，发送队列上限为 128 批，单次超时 3 秒，重试窗口 30 秒。持续故障可能导致日志丢失。

### LogQL 示例

在 [Grafana Explore](http://127.0.0.1:3000/explore) 选择 **Loki** 和 **Code**，选中覆盖请求的时间段，逐条运行以下查询。Loki 仅将资源属性 `service.name` 映射为索引标签 `service_name`。先按服务缩小范围，再解析 JSON 正文。请求标识、订单号、原始路径和追踪标识均不建索引。

分别按路由模板筛选 Gateway 的结账和查单请求。

```logql
{service_name="gateway"} | json route="route" | route="/checkout"
```

```logql
{service_name="gateway"} | json route="route" | route="/orders/{order_id}"
```

从其中一条日志复制 `request_id` 或 `trace_id`，替换下面引号中的占位值。将 JSON 中的 `trace_id` 提取为 `tid`，避免和 OTLP 结构化元数据同名。

```logql
{service_name=~"gateway|order|payment"} | json rid="request_id" | rid="替换为完整请求标识"
```

```logql
{service_name=~"gateway|order|payment"} | json tid="trace_id" | tid="替换为32位追踪标识"
```

分别查 Payment 直接访问 Redis 的失败与上游服务的传播错误。

```logql
{service_name="payment"} | json dep="dependency", code="error_code" | dep="redis" | code=~"dependency_timeout|dependency_unavailable"
```

```logql
{service_name=~"gateway|order"} | json code="error_code" | code=~"downstream_.+"
```

`dependency_timeout` 表示直接依赖超时，`dependency_unavailable` 表示访问依赖失败。`downstream_timeout` 可能是本跳 HTTP 超时，也可能是下游返回了 504。沿同一请求检查 `downstream_status`、下一跳日志和存储 Span。即使 Order 日志有 `dependency="postgresql"`，若错误码是 `downstream_error`，也不能据此判断 PostgreSQL 故障。

### 从指标回查日志

可直接用 [ToolRegistry 查询示例](TOOLS.md#直接验证只读工具)验证，无需模型。在宿主机当前目录的 `tools.toml` 中启用 `[prometheus]` 和 `[loki]`，两者必须指向同一实验项目。默认分别使用 `http://127.0.0.1:9090` 和 `http://127.0.0.1:3100`，[独立演练示例](#启动独立演练项目)分别使用 `19090` 和 `13100`。

1. 先用 [`query_prometheus`](TOOLS.md#直接验证只读工具) 执行[接口 5xx 错误率和依赖错误频率查询](#近-30-秒的-promql)，从返回标签和样本找出异常服务及时间段。将该区间的 UTC 起止时间传给 `query_loki` 的 `start`、`end`，两端留出请求传播时间。
2. 用上面的结账查询选一笔成功请求，再用下式寻找同一窗口中的失败请求。若没有 5xx，先核对窗口与指标，不要把没有错误样本当作已验证故障。

   ```logql
   {service_name="gateway"} | json route="route", status="status_code" | route="/checkout" | status >= 500 | __error__=""
   ```

3. 从返回的 `data` 中选取一条记录，复制 `line.request_id`，代入上面的 `rid` 查询。若同条日志带有 `line.trace_id`，再单独执行 `tid` 查询。比较两次关联的服务、错误码和时间，确认有无截断。仅从查询结果获取标识，不把演练报告或故障目标交给 Agent。
4. 正常的新结账通常有 Gateway、Order、Payment 三跳，查单只有 Gateway、Order。Redis 不可用时检查 Payment 是否报告直接依赖错误，再核对 Order 与 Gateway 的传播错误。服务缺失、提前返回、日志丢失或已支付订单重放都可能减少跳数。需要核对实际调用时，保留 `trace_id`，用 [get_trace](#使用工具核对调用链) 或在 [Grafana](#grafana-关联查询) 中查看 Tempo。
5. 要对照错误日志数量，运行下式并设置 `step_seconds=30`。每个聚合点统计该服务前 30 秒的 5xx 日志条数。一笔失败可能在多跳各记一条，跨服务相加会重复计算业务请求。

```logql
sum by (service_name) (count_over_time({service_name=~"gateway|order|payment"} | json status="status_code" | status >= 500 | __error__="" [30s]))
```

## Grafana 关联查询

打开 [MicroSRE Overview](http://127.0.0.1:3000/d/microsre-overview/microsre-overview)。本机实验允许匿名查看，请勿对外转发端口。Grafana 启动时从 [Provisioning](../lab/observability/grafana/provisioning/) 加载数据源和[仪表盘](../lab/observability/grafana/dashboards/microsre-overview.json)。数据源 UID 分别为 `prometheus`、`loki` 和 `tempo`，均通过 Compose 内部地址查询。

1. **从指标定位时段**。仪表盘默认显示最近 15 分钟，每 10 秒刷新。在「服务」选择 `gateway`，先看抓取状态与各接口 QPS，再对照 HTTP 5xx 错误率和 P95 延迟。切回全部服务检查 PostgreSQL 与 Redis 的错误频率。速率使用 [30 秒窗口](#近-30-秒的-promql)，没有流量时错误率和分位数留空。
2. **从日志进入调用链**。在异常时段展开「最近业务错误日志」中的一条记录，点击 `TraceID` 的「查看调用链」。该面板最多显示最近 100 条 4xx 和 5xx。需要查看成功请求时用上面的 [LogQL](#logql-示例)。Loki 的 Derived Fields 从 JSON 提取 `trace_id`，在 Tempo 打开同一条 Trace。
3. **从调用链回查日志**。在 Tempo 展开 Payment 的 SERVER Span，点击关联日志入口。Trace to Logs 把 `service.name` 映射为 `service_name`，按该服务和同一 `trace_id` 查询 Loki，查询窗口在 Span 两端各扩展 5 秒。核对 JSON 中的 `span_id` 与本跳 SERVER 一致。CLIENT Span 也能查本服务的请求日志，因此链接不按 CLIENT 的 `span_id` 过滤。

若看不到数据，先检查 Loki 和 Tempo 的 `/ready`，确认时间范围及两个导出开关，再等几秒重查。业务成功且没有 4xx 或 5xx 时，错误日志面板为空是预期行为。

## Prometheus 监控

准备好 [README](../README.md#微服务实验环境) 中的 `lab/.env` 后，从仓库根目录启动整个实验环境并检查配置。若已启动，直接执行第二行。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml up --build -d --wait
docker compose --env-file lab/.env -f lab/compose.yaml exec -T prometheus promtool check config /etc/prometheus/prometheus.yml
```

[抓取配置](../lab/observability/prometheus/prometheus.yml)每 5 秒访问五个目标的 `/metrics`，超时 4 秒。`microsre` 抓取 `gateway:8000`、`order:8000` 和 `payment:8000`，另两个 Job 分别抓取[数据库 Exporter](#数据库监控)。打开[抓取目标](http://127.0.0.1:9090/targets)查看最近一次抓取和错误，在[查询页](http://127.0.0.1:9090/query)逐条运行下文的 PromQL。自定义宿主机端口后，相应替换两个链接的端口。

```promql
up{job="microsre"}
```

先确认三个 `instance` 的 `up` 值均为 1。`up` 由 Prometheus 生成，只表示上次抓取成功与否。即使 Redis 停机，只要三个应用的 `/metrics` 仍能正常响应，三条序列就应保持为 1。若某个目标为 0 或缺失，先排查抓取，避免把缺少错误样本解读为业务正常。

也可在宿主机通过 `ToolRegistry` 查询，无需模型。在 Agent 当前工作目录的 `tools.toml` 中，将 `[prometheus]` 下的 `enabled` 设为 `true`，`url` 填写 `http://127.0.0.1:9090` 或[独立演练示例](#启动独立演练项目)的 `http://127.0.0.1:19090`。`LAB_PROMETHEUS_PORT` 只控制 Compose 端口映射。

1. 用 [`list_metrics`](TOOLS.md#直接验证只读工具) 发现 `microsre_` 开头的指标。用 [`query_prometheus`](TOOLS.md#直接验证只读工具) 查询上面的 `up`，再将下文的任一表达式填入 `query`。
2. 有持续流量时，设置 `window_minutes=5`、`step_seconds=15`，对照各接口 QPS、5xx 错误率、P95 延迟与依赖错误频率。每隔 15 秒计算一次，`rate(...[30s])` 在每个计算点独立回看 30 秒。
3. 复查历史事件时，在 Grafana 选定包含异常前后的时段，用带时区的 `start`、`end` 替代 `window_minutes`。对照相同时段、步长和标签，检查 `truncated` 及样本缺口。只向工具传入时间和表达式，不提供故障目标或演练报告。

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

**Payment 访问 Redis 的错误频率（次/秒）**。合计 `dependency_timeout` 和 `dependency_unavailable`。只在 Payment 有请求时展示，没有错误序列时补 0。

```promql
(
  sum(rate(microsre_dependency_errors_total{service="payment", dependency="redis"}[30s]))
  or vector(0)
)
and (sum(rate(microsre_http_requests_total{service="payment"}[30s])) > 0)
```

**Order 访问 PostgreSQL 的错误频率（次/秒）**。同样只在 Order 有请求时展示。结账和查单都要访问订单库，判断影响范围时请分别核对两个接口的错误率。

```promql
(
  sum(rate(microsre_dependency_errors_total{service="order", dependency="postgresql"}[30s]))
  or vector(0)
)
and (sum(rate(microsre_http_requests_total{service="order"}[30s])) > 0)
```

### 对照客户端与服务端

流量工具按 10 秒窗口统计本次运行实际完结的请求，耗时包含网络往返和回执校验，连接失败、客户端超时、取消和无效回执也算失败。服务端按每一跳实际处理的请求统计所有客户端的流量，HTTP 200 即使未通过客户端校验也仍计为 200。客户端可能在服务返回前超时，连接失败的请求也可能根本没到 Gateway。

比较时注意窗口、单位和算法。客户端按毫秒计算样本的最近秩，Prometheus 根据周期抓取的累计桶估算近 30 秒的分位数，单位为秒。两者适合对照趋势，无法逐条对应。排查单笔请求时用 `X-Request-ID` [关联日志](#按请求标识定位故障)。

## 数据库监控

### 初始化与旧卷升级

使用 [Docker Compose 2.30.0](https://github.com/docker/compose/releases/tag/v2.30.0) 或更高版本。从旧版升级时，沿用原项目名、`pgdata` 和 `lab/.env`。下列命令针对默认项目，原来使用 `-p` 的项目要在每条命令中指定相同的项目名。更新会重建 PostgreSQL 容器，请在没有演练时进行。无需清空卷、重新建表或重写密码。

```powershell
docker compose version
docker compose --env-file lab/.env -f lab/compose.yaml config --quiet
docker compose --env-file lab/.env -f lab/compose.yaml up --build -d --wait
docker compose --env-file lab/.env -f lab/compose.yaml exec -T prometheus promtool check config /etc/prometheus/prometheus.yml
```

- [初始化脚本](../lab/observability/postgres/init-monitor.sh)通过 PostgreSQL 的 [`post_start`](https://docs.docker.com/reference/compose-file/services/#post_start) 运行。它等待正式实例接受 TCP 连接，在容器内用本地套接字管理账号，不留下已退出的初始化容器。空卷和已有卷共用该步骤。
- `microsre_monitor` 为独立登录角色，授予 [`pg_monitor`](https://www.postgresql.org/docs/17/predefined-roles.html)，默认事务只读，不授予订单表权限。遇到来源不明的同名角色时脚本会报错并停止，先核对角色归属，不要删除旧角色。随机口令保存在独立的 `pgmonitor` 卷，由 Exporter 只读挂载。按凭据管理该卷，不要输出或提交其内容。
- 如初始化被中断，排除原因后可执行 `docker compose --env-file lab/.env -f lab/compose.yaml exec -T --user root postgres /bin/sh /opt/init-monitor.sh`，再重启 `postgres-exporter`。如仅更新了挂载的抓取配置，检查通过后执行 `docker compose --env-file lab/.env -f lab/compose.yaml restart prometheus` 使其生效。
- PostgreSQL 连接超时 1 秒、采集超时 2 秒。Redis 连接超时 1 秒。Prometheus 对每个目标独立执行 4 秒抓取超时。数据库和 Exporter 均不发布宿主机端口。采集关闭 SQL 正文、Redis 键扫描、键值和客户端明细，业务流量不经过 Exporter。

### 指标与查询

打开 [MicroSRE Databases](http://127.0.0.1:3000/d/microsre-databases/microsre-databases)，先比较两个状态，再看负载曲线。点击「业务概览」可保留时间范围回查应用错误。独立演练示例的 Grafana 端口是 `13000`，Prometheus 端口是 `19090`。

下面是本实验两个固定版本实际抓取并保留的指标。每个指标都有 `job`、`instance` 标签，表中列出额外标签。Prometheus 只写入白名单内的数据库指标及标签，排除原始错误文本（如 `redis_exporter_last_scrape_error` 的 `err`）、连接地址标签和对象明细。监控组件本身的 `up` 等抓取指标仍由 Prometheus 生成。

| 指标 | 类型 | 额外标签与含义 |
| --- | --- | --- |
| `pg_up`、`redis_up` | Gauge | 各 Exporter 连接数据库的结果 |
| `pg_settings_max_connections` | Gauge | PostgreSQL 实例级连接上限 |
| `pg_stat_database_numbackends` | Gauge | `datname`，单库连接数，含监控连接 |
| `pg_locks_count` | Gauge | `datname`、`mode`，各模式的锁数量 |
| `pg_stat_database_xact_commit`、`pg_stat_database_xact_rollback`、`pg_stat_database_deadlocks` | Counter | `datname`，累计提交、回滚、死锁 |
| `pg_stat_database_blks_hit`、`pg_stat_database_blks_read` | Counter | `datname`，共享缓冲区命中与读取块数，读取可能命中操作系统缓存 |
| `redis_connected_clients`、`redis_blocked_clients`、`redis_memory_used_bytes` | Gauge | 已连接客户端、阻塞客户端和已用内存字节数 |
| `redis_commands_processed_total`、`redis_rejected_connections_total` | Counter | 累计处理命令和拒绝连接次数 |
| `redis_keyspace_hits_total`、`redis_keyspace_misses_total`、`redis_evicted_keys_total` | Counter | 累计键命中、未命中和淘汰数 |

用 [`list_metrics`](TOOLS.md#list_metrics) 分别发现 `pg_`、`redis_` 指标，再用 [`query_prometheus`](TOOLS.md#query_prometheus) 运行以下表达式。第一次查询保留指标名和 Job，便于区分采集目标与被监控的数据库。

```promql
{job=~"postgres-exporter|redis-exporter",__name__=~"up|pg_up|redis_up"}
```

**PostgreSQL**。比较单库当前连接数和实例连接上限，按模式查看锁。下列锁查询只返回当前有锁的模式，去掉 `> 0` 可查看零值。

```promql
pg_stat_database_numbackends{datname="microsre"} or pg_settings_max_connections
```

```promql
pg_locks_count{datname="microsre"} > 0
```

按单库计算每秒提交次数，可将指标换为 `pg_stat_database_xact_rollback`、`pg_stat_database_deadlocks` 或 `pg_stat_database_blks_read`。数据库自身活动也会计入，事务速率与订单 QPS 口径不同。

```promql
rate(pg_stat_database_xact_commit{datname="microsre"}[30s])
and on (job, instance) (pg_up == 1)
```

共享缓冲区命中率以百分比展示。分母为零时不计算。

```promql
100 * rate(pg_stat_database_blks_hit{datname="microsre"}[30s])
/ ((rate(pg_stat_database_blks_hit{datname="microsre"}[30s])
  + rate(pg_stat_database_blks_read{datname="microsre"}[30s])) > 0)
and on (job, instance) (pg_up == 1)
```

**Redis**。第一条查询的各序列单位不同，按指标名单独读数。第二条计算每秒处理的命令数，包含探针与采集流量。换成 `redis_evicted_keys_total` 或 `redis_rejected_connections_total` 可查看淘汰或拒绝连接的频率。

```promql
{job="redis-exporter",__name__=~"redis_(connected_clients|blocked_clients|memory_used_bytes)"}
```

```promql
rate(redis_commands_processed_total[30s]) and on (job, instance) (redis_up == 1)
```

```promql
100 * rate(redis_keyspace_hits_total[30s])
/ ((rate(redis_keyspace_hits_total[30s]) + rate(redis_keyspace_misses_total[30s])) > 0)
and on (job, instance) (redis_up == 1)
```

`rate` 先对单条计数器求速率，可处理重启归零。用同一目标的可达性过滤速率，避免断连后仍展示窗口内的旧数据。样本不足、抓取失败或命中与未命中总量为零时保留空缺。Redis 支付回执使用写命令，不能根据键命中率判断支付成功率。

### 对照数据库与采集故障

在[独立演练项目](#启动独立演练项目)按顺序完成 [`redis-down` 和 `postgres-down`](#自动故障演练)，每次等上一轮完全恢复。对照 Grafana 中两张仪表盘的同一时间范围，保留至少 30 秒稳定窗口，另看停启时的短暂过渡。以下为本次固定镜像下的观测，其他部署的抓取或连接失败也可能表现为超时或无样本。

| 独立操作 | 对应 Exporter 的 `up` | 对应 `pg_up` 或 `redis_up` | 业务表现 |
| --- | --- | --- | --- |
| 两库正常或已恢复 | 1 | 1 | 结账、查单成功，恢复后依赖错误速率回落 |
| 停 Redis | 1 | `redis_up=0` | Payment 出现 Redis 超时，结账失败，已有订单可查 |
| 停 PostgreSQL | 1 | `pg_up=0` | Order 出现数据库超时，结账、查单均失败 |
| 只停其中一个 Exporter | 0 | 无样本 | 两库健康，结账和查单均成功 |

单独停采集器时，确保没有正在运行的演练。以下命令沿用独立项目的 `$project` 和端口，写入一笔新订单。首次验证后将 `$exporter` 改为 `postgres-exporter` 再执行。两次操作间确认五个目标及数据库可达性恢复，避免下一次演练预检失败。

```powershell
if (-not $project -or $project -eq 'microsre-lab') { throw '请先指定已启动的独立演练项目' }
$exporter = 'redis-exporter'
$dc = @('compose', '--env-file', 'lab/.env', '-f', 'lab/compose.yaml', '-p', $project)
$gateway = "http://127.0.0.1:$env:LAB_GATEWAY_PORT"
try {
    docker @dc stop $exporter
    if ($LASTEXITCODE) { throw '停止 Exporter 失败' }
    Start-Sleep -Seconds 12
    docker @dc ps postgres redis
    $paid = Invoke-RestMethod -Method Post -Uri "$gateway/checkout" -ContentType 'application/json' -Body '{"amount_cents":1256,"currency":"CNY"}'
    (Invoke-RestMethod -Uri "$gateway/orders/$($paid.order_id)").status
} finally {
    docker @dc start $exporter
}
```

可在恢复后用上面的第一条 PromQL 回看 5 分钟，步长 5 秒。只停 Exporter 时，对应的数据库可达性会出现空缺。此时核对数据库容器健康状态、停启事件与业务请求，不能据此断定数据库停机。可达性变为 0 也可能由权限或连接配置引起，需结合直接依赖错误、日志与调用链进一步核实。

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

## 启动独立演练项目

自动和手动演练都可以使用下面的独立项目。在仓库根目录打开新的 PowerShell 窗口，沿用 [README](../README.md#微服务实验环境) 创建的 `lab/.env`。若端口已被占用，请改用空闲端口，并同步修改浏览器中的地址。若已按 [README 的演练示例](../README.md#自动故障演练)启动独立项目，可沿用其 `$project` 并跳过此代码块，注意使用该项目的端口。

```powershell
$project = 'microsre-traffic-' + [guid]::NewGuid().ToString('N')
$env:LAB_GATEWAY_PORT = '18082'
$env:LAB_PROMETHEUS_PORT = '19090'
$env:LAB_TEMPO_PORT = '13200'
$env:LAB_LOKI_PORT = '13100'
$env:LAB_GRAFANA_PORT = '13000'
$env:LAB_TRACING_ENABLED = 'true'
$env:LAB_LOGS_ENABLED = 'true'
docker compose --env-file lab/.env -f lab/compose.yaml -p $project up --build -d --wait
docker compose --env-file lab/.env -f lab/compose.yaml -p $project exec -T prometheus promtool check config /etc/prometheus/prometheus.yml
Invoke-RestMethod -Uri "http://127.0.0.1:$env:LAB_TEMPO_PORT/ready"
Invoke-RestMethod -Uri "http://127.0.0.1:$env:LAB_LOKI_PORT/ready"
Invoke-RestMethod -Uri "http://127.0.0.1:$env:LAB_GRAFANA_PORT/api/health"
```

如果 `/ready` 在启动时暂时返回 503，稍等几秒再检查。确认 Tempo、Loki、Grafana 就绪且[本次实验的抓取目标页](http://127.0.0.1:19090/targets)显示五个目标均为 `UP`，再核对 `pg_up`、`redis_up` 均为 1。选择下面的自动演练或[手动演练](#持续流量下停止和恢复-redis)，不要在同一项目中同时运行两种演练。

### 核对容器状态和历史事件

下面用独立项目的 Redis 演示。启停只在实验侧进行，Agent 不调用演练程序，不读取演练报告。**停止 Redis 会丢失临时支付回执。** 先确认 `$project` 指向本次新建的独立项目。

在启动项目的窗口 A 中运行以下命令，复制输出的项目名，填入当前目录 `tools.toml` 的 [Docker 配置](TOOLS.md#直接验证只读工具)中，保持 `enabled = true`。若同时查询指标、日志和调用链，请核对三个端口均属于同一项目。

```powershell
Write-Output $project
```

沿用[持续流量下停止和恢复 Redis](#持续流量下停止和恢复-redis)的启停步骤。另开窗口，在同一目录按下表时机分别运行[只读查询示例](TOOLS.md#直接验证只读工具)。示例只执行两个 Docker 工具，无需调用模型。

| 查询时机 | 核对容器证据 | 对照业务证据 |
| --- | --- | --- |
| 停止前 | 记下 `project`、`container_id` 和 `observed_at`，确认 Redis 正在运行且探针通过 | 新结账、查单均成功 |
| 停止后、恢复前 | 同一实例仍可查到，状态变为 `exited`。检查 `finished_at` 和 `die`、`stop` 等事件 | Payment 出现 Redis 依赖错误，Redis 操作 Span 报错，已有订单仍可查 |
| 启动并通过健康检查后 | 确认当前状态恢复。回查覆盖停机前到恢复后的窗口，按时间核对停止、启动和健康状态变化 | 新结账恢复成功，Payment 依赖错误频率回落 |

事件窗口要覆盖**两次切换**，只查恢复后的稳定窗口可能看不到停机记录。示例回看最近 10 分钟，演练较长时可改用带时区的绝对起止时间，每次最多 60 分钟。对照实例标识，容器重建时新旧 ID 会不同。若 `truncated=true`，缩小窗口或增大条数限制再查。Docker 的事件历史有限，事件为空、`restart_count=0` 或当前探针通过都不能排除历史故障。业务恢复需用新的请求验证。

## 自动故障演练

如需把一次演练用于多数据源调查，请参照[联合诊断验收](VALIDATION.md)划分 UTC 时间窗口。实验侧与只读调查分开运行，避免把故障目标或演练报告交给模型。

[演练程序](../lab/scenarios/)在宿主机上自动生成混合流量，向[已启动的独立项目](#启动独立演练项目)注入一次故障并恢复。使用 Python 3.11+、HTTPX 和本机 Docker Compose，无需额外容器。**演练会写入实验订单，停止 Redis 会丢失该项目的全部临时支付回执。**

| 场景 | 停止的服务 | 故障期预期业务表现 | 在 Grafana 中核对的证据 |
| --- | --- | --- | --- |
| `redis-down` | `redis` | 结账失败，已有订单可查 | Payment 的 Redis 依赖错误频率上升。日志中 `dependency=redis`，Trace 中 `redis SET` 失败 |
| `postgres-down` | `postgres` | 结账和查单均失败 | Order 的 PostgreSQL 依赖错误频率上升。结账在 `postgresql create_or_get` 失败，查单在 `postgresql get` 失败 |
| `payment-down` | `payment` | 结账失败，已有订单可查 | Payment 抓取状态变成 `DOWN`。Order 日志中 `downstream=payment`，对应出站 HTTP Span 失败 |

在同一窗口列出场景并运行一次 Redis 停机演练。

```powershell
python -m lab.scenarios list
python -m lab.scenarios run redis-down --project $project
```

每次只运行一个场景。确认上次演练结束、容器和业务均恢复后，按需执行其他场景。

- 停止并恢复 PostgreSQL 用 `python -m lab.scenarios run postgres-down --project $project`。
- 停止并恢复 Payment 用 `python -m lab.scenarios run payment-down --project $project`。

正常、故障、恢复阶段默认各 60 秒。可单独调整各阶段时长，单位为秒，均须为有限正数。`--rps`、`--concurrency`、`--query-ratio` 和 `--seed` 沿用[流量工具](#本机流量工具)的默认值。演练需要两种请求，查单比例必须大于 0 且小于 1。

```powershell
python -m lab.scenarios run redis-down --project $project `
    --normal-seconds 45 --fault-seconds 60 --recovery-seconds 45 `
    --rps 5 --concurrency 16 --query-ratio 0.2 --seed 42
```

### 安全边界和恢复

- `--project` 必须且只能指定一次。工具只通过本机 Unix 套接字或 Windows 命名管道连接 Docker，拒绝默认项目 `microsre-lab`。只能选择表中场景，不能指定任意容器或命令。
- 启动前核对容器的项目名、当前仓库的 `lab/compose.yaml` 路径、运行与健康状态。工具从 Gateway 的端口映射确定 `127.0.0.1` 上的实际端口并检查 `/health`。演练期间请勿手动重建或启停容器。
- 全程共用一个 `run_id` 和订单池。只有正常阶段两个接口都有样本、且所有请求均成功才会停止目标。若样本不足，检查流量与初始状态，延长正常阶段再试。
- 停机后若遇到异常、超时或按一次 `Ctrl+C`，等待程序尝试恢复本次停止的服务。若报告为 `restore_failed`，核对原项目和目标容器后再执行 `manual_command`。恢复容器不会自动补偿 `pending` 订单。
- 同一项目使用 `lab/runs/.<项目名>.lock` 防止重叠演练。若进程被强制终止，可能来不及恢复或写报告。先检查目标状态，确认没有演练进程运行且服务已恢复后，才可移除该项目遗留的标记。

例如，若确认 `redis-down` 中断后原 Redis 容器仍处于停止状态，在原窗口中执行以下命令。其他场景只替换 `start` 后的服务名。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project start redis
docker compose --env-file lab/.env -f lab/compose.yaml -p $project ps
```

### 阅读报告和核对故障

每次演练生成终端汇总和独立的 `lab/runs/<run_id>.json` 报告。`phases` 中的 `normal`、`fault` 和 `recovery` 分别记录三个稳定阶段。确认目标已停止后才进入故障阶段，重新启动并通过健康检查后才进入恢复阶段。启停、等待健康、收尾期间的请求和跨阶段请求都归入 `transition`，避免污染稳定阶段的统计。

```powershell
$runId = Read-Host '输入终端中的 run_id'
$report = Get-Content -LiteralPath "lab/runs/$runId.json" -Encoding UTF8 -Raw | ConvertFrom-Json
$report | Format-List project, scenario, target, expected, status, message, injection, restoration
$report.phases.fault.checkout | Format-List
$report.phases.fault.checkout.request_ids.failure
```

`injection` 和 `restoration` 记录启停操作及状态确认的起止时间与结果。`restoration.succeeded` 只反映目标容器是否恢复健康，业务恢复还需检查 `phases.recovery`。故障期某接口的请求全部返回 5xx 才计作该接口的“服务失败”，客户端超时或连接异常单独分类。

只有故障表现符合预期、恢复期两种请求均有样本且全部成功，演练才标记为 `completed` 并返回退出码 0。参数错误返回 2，用户中断返回 130，其他失败返回 1。若中断后无法确认恢复，优先处理 `restore_failed`。

1. 分阶段对照 `checkout` 和 `query` 的请求量、状态码、错误分类及毫秒延迟。`success_rate` 的范围是 0 到 1，无样本时成功率和延迟均为 `null`。`skipped` 表示并发已满时跳过的发送机会。
2. 在 [Grafana](http://127.0.0.1:13000/d/microsre-overview/microsre-overview) 选取报告对应时段，注意浏览器时区。比较三个阶段各自后半段的 QPS、5xx 比例及表中指标。每个阶段建议至少 45 秒，以容纳完整的 [30 秒查询窗口](#近-30-秒的-promql)。
3. 将 `request_ids.failure` 中的一个完整标识代入 [LogQL](#logql-示例)，按[关联查询步骤](#grafana-关联查询)进入 Tempo。每个接口分别保留至多 3 条成功和 3 条失败标识。直接访问存储失败会出现 `dependency_timeout` 或 `dependency_unavailable`。遇到 `downstream_*` 时沿下游继续核对，避免仅凭网关状态码或 Span 数量归因。
4. 恢复阶段重新核对各应用 `up`、新订单结账和已有订单查询。确认两种请求都有成功样本、错误率回落，再结束实验。报告中的注入目标仅用于实验侧对照，不进入服务遥测或 Agent。

查看完结果，在同一窗口关闭本次独立项目并保留数据卷。演练程序本身不会关闭整个项目。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project down
```

## 持续流量下停止和恢复 Redis

若要同时[核对容器状态和历史事件](#核对容器状态和历史事件)，请在停止 Redis 前完成第一次只读查询。

以下手动演练使用两个 PowerShell 窗口。窗口 A 按[独立项目启动步骤](#启动独立演练项目)完成准备，并复制运行[查询函数](#从日志查询-tempo)的定义。在仓库根目录新开窗口 B，按实际网关端口发出持续流量，全程保持运行。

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

在[本次实验的 Grafana](http://127.0.0.1:13000/d/microsre-overview/microsre-overview) 中按[关联查询步骤](#grafana-关联查询)操作。使用[本次实验的 Explore](http://127.0.0.1:13000/explore) 运行 [LogQL](#logql-示例)，按上一步的 `request_id` 和 `trace_id` 分别查询，核对两次结果是否相同。再选择一笔成功查单，用它自己的标识重查。

| 请求 | Loki 业务日志 | Tempo 调用树 |
| --- | --- | --- |
| 新订单结账成功 | Gateway、Order、Payment 各 1 条 | 8 个 Span，含 `redis SET` 和 `postgresql finish` |
| 成功查单 | Gateway、Order 各 1 条 | 4 个 Span，存储操作只有 `postgresql get` |

日志条数对应 SERVER 数量。核对每条日志的服务名、`span_id` 与调用树中的对应节点，避免按时间近似配对。

停止 Redis，等待 45 秒后重复查询指标和调用链。`redis SET` 的 `Error` 应显示 `dependency_timeout` 或 `dependency_unavailable`。沿 `Parent` 向上查看错误传播。例如，Redis 超时时，Payment 返回 504，Order 和 Gateway 的 SERVER Span 标记 `downstream_timeout`。支付结果未知时不会执行 `postgresql finish`。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project stop redis
Start-Sleep -Seconds 45
Show-LabCheckoutTrace
```

每个请求使用 `X-Request-ID: traffic-<run_id>-<序号>`，其中 `run_id` 见窗口 B 的启动输出。复制上一步失败结账的完整 `request_id`，用 Loki 核对三跳错误码，在 Grafana 从 Payment 错误日志打开调用链，再从该服务的 Span 回查原日志。窗口 A 中可用 stdout 交叉核对。恢复 Redis 后选择一笔新结账，确认 `redis SET` 成功且 `postgresql finish` 重新出现。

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

### 验证 Loki 和 Grafana 停机

沿用独立项目并保持流量运行。先确认 Redis 已恢复，在窗口 A 同时停止 Loki 和 Grafana。此时从 Gateway 的 stdout 获取新请求的追踪标识，直接查询 Tempo。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project stop loki grafana
Start-Sleep -Seconds 45
Show-LabCheckoutTrace
```

确认窗口 B 仍能成功结账和查单，Tempo 中的新结账调用树完整。在 [Prometheus](http://127.0.0.1:19090/query) 核对三个 `up` 均为 1、Gateway 两个接口均有流量且没有 5xx。恢复后等待两个后端就绪，再按新请求检查日志和双向跳转。停机时间超过重试窗口时，部分日志可能无法补回。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project start loki grafana
```

### 验证 Collector 停机

沿用上一步的独立项目，保持流量运行。窗口 A 仅停止 Collector，等待一个稳定窗口。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project stop otel-collector
Start-Sleep -Seconds 45
```

确认窗口 B 中结账和查单都在成功完成。在本次实验的 Prometheus 查询页核对三个 `up` 均为 1、两个 Gateway 接口的 QPS 大于 0 且 5xx 比例为 0%。此时 stdout 仍记录带追踪标识的请求，Loki 和 Tempo 都可能缺少数据。恢复 Collector 后，按新请求的标识检查日志和追踪恢复。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project start otel-collector
Start-Sleep -Seconds 10
Show-LabCheckoutTrace
```

在窗口 B 按 `Ctrl+C` 查看汇总。最后在窗口 A 关闭本次独立项目，以下命令保留其订单、监控、日志和追踪数据卷。

```powershell
docker compose --env-file lab/.env -f lab/compose.yaml -p $project down
```

## 离线验证

按[本地测试说明](../README.md#单独验证实验服务)准备依赖，在仓库根目录运行 `python -m pytest -v lab/tests` 和 `python -m mypy lab`。无需 Docker 或真实凭据。

- [服务链路](../lab/tests/test_services.py)和[日志测试](../lab/tests/test_request_logs.py)在进程内调用 FastAPI 应用。
- [日志导出测试](../lab/tests/test_logs.py)使用内存导出器核对业务过滤、跨服务的追踪标识、敏感信息、独立开关和资源释放，无需启动 Collector 或 Loki。
- [指标测试](../lab/tests/test_metrics.py)直接读取各应用的 `/metrics`，验证计数、耗时、在途请求、标签和独立注册表，无需启动 Prometheus。
- [Exporter 配置测试](../lab/tests/test_exporters.py)检查网络隔离、身份、超时和抓取白名单。[数据库仪表盘测试](../lab/tests/test_database_dashboard.py)核对面板和查询约束，真实的样本与停机行为需在独立项目中验证。
- [追踪测试](../lab/tests/test_tracing.py)使用内存导出器核对出站 `traceparent`、父子关系、错误标记和日志关联，无需启动 Collector 或 Tempo。
- [幂等测试](../lab/tests/test_idempotency.py)覆盖并发请求、明确失败和支付成功但订单回写失败后的手动重试。
- [PostgreSQL](../lab/tests/test_postgres.py) 和 [Redis](../lab/tests/test_receipts.py) 测试替换驱动调用。容器网络、SQL 初始化和实际数据保留行为仍需用 Compose 验证。
- 只检查流量工具时，运行 `python -m pytest -v lab/tests -k traffic`。测试用虚拟时钟和模拟 HTTP 响应验证调度、故障恢复、统计和取消，避免写入实验订单。
- 只检查自动演练时，运行 `python -m pytest -v lab/tests -k scenario`。测试替换 Compose 调用和流量任务，无需启动或停止真实容器。
