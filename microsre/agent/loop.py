"""编排单次用户输入，负责加载会话及提交完整执行结果。"""

from microsre.agent.messages import AgentResult, Message
from microsre.agent.runner import AgentRunner, AgentRunResult, AgentRunSpec
from microsre.config.agent import AgentConfig
from microsre.session.manager import SessionManager
from microsre.session.session import Session


class AgentLoop:
    """复用执行器，每条输入只执行一次，异常时不提交未完成的会话。"""

    def __init__(
        self,
        *,
        runner: AgentRunner,
        session_manager: SessionManager,
        config: AgentConfig,
    ) -> None:
        """注入应用已装配的执行器、会话存储及运行配置。"""
        self._runner = runner
        self._sessions = session_manager
        self._config = config

    def clear_session(self) -> None:
        """清空当前存储目录的会话、摘要与证据。"""
        self._sessions.clear()

    def run(self, question: str) -> AgentResult:
        """原样传递用户输入，正常完成后保存会话，只向上层返回业务结果。"""
        if not question.strip():
            raise ValueError("问题不能为空或仅包含空白字符")
        session = self._sessions.get_or_create()
        spec = AgentRunSpec(
            session=session,
            user_message=Message(role="user", content=question),
            max_steps=self._config.max_steps,
        )
        completed = self._runner.run(spec)
        self._persist_completed_run(session, completed)
        return completed.result

    def _persist_completed_run(self, session: Session, completed: AgentRunResult) -> None:
        """保留创建时间与读取时的版本指纹。消息只追加增量，证据替换为完整快照。"""
        updated = session.model_copy(
            update={
                "messages": [*session.messages, *completed.new_messages],
                "summary": completed.summary,
                "summary_until": completed.summary_until,
                "evidence": list(completed.evidence),
            }
        )
        self._sessions.save(updated)
