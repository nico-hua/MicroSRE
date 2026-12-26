# MicroSRE 命令行使用指南

MicroSRE 用 `ask` 发起一次问答或故障调查。每次执行都从新问题开始，不会记住上一次的对话。本文示例使用 Windows PowerShell，默认已按 [README](../README.md#安装) 安装项目。

**`ask` 会调用真实模型，可能产生费用。** 内置监控查询使用本地模拟数据，系统时间工具读取本机时钟。MCP 默认禁用。启用后，`tools list` 和 `ask` 都会连接配置的 MCP 服务。

## 先确认安装

以下命令无需 `.env`，也不会请求模型。直接运行 `python -m microsre` 同样会显示根命令帮助。

```powershell
python -m microsre --help
python -m microsre --version
python -m microsre ask --help
python -m microsre tools list
```

如果 Python 的 Scripts 目录已在 PATH 中，可以把下文的 `python -m microsre` 换成 `microsre`，例如 `microsre ask --help`。

已安装开发依赖时，可在仓库根目录离线验证一次完整的支付故障调查。测试用模拟模型响应驱动 CLI，检查支付日志能否按调用 ID 回填给模型。

```powershell
python -m pytest -v tests/test_openai_compatible.py::test_cli_investigates_payment_via_sdk
```

## 查看和选择工具

`python -m microsre tools list` 和 `ask` 每次运行都读取当前工作目录的 `tools.toml`。查看列表时，程序向已启用的 MCP 服务请求工具清单，再按注册顺序显示工具名称和描述。该命令不读取 `.env`，不调用模型，也不执行工具。

| 工具                   | 数据来源与用途                                                                                  |
| ---------------------- | ----------------------------------------------------------------------------------------------- |
| `get_current_time`   | 读取系统时钟，返回 `source=system_clock`、`iso8601` 和 Unix 时间戳 `unix_timestamp`（秒） |
| `query_logs`         | 查询模拟服务日志、时间戳和可用的 `trace_id`                                                   |
| `query_metrics`      | 查询模拟服务的错误率和 P95 耗时                                                                 |
| `get_service_status` | 查看模拟服务状态和探测详情                                                                      |

缺少 `tools.toml` 或未指定 `tools.builtin` 时默认启用以上四个内置工具。需要调整时，可将仓库中的 [tools.example.toml](../tools.example.toml) 复制为当前目录下的 `tools.toml`，已有文件请直接编辑。

```toml
[tools]
builtin = ["get_current_time", "query_logs", "query_metrics", "get_service_status"]
max_concurrency = 4
```

- 只保留指标和日志两个内置工具时，设置 `builtin = ["query_metrics", "query_logs"]`。配置决定注册顺序，模型决定请求哪些工具。
- `builtin = []` 只关闭内置工具。需要纯文本问答时，还要将所有 MCP 服务的 `enabled` 设为 `false`。
- 修改后重新运行 `python -m microsre tools list`。如果 TOML 语法错误、类型不对或名称无效，命令会在标准错误中给出中文提示，退出码为 `2`。

### 设置同一轮的并发上限

在 `tools.toml` 的 `[tools]` 表中设置 `max_concurrency`，无需修改 `.env` 或传入命令行选项。默认值为 4，必须填写正整数。设为 1 时严格按模型请求顺序串行执行。`0`、`true`、`2.5` 和 `"4"` 都会触发配置错误。

例如设为 2，同轮请求日志、指标和服务状态时，最多同时执行两项，剩余请求排队。同一 MCP 会话始终按请求顺序逐个执行，不同会话可与内置工具并发。单项工具默认超时 30 秒，从开始执行时计时，排队不占用这个时限。

### 接入只读 MCP 工具

MCP（模型上下文协议）允许 MicroSRE 从外部服务发现工具并发起调用。当前只支持 Streamable HTTP。请先核实每个工具的实际行为，在服务端限制为只读权限，并确认查询结果可发送给模型服务。

假设已有服务在本机的 `/mcp` 端点提供两个只读工具，在 `tools.toml` 中新增或修改下面的表。示例文件中该服务默认关闭。请使用实际的 HTTP(S) 地址，不能包含凭据、查询串或片段。

```toml
[mcp_servers.kubernetes]
enabled = true
url = "http://localhost:8001/mcp"
allowed_tools = ["list_pods", "get_pod_logs"]
```

1. `allowed_tools` 必须是非空数组，按服务端原名精确匹配，区分大小写，不接受重复名称或通配符。只填写已确认只读的工具。若服务明确将某个白名单工具标记为可写，加载会失败。
2. 运行 `python -m microsre tools list` 复核。内置工具排在前面，随后按服务声明顺序和白名单顺序注册。上例对应 `kubernetes__list_pods`、`kubernetes__get_pod_logs`。
3. 配好[模型](#配置模型)后即可提问。示例中的命名空间须替换为你有权查看的范围。

```powershell
python -m microsre ask "请用 kubernetes__list_pods 查询 default 命名空间中未就绪的 Pod，说明证据来源。" -v
```

模型看到的名称为 `服务名__工具原名`，完整名称须匹配 `[A-Za-z0-9_-]{1,64}`。若白名单中的工具未被发现、名称冲突或参数定义无效，整次加载失败。要停用该服务，将对应的 `enabled` 改为 `false`，再运行命令。

没有可用的 MCP 服务时，可以在仓库根目录运行这项离线测试。它用模拟服务和模型验证同一轮中远端工具与内置工具的结果配对，以及模型重试时的会话复用。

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
| `AGENT_MAX_STEPS`     | 单次调查最多调用模型的轮数，默认 10，取正整数                                             |

## `ask` 命令

```text
python -m microsre ask "问题" [--verbose | -v] [--max-steps 正整数]
```

问题必填，不能全为空白。方括号表示可选项，执行时省略括号。以下选项都放在 `ask` 之后。

| 选项                  | 作用                                                          |
| --------------------- | ------------------------------------------------------------- |
| `--verbose`、`-v` | 在调查结束后显示脱敏的工具调用记录和执行统计                  |
| `--max-steps N`     | 仅覆盖本次调查的轮数上限。优先级为命令行、`.env`、默认值 10 |

### 解释概念或查询当前时间

以下示例使用默认工具配置。即使工具可用，模型也可以直接作答。工具结果会随下一轮请求发送给配置的模型服务。

```powershell
python -m microsre ask "什么是微服务？请用订单和支付服务举例。"
python -m microsre ask "HTTP 502 和 503 有什么区别？分别应该先检查什么？" -v
python -m microsre ask "请调用 get_current_time，告诉我系统时间和 Unix 时间戳。" -v
```

### 从网关错误追查下游服务

```powershell
python -m microsre ask "请根据模拟数据分析订单服务请求失败的原因。"
python -m microsre ask "从网关的 502 开始，按调用关系检查订单和支付日志，列出支持证据和待确认项。" -v
```

内置日志、指标和服务状态覆盖 `gateway`、`order`、`payment` 和 `redis`。结果中的 `source=simulated` 表示本地模拟数据，`as_of=2026-01-01T12:00:00Z` 是固定采样时刻。MCP 结果标为 `source=mcp`，可按 `server` 和 `tool` 追溯来源。不要将模拟样本当作生产环境证据。用 `-v` 可查看实际调用的工具。

### 指定时间范围和轮数

```powershell
python -m microsre ask "对比支付服务最近 10 分钟的错误率和 P95 耗时，再查最近 3 条支付日志。" --verbose
python -m microsre ask "排查支付服务异常，检查 Redis 连接状态并区分已知现象和可能原因。" -v --max-steps 5
```

模拟查询从 `as_of` 回溯。“最近 10 分钟”对应 2026 年 1 月 1 日 UTC 11:50 至 12:00，查询系统时间不会改变这个范围。日志和指标支持回溯 1 至 60 分钟、最多返回 1 至 100 条记录，默认均为 10。时间范围和条数写在问题里，由模型生成工具参数。可在详细记录里核对 `window_minutes` 和 `limit`。

`--max-steps` 统计模型轮数。一轮可以请求多个工具。如果只给 1 轮，模型在该轮请求工具后，程序仍会执行并回填结果，但没有下一轮让模型总结，命令会以退出码 `3` 结束。

## 读懂输出

`ask` 将最终回答写入标准输出（stdout），将详细记录和错误写入标准错误（stderr）。开启 `-v` 后，重点查看以下信息。

- **工具记录**按模型请求顺序列出工具名、脱敏参数和状态，即使后面的查询先完成也不改变显示顺序。工具请求次数包含无效参数和被拒绝的重复请求，实际执行次数只统计进入工具实现的调用。
- **模型统计**区分模型轮数、实际请求次数和重试次数。重试增加请求数，不占用新轮次。
- **用量与耗时**分别显示输入、输出、总 Token 及调查总耗时。模型未完整报告用量时会标记未知或不完整。
- **停止原因**为 `final_answer` 时已取得回答，为 `max_steps` 时调查未完成。调查记录在结束后统一显示。

### 在 PowerShell 中单独保存回答

下面的命令把详细记录留在终端，只有问答成功时才将回答写入 `diagnosis.txt`。`-NoClobber` 可防止覆盖同名文件。

```powershell
$answer = python -m microsre ask "排查订单服务异常，给出证据和修复建议。" -v
$code = $LASTEXITCODE
if ($code -eq 0) {
    $answer | Out-File -FilePath .\diagnosis.txt -Encoding utf8 -NoClobber
} else {
    Write-Warning "调查未完成，MicroSRE 退出码为 $code"
}
```

## 退出码与排查

| 退出码  | 含义                                                | 建议操作                                                                                                                                         |
| ------- | --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `0`   | 命令成功                                            | 对于调查结果，核对回答中的证据与待确认项                                                                                                         |
| `1`   | 模型请求失败、响应无效，或 MCP 连接、发现、注册失败 | 先运行 `python -m microsre tools list`。若也失败，检查端点、白名单、只读标记、名称冲突和参数定义。若列表正常，再检查模型认证、额度及协议兼容性 |
| `2`   | 命令参数或配置文件错误                              | 用 `Get-Location` 确认目录，核对 `tools.toml` 语法、字段和名称格式。若只有问答失败，再检查 `.env` 和 `ask --help`                        |
| `3`   | 达到最大轮数，尚无最终答案                          | 用 `-v` 检查工具失败或重复调用，缩小问题范围或适当增加 `--max-steps`                                                                         |
| `130` | 用户中断                                            | 根据需要重新发起调查                                                                                                                             |

若详细记录中出现 `duplicate_call`，说明按模型请求顺序已连续出现三次相同查询，可在问题中明确其他服务或时间范围。工具加载成功后，单次调用超时或执行异常会回填 `tool_timeout` 或 `execution_error`，其他调用仍可继续。`LLM_TIMEOUT_SECONDS` 只影响模型请求。

工具执行期间按下 `Ctrl+C`，程序会停止调度并取消未开始的任务。已启动的同步调用可能仍在等待 I/O，程序会等它们结束，回收线程池并释放连接后再退出。

[返回 README](../README.md) · [执行控制与统计](ARCHITECTURE.md#执行控制与统计)
