"""在同步模型请求和本地工具执行之间传递消息。"""

from collections.abc import Sequence
from copy import deepcopy

from pydantic import ValidationError

from microsre.agent.messages import AgentResult, Message, ToolCall, ToolResult
from microsre.llm.base import LLMClient
from microsre.tools.base import Tool, ToolDefinition


class AgentLoop:
    """使用注入的模型和工具完成一次有轮数上限的调查。"""

    def __init__(
        self,
        llm: LLMClient,
        tools: Sequence[Tool] = (),
        *,
        max_steps: int = 10,
        system_prompt: str | None = None,
    ) -> None:
        """配置模型、工具和可选的系统指令，每次调用模型计为一轮。"""
        if max_steps < 1:
            raise ValueError("max_steps 必须大于零")
        self._llm = llm
        self._max_steps = max_steps
        self._system_prompt = system_prompt
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError(f"工具名称重复：{tool.name}")
            self._tools[tool.name] = tool

        # 模型只看到描述和参数约束，执行权限留在本地。
        self._definitions = tuple(
            ToolDefinition(
                name=tool.name,
                description=tool.description,
                parameters=tool.parameters.model_json_schema() | {"additionalProperties": False},
            )
            for tool in self._tools.values()
        )

    def run(self, question: str) -> AgentResult:
        """为当前问题创建独立的消息历史并返回调查结果。"""
        messages: list[Message] = []
        if self._system_prompt is not None:
            messages.append(Message(role="system", content=self._system_prompt))
        messages.append(Message(role="user", content=question))

        final_answer = None
        tool_call_count = 0
        for step in range(1, self._max_steps + 1):
            # 客户端可能原地转换消息或复用回复，双向隔离可变数据。
            reply = self._llm.chat(deepcopy(messages), deepcopy(self._definitions))
            assistant = reply.model_copy(deep=True)
            if assistant.role != "assistant":
                raise ValueError("模型必须返回 assistant 消息")
            messages.append(assistant)
            if not assistant.tool_calls:
                final_answer = assistant.content
                break

            # 即使已是最后一轮，也要为每个请求回填一条结果，不能留下悬空调用。
            for call in assistant.tool_calls:
                tool_call_count += 1
                result = self._execute_tool(call)
                messages.append(Message(role="tool", tool_result=result))

        return AgentResult(
            final_answer=final_answer,
            messages=messages,
            model_call_count=step,
            tool_call_count=tool_call_count,
            stop_reason="final_answer" if final_answer is not None else "max_steps",
        )

    def _execute_tool(self, call: ToolCall) -> ToolResult:
        """校验并执行单个请求，将失败转换为模型可处理的结构化结果。"""
        tool = self._tools.get(call.name)
        if tool is None:
            return ToolResult(
                tool_call_id=call.tool_call_id,
                status="error",
                error_code="unknown_tool",
                error=f"未找到工具 {call.name}",
            )

        try:
            return _invoke_tool(tool, call)
        except Exception as exc:
            # 工具自定义校验器和执行方法都可能抛错，不能让一个故障中断整批调用。
            return ToolResult(
                tool_call_id=call.tool_call_id,
                status="error",
                error_code="execution_error",
                error=f"工具执行失败（{type(exc).__name__}）",
            )


def _invoke_tool(tool: Tool, call: ToolCall) -> ToolResult:
    """只把参数解析阶段的校验错误归因于模型输入。"""
    try:
        params = tool.parameters.model_validate(
            deepcopy(call.arguments), strict=True, extra="forbid"
        )
    except ValidationError as exc:
        # 仅反馈字段路径和校验类型，避免回显参数原值。
        issues = [
            f"{'.'.join(map(str, issue['loc'])) or 'arguments'} ({issue['type']})"
            for issue in exc.errors(include_input=False)
        ]
        return ToolResult(
            tool_call_id=call.tool_call_id,
            status="error",
            error_code="invalid_arguments",
            error="参数错误：" + "、".join(issues),
        )

    output = tool.execute(params.model_dump())
    return ToolResult(tool_call_id=call.tool_call_id, status="success", result=output)
