# MicroSRE HTTP API

## 启动服务

在仓库根目录用本机 Python 3.11+ 执行以下命令。可编辑安装也会刷新控制台入口。

```powershell
python -m pip install -e ".[dev]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
if (-not (Test-Path tools.toml)) { Copy-Item tools.example.toml tools.toml }
```

在当前目录的 `.env` 中填写 `LLM_API_KEY`、`LLM_BASE_URL` 和 `LLM_MODEL`。模型地址应包含服务要求的版本前缀，例如 `https://example.invalid/v1`。不要附加 `/chat/completions`。可选监听配置如下。

```dotenv
API_HOST=127.0.0.1
API_PORT=8000
```

默认值如上，端口范围为 1～65535。按需编辑 [tools.toml 示例](../tools.example.toml)。不提供文件时仅注册五个内置工具，外部数据源默认关闭。启动时校验配置，已启用的 MCP 服务会连接并发现工具。模型和其他 HTTP 数据源在实际调用时发送查询。配置修改后需要重启。

```powershell
python -m microsre start
```

已安装控制台入口且 Python Scripts 目录在 PATH 中时也可运行 `microsre start`。两种启动方式任选其一。浏览器可在 [本机接口文档](http://127.0.0.1:8000/docs) 查看 FastAPI 生成的 Schema。按 Ctrl+C 关闭。服务没有认证，所有调用方共享同一会话，请保留回环地址并限制本机访问。

## POST /v1/messages

使用 `Content-Type: application/json`。请求体只允许一个非空字符串字段 `message`。纯空白、数字类型和多余字段均被拒绝。发消息会请求已配置的模型，可能产生费用。不要发送凭据。

```json
{"message":"帮我调查支付服务异常"}
```

PowerShell 中可用以下函数发送 UTF-8 请求。返回结果示例用于说明格式，实际结果由模型和可用工具决定。

```powershell
$base = 'http://127.0.0.1:8000'
function Send-MicroSREMessage([string]$Message) {
    $body = @{ message = $Message } | ConvertTo-Json -Compress
    $bytes = [Text.Encoding]::UTF8.GetBytes($body)
    Invoke-RestMethod -Method Post -Uri "$base/v1/messages" -ContentType 'application/json' -Body $bytes
}
Send-MicroSREMessage '帮我调查支付服务异常' | ConvertTo-Json -Depth 12
```

成功返回 HTTP 200 和一个业务结果。空的可选字段省略。无工具调用时，模型可以直接给出文本。

```json
{"stop_reason":"final_answer","final_answer":"目前还需要确定异常发生的时间。"}
```

当模型需要澄清时，本次请求直接结束。示例响应如下。

```json
{
  "stop_reason": "ask_user",
  "clarification": {
    "question": "希望调查哪个时间范围？",
    "options": ["最近五分钟", "最近十五分钟", "最近一小时"]
  }
}
```

后续发送 `{"message":"3"}` 或自由文本。服务原样追加字符串，由模型结合前文理解数字。可在同一 PowerShell 窗口执行 `Send-MicroSREMessage '3'`。如果模型提交报告，响应示例如下。

```json
{
  "stop_reason": "submit_report",
  "report": {
    "assessment": "insufficient_evidence",
    "summary": "尚未取得该窗口的支付请求样本。",
    "affected_services": [],
    "findings": [],
    "hypotheses": [],
    "propagation": [],
    "pending_checks": ["核对数据源采集状态及调查时间范围。"],
    "recommendations": []
  }
}
```

报告支持三种判断及当前会话内的证据引用，详见[报告约束](ARCHITECTURE.md#结构化故障诊断报告)。继续追问时也可以收到以下回复。

```json
{"stop_reason":"reply_to_user","final_answer":"没有请求样本，暂时无法判断支付服务是否正常。"}
```

达到 `AGENT_MAX_STEPS` 时返回 `{"stop_reason":"max_steps"}`。最后一批结果已写入历史，调查尚未完成。可继续发送新消息，每条消息独立计算轮数。工具参数错误、超时及报告引用错误先回填给模型，在剩余轮次内允许修正。

## DELETE /v1/session

```powershell
Invoke-RestMethod -Method Delete -Uri "$base/v1/session"
```

无需请求体。成功返回 **204 No Content**。重复清空也成功。此操作删除服务工作目录下的 `.microsre/session.jsonl`，包括消息、摘要、覆盖边界及证据快照。保留配置和其他文件。下次生成的证据从 `E001` 开始。

## 会话与并发限制

服务启动后复用同一套模型客户端、工具、上下文管理器和执行器。每次 `POST /v1/messages` 都重新加载默认会话，按本次输入独立计算决策轮数与工具判重。之前的证据编号、已保存的摘要和对话历史可以延续。`DELETE /v1/session` 成功后，下一次请求从空历史、无摘要和空证据库开始，无需重启服务。

`AgentRunSpec` 与 `AgentRunResult` 仅供服务内部传递执行参数和会话变更。HTTP 成功响应仍只包含 `stop_reason` 与适用的业务字段。历史摘要和证据快照不会额外出现在响应中。

- 使用单进程、单 Worker。相同目录重启服务后继续默认会话。会话以 UTF-8 JSONL 存储，具有文件访问权限的人可以读取脱敏后的调查内容。请保护工作目录。
- 发送和清空共享非阻塞互斥锁。另一个操作未完成时立即返回 409。客户端断开后，同步调查可能仍在运行并提交结果。不要盲目重发，重复发送可能再次调用模型。
- 正常结束后原子替换会话文件。加载失败、模型异常、压缩失败或写入冲突不会用不完整的结果覆盖旧文件。文件损坏时请先备份，确认无需恢复后再清空。
- 无流式响应，不支持按用户或会话路由。HTTP 响应省略原始工具结果、消息历史、内部推理与执行统计。

## 错误响应

错误采用 `{"detail":"当前会话正在执行，请稍后再试。"}` 形式。

| HTTP 状态 | 含义 | 处理建议 |
| --- | --- | --- |
| 409 | 会话正在执行 | 等待当前操作完成 |
| 422 | 请求字段不合法或上下文预算不足 | 检查 `message`、缩小范围或调整预算 |
| 500 | 会话读写、版本冲突或内部错误 | 检查目录权限和文件，避免多进程写同一目录 |
| 502 | 模型服务、认证或协议异常 | 核对模型配置、服务及 Function Calling 支持 |
| 504 | 模型请求超时 | 核对服务可用性和单次请求超时 |
