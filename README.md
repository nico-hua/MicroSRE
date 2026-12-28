# MicroSRE

MicroSRE 是面向分布式微服务的只读故障诊断 Agent。它通过 OpenAI 兼容的 Chat Completions 接口选择工具，关联 Prometheus 指标、Loki 日志、Tempo 调用链和本机 Docker 容器事件。调查可以跨请求继续，模型可追问关键条件、直接回答或提交带证据编号的[结构化报告](docs/ARCHITECTURE.md#结构化故障诊断报告)。

项目处于早期开发阶段。目前提供本机单会话 HTTP 服务和独立的[微服务实验环境](#微服务实验环境)。数据源需要显式启用，无法取证时应保留未知信息。报告校验引用是否存在，结论仍需人工核实。

## 安装

使用本机 Python 3.11+ 和 pip，在仓库根目录运行以下命令。开发安装包含 pytest、Ruff 和 mypy。

```powershell
python --version
python -m pip install -e ".[dev]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

在 [.env 示例](.env.example)对应的本地文件中填写 `LLM_API_KEY`、`LLM_BASE_URL` 和 `LLM_MODEL`。地址包含服务要求的版本路径，如 `https://example.invalid/v1`。使用支持 Function Calling 的模型。配置只从启动目录读取，不进行变量插值或系统环境回退。

## 启动与使用

```powershell
python -m microsre start
```

控制台入口也支持 `microsre start`。服务默认监听 `127.0.0.1:8000`，可在 `.env` 中设置 `API_HOST`、`API_PORT`。按 Ctrl+C 关闭。当前没有认证，建议仅限本机使用。

在另一个 PowerShell 窗口发送消息。**实际发送会请求配置的模型，可能产生费用。**

```powershell
$base = 'http://127.0.0.1:8000'
$body = [Text.Encoding]::UTF8.GetBytes('{"message":"什么是微服务？"}')
Invoke-RestMethod -Uri "$base/v1/messages" -Method Post -ContentType 'application/json' -Body $body
```

每次 `POST /v1/messages` 接收一条消息，返回文本、澄清选项、报告或轮数用尽状态。回复选项时可直接提交 `{"message":"3"}`。每次输入最多进行 `AGENT_MAX_STEPS` 轮决策，默认 10 轮。服务在工作目录的 `.microsre/session.jsonl` 中原子保存历史、摘要及证据。发送和清空不能同时进行，忙时返回 409。

确认无需保留当前会话时运行 `Invoke-RestMethod -Uri "$base/v1/session" -Method Delete`。完整请求、五类响应及错误处理见 [HTTP API](docs/API.md)。

## 服务如何处理一次输入

服务启动时完成装配。模型和数据源连接、工具实例、`AgentRunner`、`ContextManager` 及压缩器在进程内复用。每条输入使用独立的判重记录、证据库和估算缓存。

1. `AgentLoop` 读取默认会话，将旧会话、用户原文和最大轮数交给 `AgentRunner`。
2. Runner 维护本次新增消息。每轮由 `ContextManager` 构建模型输入，超过预算时增量更新摘要。`ToolRegistry` 先保存完整脱敏证据，再按需压缩回填结果。
3. 正常结束后，Loop 将新增交互、最新摘要及完整证据合并到会话。HTTP 只返回业务结果。详见[组件生命周期](docs/ARCHITECTURE.md#组件生命周期)。

## 工具调用

省略 `tools.toml` 时默认启用系统时间、报告提交、澄清、文本回复和证据回读五个内置工具。要接入外部数据源，请参照 [tools.example.toml](tools.example.toml) 在工作目录中创建 `tools.toml`，只开启所需的只读数据源，修改后重启服务。例如接入本机实验项目的指标和日志。

```toml
[prometheus]
enabled = true
url = "http://127.0.0.1:9090"

[loki]
enabled = true
url = "http://127.0.0.1:3100"
```

独立演练示例端口为 Prometheus 19090、Loki 13100、Tempo 13200。Docker 限定为本机指定的 Compose 项目。MCP 使用显式只读白名单。日志和工具结果可能发送给模型，请先核对授权范围。

- [工具设计](docs/TOOLS.md)说明各工具的参数、查询语义、结果限制与本地验证方法。
- [架构设计](docs/ARCHITECTURE.md)说明服务启动、连接复用、ReAct 循环和会话保存。
- [上下文管理](docs/CONTEXT.md)说明工具结果精简、输入预算和增量摘要。默认窗口 128K，摘要可能产生额外模型调用。
- [联合验收](docs/VALIDATION.md)区分离线回归、实验取证与历史模型验收。[开发进度](docs/PROGRESS.md)按日期记录变更。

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
| [cli](microsre/cli/) | 启动命令、应用装配与资源生命周期 |
| [api](microsre/api/) | 请求校验、互斥访问与业务结果返回 |
| [config](microsre/config/) | 读取当前目录的 `.env` 和 `tools.toml`，校验轮数、模型和工具设置 |
| [agent](microsre/agent/) | 调查生命周期、同步决策循环、消息协议与系统提示词 |
| [context](microsre/context/) | 决策前估算 Token、按预算生成增量摘要并构建输入快照 |
| [diagnosis](microsre/diagnosis/) | 管理会话内的证据快照、按编号读取、诊断报告模型和引用校验 |
| [session](microsre/session/) | 校验并原子保存当前目录的单个默认会话 |
| [llm](microsre/llm/) | 模型客户端基类、请求重试、OpenAI 兼容客户端与协议转换 |
| [tools](microsre/tools/) | 按配置加载系统、Prometheus、Loki、Tempo、Docker 和 MCP 工具，管理连接、注册与执行，保存证据并精简可回读的结果 |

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
