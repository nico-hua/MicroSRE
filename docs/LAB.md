# 微服务实验环境设计

一次结账失败时，客户端只能看见 Gateway 的响应。如何判断请求在哪一跳出了问题？[lab/](../lab/) 把结账拆成三个独立进程，通过真实 HTTP 请求、统一的请求标识和每一跳的访问日志回答这个问题。

支付结果由 Payment 在内存中生成，不扣款，不持久化订单。实验不依赖模型、数据库、Redis 或监控系统。Agent 的[内置样本](../microsre/tools/builtin/data.py)仍是固定数据。停止实验容器不会改变这些样本。

## 服务拓扑与部署

[Compose](../lab/compose.yaml) 使用同一份 [Dockerfile](../lab/Dockerfile) 构建三个服务，分别由 Uvicorn 加载对应模块的 `app`。容器均监听 8000，使用 Compose 服务名互访。只有 Gateway 在宿主机发布端口，默认绑定 `127.0.0.1:18080`，启动前可设置 `LAB_GATEWAY_PORT` 更换端口。

| 服务 | HTTP 入口 | 职责 | 下游地址 |
| --- | --- | --- | --- |
| [Gateway](../lab/services/gateway.py) | `POST /checkout` | 校验结账请求，返回支付回执 | `ORDER_URL=http://order:8000` |
| [Order](../lab/services/order.py) | `POST /orders` | 生成订单 UUID，核对支付回执 | `PAYMENT_URL=http://payment:8000` |
| [Payment](../lab/services/payment.py) | `POST /payments` | 生成支付 UUID，返回模拟支付结果 | 无 |

每个服务的 `GET /health` 只检查自身能否响应。例如 Gateway 健康时返回 `{"service":"gateway","status":"ok"}`。Compose 等 Payment 健康后启动 Order，再等 Order 健康后启动 Gateway。运行中即使 Payment 停止，仍能访问网关，观察业务请求如何失败。

实验运行依赖单独声明在 [lab/requirements.txt](../lab/requirements.txt)。镜像构建只复制依赖清单和服务代码。实验服务与 `microsre` 互不导入，Agent 的 wheel 只打包 `microsre` 及其子包。

## 一次结账如何完成

```mermaid
sequenceDiagram
    autonumber
    participant C as 客户端
    participant G as Gateway
    participant O as Order
    participant P as Payment
    C->>G: POST /checkout，金额和币种
    G->>O: POST /orders，转发金额和币种
    O->>O: 生成 order_id
    O->>P: POST /payments，附 order_id
    P->>P: 生成 payment_id
    P-->>O: 200，返回支付回执
    O->>O: 核对订单号、金额和币种
    O-->>G: 201，返回同一回执
    G->>G: 核对金额和币种
    G-->>C: 200，返回同一回执
```

三个服务复用 [Pydantic v2 模型](../lab/services/models.py)。Gateway 和 Order 接收相同的请求体。

```json
{"amount_cents": 2599, "currency": "CNY"}
```

- `amount_cents` 是以分为单位的正整数。示例金额为人民币 25.99 元。字符串、浮点数和布尔值都会被拒绝。
- `currency` 由三个大写英文字母组成，省略时默认为 `CNY`。这里只检查格式。Payment 还要求合法的 `order_id`。请求体不接受额外字段。
- 成功回执必须包含金额、币种、两个 UUID 和 `status="paid"`。即使下游返回 2xx，回执缺失字段或与请求不符也会被拒绝。

下例为一次本机 Compose 验证中返回的回执。再次提交会生成新的订单号和支付号。

```json
{
  "amount_cents": 2599,
  "currency": "CNY",
  "order_id": "051f7120-56f0-45ad-9bf5-f1d0a5142fe9",
  "payment_id": "daf579b8-3474-4864-97da-769579c7f839",
  "status": "paid"
}
```

## 连接、超时与错误映射

