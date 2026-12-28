"""同步路由在线程池内持有执行权，单一会话不接受交错修改。"""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from microsre.agent.loop import AgentLoop
from microsre.agent.messages import AgentResult
from microsre.api.models import MessageRequest
from microsre.llm.exceptions import ContextWindowExceededError, LLMError, LLMTimeoutError
from microsre.session.manager import SessionError


def create_app(agent_loop: AgentLoop) -> FastAPI:
    """两个接口共用应用内同一把锁，不在模块级创建会话或连接。"""
    app = FastAPI(title="MicroSRE")
    lock = Lock()

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        """禁止 FastAPI 默认校验响应回显输入或多余的字段。"""
        return JSONResponse(status_code=422, content={"detail": "请求须仅包含非空字符串 message。"})

    @contextmanager
    def exclusive() -> Iterator[None]:
        """锁在同步工作线程内获取和释放，客户端取消等待不会提前解锁。"""
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "当前会话正在执行，请稍后再试。")
        try:
            yield
        except SessionError:
            raise HTTPException(500, "会话读写失败，请检查会话文件和目录权限。") from None
        except ContextWindowExceededError:
            raise HTTPException(422, "上下文预算不足，请缩小调查范围或调整配置。") from None
        except LLMTimeoutError:
            raise HTTPException(504, "模型请求超时。") from None
        except LLMError:
            raise HTTPException(502, "模型调用失败，请检查模型服务和配置。") from None
        except Exception:
            raise HTTPException(500, "服务内部错误。") from None
        finally:
            lock.release()

    @app.post("/v1/messages", response_model_exclude_none=True)
    def send_message(body: MessageRequest) -> AgentResult:
        """执行本次输入，返回唯一的业务结果。"""
        with exclusive():
            return agent_loop.run(body.message)

    @app.delete("/v1/session", status_code=204)
    def clear_session() -> Response:
        """清空本工作目录的会话，不向模型发送请求。"""
        with exclusive():
            agent_loop.clear_session()
        return Response(status_code=204)

    return app
