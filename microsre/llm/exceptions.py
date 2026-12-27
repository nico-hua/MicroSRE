"""模型适配层对外提供的异常，避免调用方依赖供应商 SDK。"""


class LLMError(Exception):
    """模型调用错误默认不可重试，由具体错误类别或服务响应标明例外。"""

    retryable: bool = False
    # 终止本轮时也能核对失败请求数，不在异常中附带请求或回复正文。
    attempts: int = 1

    def __init__(self, message: str = "", *, retryable: bool | None = None) -> None:
        """有更具体的错误信息时，仅覆盖当前异常的重试标记。"""
        super().__init__(message)
        if retryable is not None:
            self.retryable = retryable


class LLMConfigurationError(LLMError):
    """缺少模型配置或配置无效。"""


class LLMAuthenticationError(LLMError):
    """模型服务拒绝认证或授权。"""


class LLMConnectionError(LLMError):
    """无法连接模型服务。"""

    retryable = True


class LLMTimeoutError(LLMError):
    """模型请求超时。"""

    retryable = True


class LLMRateLimitError(LLMError):
    """临时限流允许重试，已知额度耗尽时由适配器禁用重试。"""

    retryable = True


class LLMServiceError(LLMError):
    """模型服务返回其他请求或服务错误。"""


class ContextWindowExceededError(LLMError):
    """本地无法在预算内构建安全的模型输入，禁止发送该次主模型请求。"""


class LLMInvalidResponseError(LLMError):
    """响应缺失、格式无效或没有可用的助手文本与工具请求。"""


class LLMUnsupportedToolError(LLMError):
    """模型返回了客户端不支持的工具调用协议。"""
