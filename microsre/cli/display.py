"""在命令行展示最终回答、脱敏调用记录和执行统计。"""

import re
from typing import get_args

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from microsre.agent.messages import AgentResult, ToolCall, ToolResult
from microsre.config import CONFIG_KEYS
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
from microsre.tools.builtin.data import ServiceName


def format_model_error(error: LLMError) -> str:
    """将异常类型映射为安全提示，避免回显服务响应或其他敏感内容。"""
    if isinstance(error, LLMConfigurationError):
        keys = "、".join(key for key in CONFIG_KEYS if key in str(error))
        if keys:
            return f"配置错误，请检查当前目录 .env 中的 {keys}。"
        return "配置错误，请检查当前目录的 .env 文件。"
    return {
        LLMAuthenticationError: "模型认证失败，请检查密钥和访问权限。",
        LLMConnectionError: "无法连接模型服务，请检查服务地址和网络。",
        LLMTimeoutError: "模型请求超时，请检查服务状态或调整 LLM_TIMEOUT_SECONDS。",
        LLMRateLimitError: "模型服务限流或额度不足，请稍后再试或检查额度。",
        LLMServiceError: "模型服务请求失败，请检查模型名称与服务状态。",
        LLMInvalidResponseError: "模型响应无效，请检查服务的协议兼容性。",
        LLMUnsupportedToolError: "模型返回了不支持的工具调用协议。",
    }.get(type(error), "模型调用失败，请检查服务配置。")


def format_answer(answer: str) -> str:
    """移除常见的推理片段、终端控制符和显式凭据，保留回答的换行。"""
    text = Text.from_ansi(answer).plain
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
    text = re.sub(r"(?is)<(think|analysis)>.*?(?:</\1>|\Z)", "", text)
    # 保留字段名以便说明配置，带引号的值可能有空格，必须整体遮盖。
    text = re.sub(
        r"""(?ai)(\b[\w-]*(?:api[ _-]?key|token|password|secret)["']?[ \t]*[:=][ \t]*"""
        r"""|\bbearer[ \t]+)(?:"[^"\n]*"|'[^'\n]*'|[^\s,}]+)""",
        r"\1[已隐藏]",
        text,
    )
    return re.sub(r"(?a)\bsk-[a-zA-Z0-9_-]{8,}", "[已隐藏]", text).strip()


def _argument_summary(call: ToolCall) -> str:
    """只允许展示已知服务名与有限的查询范围，避免直接输出模型提供的字典。"""
    args = call.arguments
    parts = []
    if args.get("service") in get_args(ServiceName):
        parts.append(f"service={args['service']}")
    for key, maximum in (("window_minutes", 60), ("limit", 100)):
        value = args.get(key)
        if type(value) is int and 1 <= value <= maximum:
            parts.append(f"{key}={value}")
    if len(parts) < len(args):
        parts.append("其余已隐藏")
    return " ".join(parts) or "—"


def _status(result: ToolResult | None) -> Text:
    """只展示执行状态和已知的错误类型，不输出工具原文。"""
    if result is None:
        return Text("未回填", style="yellow")
    if result.status == "success":
        return Text("成功", style="green")
    return Text(f"失败 ({result.error_code})", style="red")


def _token_count(count: int | None) -> str:
    """区分模型未报告的 Token 数和明确报告的零。"""
    return "未知" if count is None else str(count)


def show_trace(result: AgentResult, tool_names: set[str]) -> None:
    """调查结束后将脱敏记录和执行循环的统计写入标准错误。"""
    console = Console(stderr=True, markup=False, highlight=False)
    table = Table(box=box.SIMPLE, header_style="bold cyan", padding=(0, 1))
    for label in ("序号", "工具", "参数摘要", "状态"):
        table.add_column(label)

    for index, message in enumerate(result.messages):
        if not message.tool_calls:
            continue
        # ID 只在同一轮内唯一。取该轮紧随其后的结果，按 ID 配对、按请求顺序展示。
        batch = result.messages[index + 1 : index + 1 + len(message.tool_calls)]
        results = {
            item.tool_result.tool_call_id: item.tool_result
            for item in batch
            if item.tool_result is not None
        }
        for call in message.tool_calls:
            table.add_row(
                str(table.row_count + 1),
                call.name if call.name in tool_names else "未知工具",
                _argument_summary(call),
                _status(results.get(call.tool_call_id)),
            )
    if table.row_count:
        console.print(table)

    stats = result.stats
    usage = stats.usage
    console.print(
        f"模型调用次数 {stats.model_call_count} 轮    模型总请求次数 {stats.model_request_count}"
        f"    重试次数 {stats.retry_count}"
    )
    console.print(
        f"工具调用次数 {stats.tool_call_count}（请求）    工具执行次数 {stats.tool_execution_count}"
    )
    console.print(
        f"输入 Token {_token_count(usage.prompt_tokens)}    "
        f"输出 Token {_token_count(usage.completion_tokens)}    "
        f"总 Token {_token_count(usage.total_tokens)}"
    )
    if not stats.usage_complete:
        console.print("Token 用量不完整，仅统计模型服务已报告的数据。")
    console.print(f"总耗时 {stats.elapsed_seconds:.2f} 秒    停止原因 {result.stop_reason}")
