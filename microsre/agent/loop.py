"""接收用户问题，为单次调查组装依赖并记录总耗时。"""

from time import monotonic

from microsre.agent.messages import AgentResult
from microsre.agent.runner import AgentRunner, AgentRunSpec
from microsre.agent.stats import ExecutionStats
from microsre.config.agent import AgentConfig
from microsre.context.manager import ContextManager
from microsre.diagnosis.evidence import EvidenceStore
from microsre.llm.base import LLMClient
from microsre.session.manager import SessionManager
from microsre.tools.registry import ToolRegistry


class AgentLoop:
    """管理调查生命周期，可复用客户端和工具，隔离每次运行的状态。"""

    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        config: AgentConfig,
        context_manager: ContextManager,
        *,
        runner: AgentRunner | None = None,
        session_manager: SessionManager | None = None,
    ) -> None:
        """接收已装配的运行依赖，配置加载与外部连接由调用方管理。"""
        if not isinstance(registry, ToolRegistry):
            raise TypeError("registry 必须是已装配的 ToolRegistry")
        self._config = config
        self._llm = llm.with_retry_options(max_retries=config.max_retries)
        self._registry = registry
        self._context_manager = context_manager
        self._runner = runner if runner is not None else AgentRunner()
        self._sessions = session_manager if session_manager is not None else SessionManager()

    def clear_session(self) -> None:
        """清空当前存储目录的会话、摘要与证据。"""
        self._sessions.clear()

    def run(self, question: str) -> AgentResult:
        """恢复历史，每次输入独立运行一次，仅在完整返回后提交本次交互。"""
        if not question.strip():
            raise ValueError("问题不能为空或仅包含空白字符")
        started = monotonic()
        session = self._sessions.get_or_create()
        stats = ExecutionStats()
        evidence = EvidenceStore(session.evidence)
        registry = self._registry.for_run(stats, evidence_store=evidence)
        config = self._config
        manager = self._context_manager.for_run(
            config=config,
            llm=self._llm,
            stats=stats,
            evidence_store=evidence,
            can_read_evidence=registry.can_read_evidence,
        )
        spec = AgentRunSpec(
            messages=manager.build_initial_messages(
                question,
                max_steps=config.max_steps,
                history=session.messages,
                summary=session.summary,
                summary_until=session.summary_until,
            ),
            llm=self._llm,
            registry=registry,
            context_manager=manager,
            max_steps=config.max_steps,
            stats=stats,
        )
        # 此时末条恰好是本次 user，前面的系统提示词和旧历史都不应再次写入。
        first_new = len(spec.messages) - 1
        result = self._runner.run(spec)
        session.messages.extend(result.messages[first_new:])
        session.evidence = evidence.export()
        session.summary = manager.summary
        session.summary_until = manager.summary_until
        self._sessions.save(session)
        result.stats.elapsed_seconds = monotonic() - started
        return result
