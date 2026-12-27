"""在一次调查的独立状态上执行同步的模型决策与工具反馈循环。"""

from dataclasses import dataclass

from pydantic import JsonValue

from microsre.agent.messages import AgentResult, Message, StopReason
from microsre.agent.stats import ExecutionStats
from microsre.context.manager import ContextManager
from microsre.llm.base import LLMClient
from microsre.llm.exceptions import LLMError
from microsre.tools.registry import ToolRegistry


@dataclass(frozen=True, slots=True, repr=False)
class AgentRunSpec:
    """一次调查的输入与依赖。历史、注册器、上下文和统计仅在本次调查内使用。"""

    messages: list[Message]
    llm: LLMClient
    registry: ToolRegistry
    context_manager: ContextManager
    max_steps: int
    stats: ExecutionStats


class AgentRunner:
    """推进一次调查的逻辑轮次，保留完整交互顺序及按序回填的工具结果。"""

    def run(self, spec: AgentRunSpec) -> AgentResult:
        """每轮决策后完整回填工具结果，直到直接回答、终止调用或轮数用尽。"""
        messages, stats = spec.messages, spec.stats
        reason: StopReason = "max_steps"
        output: JsonValue = None
        for round_number in range(1, spec.max_steps + 1):
            context = spec.context_manager.build(messages, spec.registry.get_definitions())
            try:
                decision = spec.llm.chat_with_retry(context.messages, context.tools)
            except LLMError as exc:
                stats.record_round(context.stats, attempts=exc.attempts, usage=None)
                raise

            assistant = decision.message
            if assistant.role != "assistant":
                raise ValueError("模型必须返回 assistant 消息")
            stats.record_round(context.stats, attempts=decision.attempts, usage=assistant.usage)
            if not assistant.tool_calls:
                messages.append(assistant)
                reason, output = "final_answer", assistant.content
                break

            # 末轮仍完整执行和回填。没有下一次 build 时，这批结果不会进入输入统计。
            results = spec.registry.execute_for_step(
                assistant.tool_calls, round_number=round_number
            )
            action = spec.registry.terminal_action(assistant.tool_calls)
            messages.append(assistant.terminal_record(results) if action else assistant)
            messages.extend(spec.context_manager.build_tool_messages(assistant.tool_calls, results))
            if action is not None:
                # 终止调用仅能单独成功。混合批次已被整批拒绝，每项都有相同的安全错误。
                outcome = results[0]
                if outcome.status == "error":
                    reason, output = "terminal_error", outcome.error
                else:
                    reason, output = action, outcome.result
                break

        result = AgentResult.from_run(messages, stats, reason, output)
        result._evidence_store = spec.registry.evidence_store
        return result
