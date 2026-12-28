"""应用级资源由同一个同步上下文创建并逆序释放。"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from microsre.agent.loop import AgentLoop
from microsre.agent.runner import AgentRunner
from microsre.api.app import create_app
from microsre.config import AppConfig
from microsre.context.compactor import HistoryCompactor
from microsre.context.manager import ContextManager
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.session.manager import SessionManager
from microsre.tools.compression import ToolResultCompressor
from microsre.tools.loader import load_tool_registry


class Application:
    """持有启动配置，整个服务进程共用客户端、工具清单和会话目录。"""

    def __init__(self, config: AppConfig) -> None:
        """仅保存已校验的配置，进入服务生命周期后再创建资源。"""
        self.config = config

    @contextmanager
    def open(self) -> Iterator[FastAPI]:
        """在 Uvicorn 事件循环外进入和退出 MCP 门户，部分失败时也释放已有连接。"""
        config = self.config.agent
        with OpenAICompatibleClient(settings=self.config.llm) as llm:
            sessions = SessionManager(Path.cwd() / ".microsre")
            estimator = HeuristicTokenEstimator()
            compactor = HistoryCompactor(llm=llm, config=config, token_estimator=estimator)
            context = ContextManager(config=config, compactor=compactor, token_estimator=estimator)
            compressor = ToolResultCompressor(
                threshold_tokens=config.tool_result_compression_threshold_tokens,
                token_estimator=estimator,
            )
            with load_tool_registry(self.config.tools, compressor=compressor) as registry:
                runner = AgentRunner(llm=llm, registry=registry, context_manager=context)
                loop = AgentLoop(runner=runner, session_manager=sessions, config=config)
                yield create_app(loop)

    def start(self) -> None:
        """单进程独占默认会话，关闭 HTTP 服务后归还应用资源。"""
        with self.open() as app:
            uvicorn.run(
                app,
                host=self.config.api.host,
                port=self.config.api.port,
                workers=1,
                access_log=False,
            )
