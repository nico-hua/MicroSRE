"""推进一次输入的同步 ReAct 循环。"""

from microsre.agent.messages import AgentResult
from microsre.context.manager import ContextManager
from microsre.llm.base import LLMClient
from microsre.tools.registry import ToolRegistry


class AgentRunner:
    """在轮数限制内反复获取模型决策并执行工具批次。"""

    def __init__(self, *, llm: LLMClient, registry: ToolRegistry, max_steps: int) -> None:
        """使用本次请求的工具状态，复用应用级模型连接。"""
        self._llm = llm
        self._registry = registry
        self._max_steps = max_steps

    def run(self, context: ContextManager) -> AgentResult:
        """工具结果先完整回填，成功的终止动作即使在末轮也优先返回。"""
        definitions = self._registry.get_definitions()
        for step in range(1, self._max_steps + 1):
            request = context.build(definitions)
            assistant = self._llm.chat_with_retry(request.messages, request.tools)
            if assistant.role != "assistant":
                raise ValueError("模型必须返回 assistant 消息")
            calls = assistant.tool_calls
            if not calls:
                result = AgentResult.from_run("final_answer", assistant.content)
                context.append_assistant(
                    assistant.model_copy(update={"content": result.final_answer})
                )
                return result

            results = self._registry.execute_for_step(calls, round_number=step)
            action = self._registry.terminal_action(calls)
            context.append_tool_batch(assistant, results, action)
            if action is not None and results[0].status == "success":
                return AgentResult.from_run(action, results[0].result)
        return AgentResult(stop_reason="max_steps")
