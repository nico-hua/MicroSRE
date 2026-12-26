"""模型适配层对外提供的异常，避免调用方依赖供应商 SDK。"""


class LLMError(Exception):
    """模型配置与调用错误的公共基类。"""


class LLMConfigurationError(LLMError):
    """缺少模型配置或配置无效。"""


class LLMAuthenticationError(LLMError):
    """模型服务拒绝认证或授权。"""


class LLMConnectionError(LLMError):
    """无法连接模型服务。"""


class LLMTimeoutError(LLMError):
    """模型请求超时。"""


class LLMRateLimitError(LLMError):
    """模型服务限制了请求频率或额度。"""


class LLMServiceError(LLMError):
    """模型服务返回其他请求或服务错误。"""


class LLMInvalidResponseError(LLMError):
    """响应缺失、格式无效或没有可用的助手文本。"""


class LLMUnsupportedToolError(LLMError):
    """纯文本客户端收到工具定义、工具历史或工具调用响应。"""
