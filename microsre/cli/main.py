"""命令行只负责启动本地服务。"""

import argparse
import sys
from collections.abc import Sequence

from microsre.cli.application import Application
from microsre.config import ToolConfigurationError, load_config
from microsre.llm.exceptions import LLMConfigurationError
from microsre.tools.loader import ToolLoadError


def main(argv: Sequence[str] | None = None) -> int:
    """先校验完整配置，再启动服务。异常只输出安全提示。"""
    parser = argparse.ArgumentParser(prog="microsre", description="MicroSRE 微服务故障诊断服务")
    parser.add_argument("command", choices=["start"], help="启动 HTTP 服务")
    parser.parse_args(argv)
    try:
        config = load_config()
        Application(config).start()
    except (LLMConfigurationError, ToolConfigurationError) as exc:
        print(f"配置错误，{exc}", file=sys.stderr)
        return 2
    except ToolLoadError:
        print("工具初始化失败，请检查 tools.toml 和数据源连接。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("服务启动或运行失败，请检查监听地址和服务配置。", file=sys.stderr)
        return 1
    return 0
