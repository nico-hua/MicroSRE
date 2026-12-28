"""在命令行展示最终回答、脱敏调用记录和执行统计。"""

import re
from collections import Counter

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from microsre.agent.messages import AgentResult, ToolCall, ToolResult
from microsre.agent.stats import ExecutionStats, TokenUsage
from microsre.config import CONFIG_KEYS
from microsre.diagnosis.evidence import EVIDENCE_ID_PATTERN
from microsre.llm.exceptions import (
    ContextWindowExceededError,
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
from microsre.tools.builtin.read_evidence import ReadEvidence


def format_model_error(error: LLMError) -> str:
    """将异常类型映射为安全提示，避免回显服务响应或其他敏感内容。"""
    if isinstance(error, LLMConfigurationError):
        keys = "、".join(key for key in CONFIG_KEYS if key in str(error))
        if keys:
            return f"配置错误，请检查当前目录 .env 中的 {keys}。"
        return "配置错误，请检查当前目录的 .env 文件。"
    return {
        ContextWindowExceededError: "上下文超出预算，请缩小调查范围或检查窗口和摘要配置。",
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


def format_result(result: AgentResult) -> str:
    """渲染已校验的业务输出，不读取工具参数或等待用户输入。"""
    if result.clarification is not None:
        request = result.clarification
        lines = [request.question]
        lines.extend(f"{index}. {option}" for index, option in enumerate(request.options, 1))
        lines.append("请用下一次 ask 输入选项编号或补充说明。")
        return format_answer("\n".join(lines))
    report = result.report
    if report is None:
        return format_answer(result.final_answer or "")
    assessment = {
        "anomaly_detected": "发现异常",
        "no_anomaly_observed": "调查范围内未观察到异常",
        "insufficient_evidence": "证据不足",
    }[report.assessment]
    lines = [f"诊断报告 · {assessment}", report.summary]
    if report.affected_services:
        lines.append("受影响服务：" + "、".join(report.affected_services))
    for fact in report.findings:
        lines.append(f"事实：{fact.description} [{', '.join(fact.evidence_ids)}]")
    for index, cause in enumerate(report.hypotheses, 1):
        lines.append(f"候选根因 {index}：{cause.description}")
        for label, claims in (
            ("支持", cause.supporting_evidence),
            ("反驳", cause.counter_evidence),
        ):
            for claim in claims:
                lines.append(f"  {label}：{claim.description} [{', '.join(claim.evidence_ids)}]")
    for step in report.propagation:
        lines.append(
            f"传播：{step.source} → {step.target}，{step.description} "
            f"[{', '.join(step.evidence_ids)}]"
        )
    lines.extend(f"待确认：{item}" for item in report.pending_checks)
    lines.extend(f"建议：{item}" for item in report.recommendations)
    return format_answer("\n".join(lines))


def _tool_label(name: str, tool_names: set[str]) -> str:
    """工具名来自模型请求，只允许展示本次已注册的名称。"""
    return name if name in tool_names else "未知工具"


def _argument_summary(call: ToolCall) -> str:
    """只显示有界的数量限制，隐藏自由文本和其他未经确认的参数。"""
    args = call.arguments
    parts = []
    limit = args.get("limit")
    if type(limit) is int and 1 <= limit <= 100:
        parts.append(f"limit={limit}")
    if len(parts) < len(args):
        parts.append("其余已隐藏")
    return " ".join(parts) or "—"


def _status(result: ToolResult | None, *, reading_evidence: bool) -> Text:
    """仅展示执行状态、已知错误分类和成功保存或读取的证据编号。"""
    if result is None:
        return Text("未回填", style="yellow")
    if result.status == "error":
        return Text(f"失败 ({result.error_code})", style="red")
    # 读取不会产生新编号。只信任本地读取工具确认的编号，不回显模型输入。
    evidence_id: object = result.evidence_id
    if reading_evidence and isinstance(result.result, dict):
        evidence_id = result.result.get("evidence_id")
    if isinstance(evidence_id, str) and re.fullmatch(EVIDENCE_ID_PATTERN, evidence_id):
        return Text(f"成功（{evidence_id}）", style="green")
    return Text("成功", style="green")


def _token_count(count: int | None) -> str:
    """区分模型未报告的 Token 数和明确报告的零。"""
    return "未知" if count is None else str(count)


def _format_usage(usage: TokenUsage) -> str:
    """服务端报告的三项用量独立展示，缺项不通过其他值推算。"""
    return (
        f"输入 Token {_token_count(usage.prompt_tokens)}    "
        f"输出 Token {_token_count(usage.completion_tokens)}    "
        f"总 Token {_token_count(usage.total_tokens)}"
    )


def _show_budget(console: Console, stats: ExecutionStats) -> None:
    """仅在启用预算时展示估算使用率峰值和各类预警轮数。"""
    peak = stats.peak_budget_round
    if peak is None or peak.budget is None:
        return
    budget = peak.budget
    balance = (
        f"超出 {budget.exceeded_tokens}"
        if budget.status == "exceeded"
        else f"剩余 {budget.remaining_tokens}"
    )
    console.print(
        f"可用输入预算 {budget.input_budget_tokens} Token"
        f"    估算使用率峰值 {budget.usage_ratio:.1%}（第 {peak.round_number} 轮）"
    )
    console.print(
        f"峰值轮{balance} Token    预警 {stats.warning_rounds} 轮"
        f"    超出预算 {stats.exceeded_rounds} 轮"
    )


def _show_context(
    console: Console, stats: ExecutionStats, tool_names: set[str], current_names: set[str]
) -> None:
    """逐轮对照本地估算和服务端用量，并展示估算输入峰值轮的工具结果构成。"""
    peak = stats.peak_context
    if peak is None:
        return

    show_summary = any(row.summary_tokens for row in stats.context_rounds)
    table = Table(
        title="逐轮上下文（Token，除实际输入外均为估算）",
        box=box.SIMPLE,
        header_style="bold cyan",
        collapse_padding=True,
        pad_edge=False,
    )
    for label in (
        "轮次",
        "System",
        "User",
        "Assistant",
        *(("摘要",) if show_summary else ()),
        "工具定义",
        "工具结果",
        "估算输入",
        "实际输入",
    ):
        table.add_column(label, justify="right")
    for row in stats.context_rounds:
        table.add_row(
            str(row.round_number),
            str(row.system_tokens),
            str(row.user_tokens),
            str(row.assistant_tokens),
            *((str(row.summary_tokens),) if show_summary else ()),
            str(row.tool_definition_tokens),
            str(row.tool_result_tokens),
            str(row.estimated_input_tokens),
            _token_count(row.usage.prompt_tokens),
        )
    console.print(table)
    console.print(
        f"估算输入峰值 {peak.estimated_input_tokens}（第 {peak.round_number} 轮）"
        f"    峰值轮工具结果占估算输入 {peak.tool_result_ratio:.1%}"
    )

    # 多个未注册名称共用一个展示项，仍保留它们贡献的全部 Token。
    counts: Counter[str] = Counter()
    for name, tokens in peak.tool_result_tokens_by_name.items():
        label = _tool_label(name, tool_names) if name in current_names else "历史工具结果"
        counts[label] += tokens
    if counts:
        details = "    ".join(f"{label} {tokens}" for label, tokens in counts.most_common())
        console.print(f"峰值轮工具结果（估算 Token）  {details}")
    console.print(
        f"按轮累计估算输入 {stats.cumulative_estimated_input_tokens}"
        f"    实际输入峰值 {_token_count(stats.peak_reported_input_tokens)}（仅计服务端已报告值）"
    )
    console.print(f"工具结果压缩（本地估算）    按轮累计展示 {stats.compressed_result_count} 次")
    console.print(
        f"压缩前 {stats.cumulative_estimated_input_tokens_before_compression} Token"
        f"    压缩后 {stats.cumulative_estimated_input_tokens} Token"
        f"    节省 {stats.saved_tokens} Token（{stats.savings_ratio:.1%}）"
    )


def show_trace(result: AgentResult, tool_names: set[str]) -> None:
    """调查结束后将脱敏记录和执行循环的统计写入标准错误。"""
    # 显式工具清单可能未列出调查时补入的读取工具。
    tool_names = tool_names | {ReadEvidence.name}
    console = Console(stderr=True, markup=False, highlight=False)
    table = Table(box=box.SIMPLE, header_style="bold cyan", padding=(0, 1))
    for label in ("序号", "工具", "参数摘要", "状态"):
        table.add_column(label)

    # 新输入之后才是本次调用，历史中的调用 ID 可能被重复使用。
    start = next(
        (i for i in reversed(range(len(result.messages))) if result.messages[i].role == "user"), 0
    )
    current_names = set()
    for index, message in enumerate(result.messages[start:], start):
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
            name = _tool_label(call.name, tool_names)
            current_names.add(name)
            table.add_row(
                str(table.row_count + 1),
                name,
                _argument_summary(call),
                _status(
                    results.get(call.tool_call_id),
                    reading_evidence=name == ReadEvidence.name,
                ),
            )
    if table.row_count:
        console.print(table)

    stats = result.stats
    _show_context(console, stats, tool_names, current_names)
    _show_budget(console, stats)
    model = "主模型" if stats.summary_request_count else "模型"
    console.print(
        f"{model}调用次数 {stats.model_call_count} 轮"
        f"    {model}总请求次数 {stats.model_request_count}"
        f"    重试次数 {stats.retry_count}"
    )
    console.print(
        f"工具调用次数 {stats.tool_call_count}（请求）    工具执行次数 {stats.tool_execution_count}"
    )
    if stats.summary_request_count:
        console.print(
            f"历史压缩 {stats.history_compaction_count} 次"
            f"    摘要模型请求次数 {stats.summary_request_count}"
            f"    摘要重试次数 {stats.summary_retry_count}"
        )
        missing = "" if stats.summary_usage_complete else "，缺报"
        console.print(f"摘要额外用量（服务端{missing}）    {_format_usage(stats.summary_usage)}")
        console.print(f"调查总用量（含摘要）    {_format_usage(stats.usage)}")
    else:
        console.print(_format_usage(stats.usage))
    if not stats.usage_complete:
        console.print("Token 用量不完整，仅统计模型服务已报告的数据。")
    console.print(f"总耗时 {stats.elapsed_seconds:.2f} 秒    停止原因 {result.stop_reason}")
