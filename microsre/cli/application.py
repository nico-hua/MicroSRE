"""应用级资源由同一个同步上下文创建并逆序释放。"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from microsre.agent.loop import AgentLoop
from microsre.api.app import create_app
from microsre.config import AppConfig
from microsre.context.manager import ContextManager
from microsre.context.tokens import HeuristicTokenEstimator
from microsre.llm.openai_compatible import OpenAICompatibleClient
from microsre.session.manager import SessionManager
from microsre.tools.loader import load_tool_registry


class Application:
    """持有启动配置，整个服务进程共用客户端、工具清单和会话目录。"""

    def __init__(self, config: AppConfig) -> None:
        """仅保存已校验的配置，进入服务生命周期后再创建资源。"""
        self.config = config

    @contextmanager
    def open(self) -> Iterator[FastAPI]:
        """在 Uvicorn 事件循环外进入和退出 MCP 门户，部分失败时也释放已有连接。"""
        with (
            OpenAICompatibleClient(settings=self.config.llm) as llm,
            load_tool_registry(self.config.tools) as registry,
        ):
            context = ContextManager(
                config=self.config.agent,
                llm=llm,
                token_estimator=HeuristicTokenEstimator(),
            )
            loop = AgentLoop(
                llm=llm,
                registry=registry,
                context_manager=context,
                session_manager=SessionManager(Path.cwd() / ".microsre"),
            )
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
