"""在一次调查的独立状态上执行同步的模型决策与工具反馈循环。"""

from dataclasses import dataclass

from microsre.agent.messages import AgentResult, Message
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
        """每轮构建一次输入、获取一次决策，直至模型给出回答或轮数用尽。"""
        messages, stats = spec.messages, spec.stats
        final_answer = None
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
            messages.append(assistant)
            if not assistant.tool_calls:
                final_answer = assistant.content
                break

            # 末轮仍完整执行和回填。没有下一次 build 时，这批结果不会进入输入统计。
            results = spec.registry.execute_for_step(
                assistant.tool_calls, round_number=round_number
            )
            messages.extend(spec.context_manager.build_tool_messages(assistant.tool_calls, results))

        result = AgentResult(
            final_answer=final_answer,
            messages=messages,
            model_call_count=stats.model_call_count,
            tool_call_count=stats.tool_call_count,
            stop_reason="final_answer" if final_answer is not None else "max_steps",
            stats=stats,
        )
        result._evidence_store = spec.registry.evidence_store
        return result
