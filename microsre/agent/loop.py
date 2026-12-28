"""编排单次输入的会话加载、模型执行与提交。"""

from microsre.agent.messages import AgentResult
from microsre.agent.runner import AgentRunner
from microsre.context.manager import ContextManager
from microsre.llm.base import LLMClient
from microsre.session.manager import SessionManager
from microsre.tools.registry import ToolRegistry


class AgentLoop:
    """复用应用依赖，每次输入独立执行，只在正常结束后保存完整会话。"""

    def __init__(
        self,
        *,
        llm: LLMClient,
        registry: ToolRegistry,
        context_manager: ContextManager,
        session_manager: SessionManager,
    ) -> None:
        """接收已装配的客户端、工具、上下文和本地会话存储。"""
        self._llm = llm
        self._registry = registry
        self._context_manager = context_manager
        self._sessions = session_manager

    def clear_session(self) -> None:
        """清空当前存储目录的会话、摘要与证据。"""
        self._sessions.clear()

    def run(self, question: str) -> AgentResult:
        """调查失败时不写回会话，保存失败也不重新执行工具。"""
        if not question.strip():
            raise ValueError("问题不能为空或仅包含空白字符")
        session = self._sessions.get_or_create()
        context = self._context_manager.for_run(session, question, self._registry.list_names())
        registry = self._registry.for_run(evidence_store=context.evidence_store)
        runner = AgentRunner(llm=self._llm, registry=registry, max_steps=context.config.max_steps)
        result = runner.run(context)
        self._sessions.save(context.to_session())
        return result