[公共处理逻辑](../lab/services/common.py)通过 FastAPI 的 `lifespan` 管理 HTTPX 异步客户端。Gateway 和 Order 在启动时读取并校验下游地址，复用各自的连接池，退出时关闭。连接超时均为 1 秒。读、写和连接池等待超时在 Gateway 各为 5 秒，在 Order 各为 3 秒。这些限制分别生效，不能相加当成整条调用链的时间保证。

`X-Request-ID` 用来关联日志，没有幂等去重功能。为避免重复下单或支付，两个调用方都不自动重试 POST 请求。

| 当前服务遇到的情况 | HTTP 状态码 | 响应中的 `detail.code` |
| --- | --- | --- |
| 请求体校验失败，未访问下游 | 422 | FastAPI 返回字段校验错误列表 |
| 连接失败等网络错误 | 503 | `downstream_unavailable` |
| 本跳超时或收到下游 504 | 504 | `downstream_timeout` |
| 其他 HTTP 请求错误或下游返回其他非 2xx 状态 | 502 | `downstream_error` |
| 成功响应无法解析或回执不匹配 | 502 | `invalid_response` |

每一跳只报告自己直接访问的服务。比如 Gateway 返回 `{"detail":{"service":"order","code":"downstream_timeout"}}`，只能说明 Gateway 收到或遇到了超时，还需检查 Order 的日志才能继续定位。

## 按请求标识定位故障

入口接受 1 到 128 个英文字母、数字或 `._:-` 字符组成的 `X-Request-ID`，缺失或非法时生成 UUID。后续请求原样转发，各服务都将标识写回响应头。建议每次实验使用不同的标识。

每个请求结束时向标准输出写一条 JSON 日志。`timestamp` 是 UTC 时间，`service`、`method` 和 `path` 标识当前接口，`request_id` 串联各跳，`status_code` 是本服务返回的状态，`duration_ms` 是本跳耗时。上游耗时包含等待下游的时间，不应把三条日志的耗时相加。

按 [README 的 PowerShell 步骤](../README.md#微服务实验环境)启动、结账、停止 Payment 并再次结账。在仓库根目录按本次标识过滤日志。

```powershell
docker compose -f lab/compose.yaml logs --no-log-prefix gateway order payment |
    Select-String -SimpleMatch 'checkout-down'
```

下面摘录一次本机停机实测中 `request_id=verify31-stopped` 的关键字段。破折号表示该字段不存在。

| `service` | `path` | `status_code` | `downstream` | `downstream_status` | `error_code` |
| --- | --- | --- | --- | --- | --- |
| gateway | /checkout | 504 | order | 504 | downstream_timeout |
| order | /orders | 504 | payment | — | downstream_timeout |

1. Gateway 收到了 Order 的 HTTP 504。沿 `downstream` 继续查 Order。
2. Order 记录了超时，但没有 `downstream_status`，说明它没有收到 Payment 的 HTTP 响应。本次实验中已手动停止 Payment。仅凭这两条日志，无法区分停机、网络延迟等具体原因。
3. 如果网络立即报告连接失败，Order 会返回 503，Gateway 收到 503 后返回 502。两条路径都应检查 Order 到 Payment 这一跳。
4. 执行 `docker compose -f lab/compose.yaml up -d --wait payment`。使用新标识重新结账，核对三个服务各有一条日志，Gateway、Order、Payment 分别返回 200、201、200。实验结束执行 `docker compose -f lab/compose.yaml down`。

## 离线验证

按[本地测试说明](../README.md#单独验证实验服务)准备依赖后，在仓库根目录运行 `python -m pytest -v lab/tests`。测试无需 Docker 和模型凭据。

- [服务链路测试](../lab/tests/test_services.py)通过 HTTPX 在进程内路由到三个 FastAPI 应用，检查请求体、标识传递、回执校验、故障传播和恢复。
- [日志与配置测试](../lab/tests/test_request_logs.py)检查 JSON 字段、参数脱敏、下游地址校验及客户端复用与释放。

离线测试不经过容器网络。修改端口、服务名、健康检查或构建配置后，还需用 Compose 重跑完整实验。
