"""按默认注册顺序声明内置工具工厂。"""

from collections.abc import Callable

from microsre.tools.base import Tool
from microsre.tools.builtin.ask_user import AskUser
from microsre.tools.builtin.current_time import GetCurrentTime
from microsre.tools.builtin.read_evidence import ReadEvidence
from microsre.tools.builtin.reply_to_user import ReplyToUser
from microsre.tools.builtin.submit_report import SubmitReport

# 只有这些本地实现有权结束调查，不接受工具描述或远端 Schema 自行声明。
TERMINAL_TOOL_TYPES = (SubmitReport, AskUser, ReplyToUser)


def builtin_factories() -> dict[str, Callable[[], Tool]]:
    """每次加载创建独立的工厂表，只有选中的工具才会实例化。"""
    return {tool.name: tool for tool in (GetCurrentTime, *TERMINAL_TOOL_TYPES, ReadEvidence)}
