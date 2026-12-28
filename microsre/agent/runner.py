"""同步推进 ReAct 循环，所有可变执行状态只属于本次用户输入。"""

from dataclasses import dataclass

from microsre.agent.messages import (
    TERMINAL_RECEIPTS,
    AgentResult,
    Message,
    TerminalAction,
    ToolResult,
)
from microsre.context.compactor import InvestigationSummary
from microsre.context.manager import ContextManager, EstimateCache
from microsre.diagnosis.evidence import Evidence, EvidenceStore
from microsre.llm.base import LLMClient
from microsre.session.session import Session
from microsre.tools.registry import ToolRegistry, ToolRunState


@dataclass(frozen=True, slots=True, repr=False)
class AgentRunSpec:
    """单次执行的只读输入。会话只提供既有历史、摘要和证据。"""

    session: Session
    user_message: Message
    max_steps: int

    def __post_init__(self) -> None:
        """禁止把其他角色的消息当作用户输入，轮数必须为正整数。"""
        if not isinstance(self.user_message, Message) or self.user_message.role != "user":
            raise ValueError("user_message 必须为 user 消息")
        if type(self.max_steps) is not int or self.max_steps < 1:
            raise ValueError("max_steps 必须为正整数")


@dataclass(frozen=True, slots=True, repr=False)
class AgentRunResult:
    """供 AgentLoop 提交的内部结果。消息为本次增量，摘要及证据为最新会话状态。"""

    result: AgentResult
    new_messages: tuple[Message, ...]
    summary: InvestigationSummary | None
    summary_until: int
    evidence: tuple[Evidence, ...]


def _tool_batch(
    assistant: Message, results: list[ToolResult], action: TerminalAction | None
) -> tuple[list[Message], AgentResult | None]:
    """核对整批调用再构造历史。终止请求只记录校验后的参数和精简回执。"""
    calls = assistant.tool_calls
    if not calls or [call.tool_call_id for call in calls] != [r.tool_call_id for r in results]:
        raise ValueError("工具请求与结果不匹配")
    outcome = None
    batch = [assistant.terminal_record(results) if action else assistant]
    for result in results:
        if action is not None and result.status == "success":
            if len(calls) != 1 or calls[0].name != action:
                raise ValueError("终止工具必须单独调用")
            # 先取出完整业务输出，短回执只用于历史，不替换注册器的原始结果。
            outcome = AgentResult.from_run(action, result.result)
            result = result.model_copy(update={"result": TERMINAL_RECEIPTS[action]})
        batch.append(Message(role="tool", tool_result=result))
    return batch, outcome


class AgentRunner:
    """共享固定依赖，按本次输入的轮数限制执行模型决策及工具调用。"""

    def __init__(
        self, *, llm: LLMClient, registry: ToolRegistry, context_manager: ContextManager
    ) -> None:
        """复用模型、已注册工具与上下文管理器。"""
        self._llm = llm
        self._registry = registry
        self._context = context_manager

    def run(self, spec: AgentRunSpec) -> AgentRunResult:
        """每轮更新摘要及增量历史，末轮也须完整回填工具结果。"""
        session = spec.session
        new_messages = [spec.user_message.model_copy(deep=True)]
        state = ToolRunState(evidence_store=EvidenceStore(session.evidence))
        summary, summary_until = session.summary, session.summary_until
        definitions = self._registry.get_definitions()
        cache = EstimateCache()

        for step in range(1, spec.max_steps + 1):
            context = self._context.build(
                history=session.messages,
                new_messages=new_messages,
                tools=definitions,
                summary=summary,
                summary_until=summary_until,
                evidence_ids=state.evidence_store.ids(),
                max_steps=spec.max_steps,
                cache=cache,
            )
            summary, summary_until = context.summary, context.summary_until
            assistant = self._llm.chat_with_retry(context.messages, context.tools)
            if assistant.role != "assistant":
                raise ValueError("模型必须返回 assistant 消息")
            calls = assistant.tool_calls
            if not calls:
                result = AgentResult.from_run("final_answer", assistant.content)
                new_messages.append(Message(role="assistant", content=result.final_answer))
                break

            results = self._registry.execute_for_step(calls, round_number=step, state=state)
            action = self._registry.terminal_action(calls)
            batch, outcome = _tool_batch(assistant, results, action)
            new_messages.extend(batch)
            if outcome is not None:
                result = outcome
                break
        else:
            result = AgentResult(stop_reason="max_steps")
        return AgentRunResult(
            result=result,
            new_messages=tuple(new_messages),
            summary=summary,
            summary_until=summary_until,
            evidence=tuple(state.evidence_store.export()),
        )
