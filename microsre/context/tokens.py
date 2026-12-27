"""与模型和网络无关的文本 Token 估算。"""

import re
from typing import Protocol


class TokenEstimator(Protocol):
    """估算一段文本的 Token 数量，相同输入应返回相同的非负整数。"""

    def estimate(self, text: str) -> int:
        """仅估算传入的文本，不附加模型或会话的固定开销。"""
        ...


# 连续英文、十进制数字和水平空白分别成段，其他字符（含汉字和标点）逐个计数。
_SEGMENTS = re.compile(r"[A-Za-z]+|[0-9]+|[ \t]+|.", re.DOTALL)


class HeuristicTokenEstimator:
    """按字符类别近似分词，适合离线比较上下文增长，不用于计费。"""

    def estimate(self, text: str) -> int:
        """数字每三位、英文或水平空白每四个字符向上取整，其他字符各计一。"""
        total = 0
        for match in _SEGMENTS.finditer(text):
            segment = match.group()
            width = 3 if segment[0].isdigit() else 4
            total += (len(segment) + width - 1) // width
        return total
