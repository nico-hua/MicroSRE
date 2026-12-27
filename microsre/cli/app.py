"""MicroSRE 命令行入口。"""

from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import version
from typing import Annotated

import typer

from microsre.agent.loop import AgentLoop
from microsre.agent.prompts import build_system_prompt
from microsre.cli.display import format_answer, format_model_error, show_trace
from microsre.config import ToolConfigurationError, load_llm_settings, resolve_max_steps
from microsre.llm.exceptions import LLMConfigurationError, LLMError, LLMInvalidResponseError
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.tools.loader import ToolLoadError, load_tool_registry
from microsre.tools.registry import ToolRegistry

app = typer.Typer(add_completion=False, rich_markup_mode=None, pretty_exceptions_show_locals=False)
tools_app = typer.Typer(help="查看当前目录启用的系统和数据源工具。", no_args_is_help=True)
app.add_typer(tools_app, name="tools")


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


@contextmanager
def _load_registry() -> Iterator[ToolRegistry]:
    """统一管理命令所用的工具连接，区分配置、服务和中断错误。"""
    try:
        with load_tool_registry() as registry:
            yield registry
    except ToolConfigurationError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    except ToolLoadError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        typer.echo("用户已中断本次请求。", err=True)
        raise typer.Exit(130) from None


@tools_app.command("list")
def list_tools() -> None:
    """按注册顺序列出工具名称和描述，无需模型配置。"""
    with _load_registry() as registry:
        definitions = registry.get_definitions()
    if not definitions:
        typer.echo("未启用任何工具。")
    for definition in definitions:
        typer.echo(f"{definition['name']}  {definition['description']}")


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
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="展示工具记录、Token 用量、上下文预算和执行统计。"),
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
    """使用当前启用的工具向真实模型提问或调查故障。"""
    if not question.strip():
        raise typer.BadParameter("问题不能为空或仅包含空白字符", param_hint="问题")

    try:
        with _load_registry() as registry:
            steps = resolve_max_steps(max_steps)
            settings = load_llm_settings()
            threshold = settings.tool_result_compression_threshold_tokens
            with OpenAICompatibleClient(settings=settings) as client:
                agent = AgentLoop(
                    llm=client,
                    registry=registry,
                    # 当前 ask 只向终端输出文本，暂不让模型提交报告或请求用户交互。
                    terminal_tools_enabled=False,
                    max_steps=steps,
                    system_prompt=build_system_prompt(
                        steps,
                        evidence_enabled=registry.evidence_enabled,
                        compression_enabled=threshold is not None,
                        history_compaction_enabled=settings.history_compaction_enabled,
                    ),
                    context_budget=settings.context_budget,
                    tool_result_compression_threshold_tokens=threshold,
                    history_compaction_enabled=settings.history_compaction_enabled,
                    summary_max_tokens=settings.summary_max_tokens,
                    recent_history_ratio=settings.recent_history_ratio,
                )
                result = agent.run(question.strip())

        if verbose:
            show_trace(
                result, set(registry.list_names()), evidence_enabled=registry.evidence_enabled
            )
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
