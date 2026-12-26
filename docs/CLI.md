# MicroSRE 命令行使用指南

MicroSRE 用 `ask` 发起一次问答或故障调查。每次执行都从新问题开始，不会记住上一次的对话。本文示例使用 Windows PowerShell，默认已按 [README](../README.md#安装) 安装项目。

**普通问答和 `--demo` 都会调用真实模型，可能产生费用。** `--demo` 只模拟监控数据。若要在没有密钥的情况下验证调查流程，请运行下方的离线测试。

## 先确认安装

以下命令无需 `.env`，也不会请求模型。直接运行 `python -m microsre` 同样会显示根命令帮助。

```powershell
python -m microsre --help
python -m microsre --version
python -m microsre ask --help
```

如果 Python 的 Scripts 目录已在 PATH 中，可以把下文的 `python -m microsre` 换成 `microsre`，例如 `microsre ask --help`。

已安装开发依赖时，可在仓库根目录离线验证一次完整的支付故障调查。测试用模拟模型响应驱动 CLI，检查支付日志能否按调用 ID 回填给模型。

```powershell
python -m pytest -v tests/test_openai_compatible.py::test_cli_demo_investigates_payment_via_sdk
```

## 配置模型

`ask` 只读取**执行命令时所在目录**的 `.env`，不会向上查找，也不会从系统环境变量补齐配置。在仓库根目录执行以下命令可创建配置文件，已有文件会保留。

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
| `LLM_MODEL`           | 必填，服务端的模型名称。模拟调查需要模型支持 Function Calling（工具调用）                 |
| `LLM_TIMEOUT_SECONDS` | 单次模型请求的网络超时，默认 30 秒，取有限正数                                            |
| `LLM_MAX_RETRIES`     | 每轮遇到可恢复错误时的额外重试次数，默认 2，设为 0 可关闭                                 |
| `AGENT_MAX_STEPS`     | 单次调查最多调用模型的轮数，默认 10，取正整数                                             |

## `ask` 命令

```text
python -m microsre ask "问题" [--demo] [--verbose | -v] [--max-steps 正整数]
```

问题必填，不能全为空白。方括号表示可选项，执行时省略括号。以下选项都放在 `ask` 之后。

| 选项                  | 作用                                                          |
| --------------------- | ------------------------------------------------------------- |
| `--demo`            | 启用三个本地只读演示工具。默认只进行文本问答                  |
| `--verbose`、`-v` | 在调查结束后显示脱敏的工具调用记录和执行统计                  |
| `--max-steps N`     | 仅覆盖本次调查的轮数上限。优先级为命令行、`.env`、默认值 10 |

### 普通问答

适合解释概念或讨论排查方法。模型无法直接查看你的生产环境。

```powershell
python -m microsre ask "什么是微服务？请用订单和支付服务举例。"
python -m microsre ask "HTTP 502 和 503 有什么区别？分别应该先检查什么？" -v
```

### 从网关错误追查下游服务

```powershell
python -m microsre ask "为什么订单服务请求失败？" --demo
python -m microsre ask "从网关的 502 开始，按调用关系检查订单和支付日志，列出支持证据和待确认项。" --demo -v
```

演示数据覆盖 `gateway`、`order`、`payment` 和 `redis`。可以用 `-v` 查看模型实际选择了哪些工具。工具调用顺序和回答内容由模型决定。

| 演示工具               | 可以查到什么                          |
| ---------------------- | ------------------------------------- |
| `query_logs`         | 服务日志、时间戳和可用的 `trace_id` |
| `query_metrics`      | 各采样时刻的错误率和 P95 耗时         |
| `get_service_status` | 演示时刻的服务状态与探测详情          |

### 指定时间范围和轮数

```powershell
python -m microsre ask "对比支付服务最近 10 分钟的错误率和 P95 耗时，再查最近 3 条支付日志。" --demo --verbose
python -m microsre ask "排查支付服务异常，检查 Redis 连接状态并区分已知现象和可能原因。" --demo -v --max-steps 5
```

演示中的“最近”以固定时刻 `2026-01-01 12:00:00 UTC` 为参照。日志和指标支持回溯 1 至 60 分钟、最多返回 1 至 100 条记录，默认均为 10。时间范围和条数写在问题里，由模型生成工具参数。可在详细记录里核对 `window_minutes` 和 `limit`。

`--max-steps` 统计模型轮数。一轮可以请求多个工具。如果只给 1 轮，模型在该轮请求工具后，程序仍会执行并回填结果，但没有下一轮让模型总结，命令会以退出码 `3` 结束。

## 读懂输出

`ask` 将最终回答写入标准输出（stdout），将演示提醒、详细记录和错误写入标准错误（stderr）。开启 `-v` 后，重点查看以下信息。

- **工具记录**按请求顺序列出工具名、脱敏参数和状态。工具请求次数包含无效参数和被拒绝的重复请求，实际执行次数只统计进入工具实现的调用。
- **模型统计**区分模型轮数、实际请求次数和重试次数。重试增加请求数，不占用新轮次。
- **用量与耗时**分别显示输入、输出、总 Token 及调查总耗时。模型未完整报告用量时会标记未知或不完整。
- **停止原因**为 `final_answer` 时已取得回答，为 `max_steps` 时调查未完成。调查记录在结束后统一显示。

### 在 PowerShell 中单独保存回答

下面的命令把详细记录留在终端，只有问答成功时才将回答写入 `diagnosis.txt`。`-NoClobber` 可防止覆盖同名文件。

```powershell
$answer = python -m microsre ask "排查订单服务异常，给出证据和修复建议。" --demo -v
$code = $LASTEXITCODE
if ($code -eq 0) {
    $answer | Out-File -FilePath .\diagnosis.txt -Encoding utf8 -NoClobber
} else {
    Write-Warning "调查未完成，MicroSRE 退出码为 $code"
}
```

## 退出码与排查

| 退出码  | 含义                       | 建议操作                                                                                                           |
| ------- | -------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `0`   | 命令成功                   | 对于调查结果，核对回答中的证据与待确认项                                                                           |
| `1`   | 模型请求失败或响应无效     | 根据错误提示检查认证、服务地址、网络、额度及模型协议兼容性                                                         |
| `2`   | 参数或配置错误             | 用 `python -m microsre ask --help` 核对参数，用 `Get-Location` 和 `Test-Path -LiteralPath .env` 检查当前目录 |
| `3`   | 达到最大轮数，尚无最终答案 | 用 `-v` 检查工具失败或重复调用，缩小问题范围或适当增加 `--max-steps`                                           |
| `130` | 用户中断                   | 根据需要重新发起调查                                                                                               |

若详细记录中出现 `duplicate_call`，说明同名同参的查询已连续执行三次，可在问题中明确其他服务或时间范围。`tool_timeout` 表示单个工具超时，后续调用仍可继续。`LLM_TIMEOUT_SECONDS` 只影响模型请求。

[返回 README](../README.md) · [执行控制与统计](ARCHITECTURE.md#执行控制与统计)
