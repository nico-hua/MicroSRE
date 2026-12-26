# MicroSRE

MicroSRE 是面向分布式微服务的智能故障诊断 Agent。项目目标是让大模型按需调用只读工具，关联监控指标、分布式调用链和日志，生成附有证据的故障诊断报告。

**当前 CLI 仅支持查看帮助和版本。** 通过 Python 可以将 [Agent Loop](docs/ARCHITECTURE.md) 接入 OpenAI 兼容服务进行纯文本问答。多轮工具调用使用离线模拟模型验证，支付日志示例无需密钥或监控服务。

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

客户端复用同步连接，使用非流式 Chat Completions，关闭自动重试。传入工具、历史包含工具消息，或模型返回工具请求时，会抛出 `LLMUnsupportedToolError`。调用方可通过 [LLMError](src/microsre/llm/exceptions.py) 统一捕获配置和模型服务错误。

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

默认测试跳过真实模型调用。配置好 `.env` 后，仅在确认要访问真实服务时显式运行以下命令。

```powershell
python -m pytest -v tests/integration/test_llm_live.py --run-llm-live
```

[开发进度](docs/PROGRESS.md) · [协作规范](AGENTS.md)
