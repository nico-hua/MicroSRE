"""MicroSRE 命令行入口。"""

from importlib.metadata import version
from time import perf_counter
from typing import Annotated

import typer

from microsre.agent.loop import AgentLoop
from microsre.config import resolve_max_steps
from microsre.display import format_answer, show_trace
from microsre.llm.exceptions import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMConnectionError,
    LLMError,
    LLMInvalidResponseError,
    LLMRateLimitError,
    LLMServiceError,
    LLMTimeoutError,
    LLMUnsupportedToolError,
)
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.prompts import build_system_prompt
from microsre.tools.demo import create_demo_tools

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


def _model_error(error: LLMError) -> str:
    """将异常类型映射为安全提示，避免回显服务响应或其他敏感内容。"""
    if isinstance(error, LLMConfigurationError):
        if "AGENT_MAX_STEPS" in str(error):
            return "配置错误，请检查当前目录 .env 中的 AGENT_MAX_STEPS，轮数必须是正整数。"
        return (
            "模型配置错误，请检查当前目录 .env 中的 LLM_API_KEY、LLM_BASE_URL、"
            "LLM_MODEL 和 LLM_TIMEOUT_SECONDS。"
        )
    return {
        LLMAuthenticationError: "模型认证失败，请检查密钥和访问权限。",
        LLMConnectionError: "无法连接模型服务，请检查服务地址和网络。",
        LLMTimeoutError: "模型请求超时，请检查服务状态或调整 LLM_TIMEOUT_SECONDS。",
        LLMRateLimitError: "模型服务限流或额度不足，请稍后再试或检查额度。",
        LLMServiceError: "模型服务请求失败，请检查模型名称与服务状态。",
        LLMInvalidResponseError: "模型响应无效，请检查服务的协议兼容性。",
        LLMUnsupportedToolError: "模型返回了不支持的工具调用协议。",
    }.get(type(error), "模型调用失败，请检查服务配置。")


@app.command()
def ask(
    question: Annotated[str, typer.Argument(metavar="问题", help="问题或故障现象。")],
    demo: Annotated[
        bool, typer.Option("--demo", help="使用本地模拟数据，仍会调用真实模型。")
    ] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="完成后展示工具调用记录和统计。")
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

    started = perf_counter()
    try:
        steps = resolve_max_steps(max_steps)
        tools = create_demo_tools() if demo else ()
        if demo:
            typer.secho(
                "演示模式使用本地模拟数据，仍会调用真实模型，可能产生费用。",
                fg=typer.colors.YELLOW,
                err=True,
            )
        with OpenAICompatibleClient() as client:
            agent = AgentLoop(
                llm=client,
                tools=tools,
                max_steps=steps,
                system_prompt=build_system_prompt(demo=demo),
            )
            result = agent.run(question.strip())

        if verbose:
            show_trace(result, perf_counter() - started, {tool.name for tool in tools})
        if result.final_answer is None:
            typer.echo(f"已达到最大轮数（{steps} 轮），调查未完成。", err=True)
            raise typer.Exit(3)
        answer = format_answer(result.final_answer)
        if not answer:
            raise LLMInvalidResponseError("模型未返回可显示的回答")
        typer.echo(answer)
    except LLMError as error:
        typer.echo(_model_error(error), err=True)
        raise typer.Exit(2 if isinstance(error, LLMConfigurationError) else 1) from None
    except KeyboardInterrupt:
        typer.echo("用户已中断本次请求。", err=True)
        raise typer.Exit(130) from None
