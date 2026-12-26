"""MicroSRE 命令行入口。"""

from importlib.metadata import version
from typing import Annotated

import typer

from microsre.agent.loop import AgentLoop
from microsre.agent.prompts import build_system_prompt
from microsre.cli.display import format_answer, format_model_error, show_trace
from microsre.config import load_llm_settings, resolve_max_steps
from microsre.llm.exceptions import LLMConfigurationError, LLMError, LLMInvalidResponseError
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.tools.demo import DemoToolset
from microsre.tools.toolset import collect_tools

app = typer.Typer(add_completion=False, rich_markup_mode=None, pretty_exceptions_show_locals=False)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    show_version: Annotated[bool, typer.Option("--version", help="显示版本号并退出。")] = False,
) -> None:
    """MicroSRE 面向分布式微服务的智能故障诊断 Agent（早期开发中）。"""
    if show_version:
        typer.echo(f"MicroSRE {version('microsre')}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())


def _parse_steps(value: str) -> int:
    """在创建客户端之前拒绝无效轮数，不回显原始输入。"""
    try:
        steps = int(value) if value.isdecimal() else 0
    except ValueError:
        raise typer.BadParameter("轮数必须是正整数") from None
    if steps < 1:
        raise typer.BadParameter("轮数必须是正整数")
    return steps


@app.command()
def ask(
    question: Annotated[str, typer.Argument(metavar="问题", help="问题或故障现象。")],
    demo: Annotated[
        bool, typer.Option("--demo", help="使用本地模拟数据，仍会调用真实模型。")
    ] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="完成后展示工具记录、Token 用量和执行统计。")
    ] = False,
    max_steps: Annotated[
        int | None,
        typer.Option(
            "--max-steps",
            parser=_parse_steps,
            metavar="正整数",
            help="模型调用轮数上限，优先于 .env，默认 10 轮。",
        ),
    ] = None,
) -> None:
    """向模型提问，或用 --demo 调查模拟故障。"""
    if not question.strip():
        raise typer.BadParameter("问题不能为空或仅包含空白字符", param_hint="问题")

    try:
        steps = resolve_max_steps(max_steps)
        settings = load_llm_settings()
        tools = collect_tools([DemoToolset()]) if demo else ()
        if demo:
            typer.secho(
                "演示模式使用本地模拟数据，仍会调用真实模型，可能产生费用。",
                fg=typer.colors.YELLOW,
                err=True,
            )
        with OpenAICompatibleClient(settings=settings) as client:
            agent = AgentLoop(
                llm=client,
                tools=tools,
                max_steps=steps,
                max_retries=settings.max_retries,
                system_prompt=build_system_prompt(demo=demo),
            )
            result = agent.run(question.strip())

        if verbose:
            show_trace(result, {tool.name for tool in tools})
        if result.stop_reason == "max_steps":
            typer.echo(f"已达到最大轮数（{steps} 轮），调查未完成。", err=True)
            raise typer.Exit(3)
        answer = format_answer(result.final_answer or "")
        if not answer:
            raise LLMInvalidResponseError("模型未返回可显示的回答")
        typer.echo(answer)
    except LLMError as error:
        typer.echo(format_model_error(error), err=True)
        raise typer.Exit(2 if isinstance(error, LLMConfigurationError) else 1) from None
    except KeyboardInterrupt:
        typer.echo("用户已中断本次请求。", err=True)
        raise typer.Exit(130) from None
