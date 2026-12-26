# MicroSRE

MicroSRE 是面向分布式微服务的智能故障诊断 Agent。项目目标是让大模型按需调用只读工具，关联监控指标、分布式调用链和日志，生成附有证据的故障诊断报告。

**当前 CLI 仅支持查看帮助和版本。** [Agent Loop](docs/ARCHITECTURE.md) 已支持在离线测试中执行多轮工具调用。支付服务排查示例使用模拟模型和日志，无需 API Key 或监控服务。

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

[开发进度](docs/PROGRESS.md) · [协作规范](AGENTS.md)
