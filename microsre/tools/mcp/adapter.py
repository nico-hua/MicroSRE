"""将已授权的 MCP 工具适配为注册器的同步工具。"""

from typing import Any

from mcp import types
from pydantic import JsonValue

from microsre.tools.base import DEFAULT_TOOL_TIMEOUT_SECONDS, Tool
from microsre.tools.common.sanitize import clean_text
from microsre.tools.mcp.client import MCPClient
from microsre.tools.mcp.sanitize import safe_content, safe_schema


class MCPTool(Tool):
    """注册时使用限定名称，发往同一服务的请求复用会话并使用原始名称。"""

    supports_concurrency = True
    provides_evidence = True

    def __init__(self, server: str, tool: types.Tool, client: MCPClient) -> None:
        """保存本地来源信息，只向模型提供受限的外部说明和参数定义。"""
        self.name = f"{server}__{tool.name}"
        detail = clean_text(tool.description or "").replace("\n", " ")
        self.description = f"来自 MCP 服务 {server} 的只读工具。{detail}"[:512]
        self._parameters = safe_schema(tool.inputSchema)
        self._client = client
        self._server = server
        self._original_name = tool.name

    @property
    def concurrency_group(self) -> MCPClient:
        """共用一个客户端的工具须串行，避免覆盖会话的取消范围和 HTTP 超时。"""
        return self._client

    @property
    def parameters(self) -> dict[str, Any]:
        """向注册器提供原生 JSON Schema，无需转换为 Pydantic 模型。"""
        return self._parameters

    def execute(self, arguments: dict[str, Any]) -> JsonValue:
        """直接调用时也使用默认工具时限。"""
        return self.execute_with_timeout(arguments, timeout_seconds=DEFAULT_TOOL_TIMEOUT_SECONDS)

    def execute_with_timeout(
        self, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> JsonValue:
        """优先返回结构化结果，纯文本按原顺序合并，不转发远端错误正文。"""
        reply = self._client.call_tool(
            self._original_name, arguments, timeout_seconds=timeout_seconds
        )
        if reply.isError:
            raise RuntimeError("MCP 工具报告执行失败")
        if reply.structuredContent is not None:
            content, truncated = safe_content(reply.structuredContent)
        else:
            blocks = [part.text for part in reply.content if isinstance(part, types.TextContent)]
            if not blocks and reply.content:
                raise ValueError("MCP 工具未返回可处理的内容")
            content, truncated = safe_content("\n".join(blocks))

        # 来源始终取自本地装配信息，远端不能覆盖来源或截断标记。
        result: dict[str, JsonValue] = {
            "source": "mcp",
            "server": self._server,
            "tool": self._original_name,
            "content": content,
        }
        if truncated:
            result["truncated"] = True
        return result
