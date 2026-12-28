"""默认会话的紧凑 JSONL 编解码与原子替换。"""

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from microsre.session.session import Session
from microsre.tools.common.sanitize import redact


class SessionError(Exception):
    """可直接展示给调用方的安全会话错误。"""


def _decode(data: bytes) -> Session:
    """按元数据中的行数读取消息和证据，截掉完整的末行也能被发现。"""
    # JSON 字符串中合法的 Unicode 分隔符不能被当作新的一行。
    lines = iter(data.decode("utf-8").removesuffix("\n").split("\n"))
    header = json.loads(next(lines, ""))
    if not isinstance(header, dict):
        raise ValueError("元数据无效")
    if type(header.get("version")) is not int or header["version"] != 1:
        raise SessionError("不支持的会话格式版本，请备份后检查或调用 DELETE /v1/session 清空。")
    if set(header) != {
        "version",
        "created_at",
        "updated_at",
        "summary",
        "summary_until",
        "message_count",
        "evidence_count",
    }:
        raise ValueError("元数据字段不完整")
    messages: list[Any] = []
    evidence: list[Any] = []
    for line in lines:
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("记录无效")
        if record.keys() == {"message"} and not evidence:
            messages.append(record["message"])
        elif record.keys() == {"evidence"}:
            evidence.append(record["evidence"])
        else:
            raise ValueError("记录类型或顺序无效")
    for key, records in (("message_count", messages), ("evidence_count", evidence)):
        count = header.pop(key)
        if type(count) is not int or len(records) != count:
            raise ValueError("记录数量不匹配")
    payload = header | {"messages": messages, "evidence": evidence}
    return Session.model_validate_json(json.dumps(payload, allow_nan=False), strict=True)


def _encode(session: Session) -> bytes:
    """只编码持久化字段，递归脱敏后复核最终落盘结构。"""
    header = session.model_dump(mode="json", exclude={"messages", "evidence"})
    header.update(
        updated_at=datetime.now(UTC).isoformat(),
        message_count=len(session.messages),
        evidence_count=len(session.evidence),
    )

    def line(value: object) -> str:
        """一行只含一个对象，禁止非标准数值和未转义的换行。"""
        return json.dumps(redact(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))

    lines = [line(header)]
    lines.extend(
        # 自定义客户端可能提交非有限参数。用 Pydantic 的 JSON 语义落盘为 null，
        # 不改变当轮模型收到的参数错误与原始调用。
        line({"message": json.loads(message.model_dump_json())})
        for message in session.messages
    )
    lines.extend(line({"evidence": entry.model_dump(mode="json")}) for entry in session.evidence)
    return ("\n".join(lines) + "\n").encode("utf-8")


class SessionManager:
    """一个目录只有一个默认会话，模型运行期间不持有文件锁。"""

    def __init__(self, directory: Path | None = None) -> None:
        """目录未指定时，每次操作使用当前工作目录下的 .microsre。"""
        self.directory = Path(directory) if directory is not None else Path(".microsre")
        self.path = self.directory / "session.jsonl"

    def _read(self) -> bytes | None:
        """只把确实不存在的文件视为空会话。"""
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def get_or_create(self) -> Session:
        """只读加载，不自动覆盖损坏的会话。"""
        try:
            data = self._read()
            if data is None:
                return Session()
            session = _decode(data)
        except OSError:
            raise SessionError("会话读取失败，请检查目录权限。") from None
        except (ValueError, TypeError, RecursionError):
            raise SessionError(
                "会话文件损坏，请备份后检查或调用 DELETE /v1/session 清空。"
            ) from None
        session._revision = hashlib.sha256(data).digest()
        return session

    @contextmanager
    def _lock(self) -> Iterator[None]:
        """只在核对版本和写入或清空期间独占，冲突时不等待也不清理对方的锁。"""
        marker = self.directory / "session.lock"
        try:
            handle = marker.open("xb")
        except FileExistsError:
            raise SessionError("会话正在写入或清空，操作已取消。") from None
        try:
            with handle:
                yield
        finally:
            marker.unlink(missing_ok=True)

    def save(self, session: Session) -> None:
        """提交完整快照，发生并发更新、序列化或写入错误时保留旧文件。"""
        temp: Path | None = None
        try:
            data = _encode(session)
            checked = _decode(data)
            self.directory.mkdir(parents=True, exist_ok=True)
            with self._lock():
                current = self._read()
                revision = hashlib.sha256(current).digest() if current is not None else None
                if revision != session._revision:
                    raise SessionError("会话已被其他命令修改或清空，本次结果未保存。")
                with NamedTemporaryFile(dir=self.directory, delete=False, suffix=".tmp") as stream:
                    temp = Path(stream.name)
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, self.path)
                temp = None
            session.updated_at = checked.updated_at
            session._revision = hashlib.sha256(data).digest()
        except (OSError, ValueError, TypeError, RecursionError):
            raise SessionError("会话保存失败，请检查消息完整性及目录权限。") from None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def clear(self) -> None:
        """只删除默认会话，无需解析其内容。"""
        try:
            if self.directory.exists():
                with self._lock():
                    self.path.unlink(missing_ok=True)
        except OSError:
            raise SessionError("无法清空会话，请检查目录权限。") from None
