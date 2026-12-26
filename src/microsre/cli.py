"""MicroSRE 命令行入口。"""

from importlib.metadata import version
from typing import Annotated

import typer

app = typer.Typer(add_completion=False, rich_markup_mode=None)


@app.command()
def main(
    ctx: typer.Context,
    show_version: Annotated[bool, typer.Option("--version", help="显示版本号并退出。")] = False,
) -> None:
    """MicroSRE 面向分布式微服务的智能故障诊断 Agent（早期开发中）。"""
    if show_version:
        typer.echo(f"MicroSRE {version('microsre')}")
    else:
        typer.echo(ctx.get_help())
