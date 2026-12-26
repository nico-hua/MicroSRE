# MicroSRE

MicroSRE 是面向分布式微服务的智能故障诊断 Agent。项目目标是让大模型按需调用只读工具，关联监控指标、分布式调用链和日志，生成附有证据的故障诊断报告。

**当前 CLI 仅支持查看帮助和版本。** 通过 Python 可以将 [Agent Loop](docs/ARCHITECTURE.md) 接入 OpenAI 兼容服务，进行文本问答或由模型按需请求本地工具。[支付日志示例](#工具调用)可离线运行，无需密钥或监控服务。

## 安装

需要 **Python 3.11+** 和 **pip**。首次安装时，在仓库根目录选择以下一种方式。已安装的用户可以直接[运行命令](#使用)。

只运行命令行工具时，从本地源码安装即可。

```powershell
python -m pip install .
```

参与开发时，使用可编辑安装并包含测试和代码检查工具。修改 Python 源码后，重新运行命令即可看到变化。

```powershell
python -m pip install -e ".[dev]"
```

## 使用

```powershell
python -m microsre --help       # 查看帮助
python -m microsre --version    # 查看已安装的版本
```

直接运行 `python -m microsre` 也会显示帮助。如果 Python 的脚本目录已在 PATH 中，可以使用 `microsre --help` 和 `microsre --version`。

## 模型配置与文本问答

只有调用真实模型时才需要配置。客户端仅从**进程当前工作目录下的 `.env`** 读取模型配置，不使用系统环境变量、变量插值或其他目录的配置。运行 CLI 和离线测试均无需创建该文件。

在仓库根目录运行示例时，如果还没有 `.env`，可复制 [.env.example](.env.example) 为 `.env`，然后在本地填写以下字段。不要将密钥写入示例文件或提交到 Git。

| 配置项 | 说明 |
| --- | --- |
| `LLM_API_KEY` | 必填，模型服务的 API Key |
| `LLM_BASE_URL` | 必填，服务的 HTTP(S) 基础地址。例如 `https://example.invalid/v1`，请换成实际地址，保留所需版本路径，省略 `/chat/completions`、凭据和查询参数 |
| `LLM_MODEL` | 必填，服务端支持的模型名称 |
| `LLM_TIMEOUT_SECONDS` | 可选，请求超时秒数，必须为有限正数，省略时为 30 |

以下 Python 示例会发出真实请求，可能产生费用。修改 `.env` 后，重新创建客户端即可加载新配置。

```python
from microsre.agent.loop import AgentLoop
from microsre.llm.openai_compatible import OpenAICompatibleClient

with OpenAICompatibleClient() as client:
    agent = AgentLoop(llm=client)
    result = agent.run("请简单介绍微服务架构。")
    print(result.final_answer)
```

客户端复用同步连接，使用非流式 Chat Completions，关闭自动重试。不传工具时，请求中省略 `tools` 和 `tool_choice`。调用方可通过 [LLMError](src/microsre/llm/exceptions.py) 统一捕获配置、模型服务和协议错误。

## 工具调用

在仓库根目录运行以下离线示例，检查一次完整的两轮调查。测试使用真实 SDK 和 `httpx.MockTransport`，所有 HTTP 请求都由本地测试代码处理。

```powershell
python -m pytest -v tests/test_openai_compatible.py::test_payment_investigation_with_function_calling
```

第一轮，模拟模型请求 `query_logs` 查询 `payment` 服务。[FakeTool](tests/fakes.py) 返回 `Redis connection refused`。第二轮，模型从请求历史中读取与原 `tool_call_id` 匹配的日志，给出支付服务连接 Redis 被拒绝的诊断。

要让真实模型使用工具，选择支持 Chat Completions Function Calling 的模型，通过 `AgentLoop(llm=client, tools=[tool])` 注入符合 [Tool 接口](src/microsre/tools/base.py) 的本地工具。客户端设置 `tool_choice="auto"`，模型可以直接回答，也可以一次请求多个工具。`AgentLoop` 串行执行并将每项结果或结构化错误发回模型。工具返回内容会发送给配置的模型服务，请先脱敏。

客户端支持 `tool_calls`，旧版 `function_call` 会触发 `LLMUnsupportedToolError`。调用标识重复、参数无法解析为 JSON 对象等协议错误会触发 `LLMInvalidResponseError`。如果参数是合法对象但不符合工具要求，循环会回填 `invalid_arguments` 供模型修正。

## 本地开发

源码位于 [src/microsre/](src/microsre/)，测试位于 [tests/](tests/)。项目依赖、命令行入口和工具配置统一在 [pyproject.toml](pyproject.toml) 中维护。

在仓库根目录运行离线测试并查看覆盖率。

```powershell
python -m pytest -v --cov=microsre
```

使用 Ruff 检查代码和格式，使用 mypy 检查类型。

```powershell
python -m ruff check .
python -m ruff format --check .
python -m mypy src
```

### 可选的在线测试

文本问答和工具调用两项在线测试默认跳过。配置好 `.env` 后，以下命令会访问真实模型服务，可能产生费用。工具调用测试仍使用本地模拟日志，不连接监控系统。

```powershell
python -m pytest -v tests/integration/test_llm_live.py --run-llm-live
```

如需单独验证工具调用，将命令中的测试路径替换为 `tests/integration/test_llm_live.py::test_live_function_calling`。

[开发进度](docs/PROGRESS.md) · [协作规范](AGENTS.md)
