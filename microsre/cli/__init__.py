"""为模块入口和控制台命令导出同一个 Typer 应用。"""

from microsre.cli.app import app

__all__ = ["app"]
