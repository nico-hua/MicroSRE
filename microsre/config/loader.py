"""配置文件读取。"""

from dotenv import dotenv_values


def read_dotenv() -> dict[str, str | None]:
    """按需读取当前目录的 .env，兼容 UTF-8 BOM，关闭可能读取系统变量的插值。"""
    return dotenv_values(".env", encoding="utf-8-sig", interpolate=False)
