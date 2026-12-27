"""共用的样本校验与有界查询结果，按紧凑 UTF-8 JSON 计量。"""

import json
import math
import re
from typing import Any

from pydantic import JsonValue

MAX_RESULT_BYTES = 16 * 1024
MAX_POINTS = 300
_NUMBER = re.compile(r"NaN|[+-]?Inf|[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def json_size(value: object) -> int:
    """按紧凑 JSON 的 UTF-8 字节数计入字符串转义和结构开销。"""
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    )


def valid_labels(labels: object) -> bool:
    """标签为 JSON 对象，所有标签值必须是字符串。"""
    return isinstance(labels, dict) and all(isinstance(v, str) for v in labels.values())


def valid_sample(sample: object, *, text: bool = False) -> bool:
    """数值样本保留原始字符串，包括 NaN 和正负无穷。"""
    if not isinstance(sample, list) or len(sample) != 2:
        return False
    timestamp, value = sample
    return (
        (type(timestamp) is int or (type(timestamp) is float and math.isfinite(timestamp)))
        and isinstance(value, str)
        and (text or _NUMBER.fullmatch(value) is not None)
    )


def valid_matrix_series(series: object) -> bool:
    """拒绝缺少标签、样本不完整或混有未支持数据的矩阵序列。"""
    return (
        isinstance(series, dict)
        and series.keys() == {"metric", "values"}
        and valid_labels(series["metric"])
        and isinstance(series["values"], list)
        and all(valid_sample(point) for point in series["values"])
    )


def bounded_result(
    source: str,
    kind: str,
    timing: dict[str, JsonValue],
    raw: list[Any],
    limit: int,
    *,
    max_points: int | None = None,
) -> dict[str, JsonValue]:
    """限制记录总数和编码大小，矩阵超限时只保留带有完整标签的连续样本。"""
    data: list[JsonValue] = []
    result: dict[str, JsonValue] = {
        "source": source,
        "result_type": kind,
        **timing,
        "data": data,
        "count": limit,
        "truncated": False,
    }
    if kind in ("scalar", "string"):
        result.update(data=raw, count=1)
        if json_size(result) > MAX_RESULT_BYTES:
            result.update(data=[], count=0, truncated=True)
        return result

    remaining = MAX_RESULT_BYTES - json_size(result)
    if remaining < 0:
        # 项目名等查询元数据不能静默截短，否则可能误判证据的归属。
        raise ValueError("查询元数据超过工具结果大小上限")
    for series in raw[:limit]:
        if kind == "matrix" and max_points is not None and len(series["values"]) > max_points:
            series = {"metric": series["metric"], "values": series["values"][:max_points]}
            result["truncated"] = True
        remaining -= bool(data)
        size = json_size(series)
        if size <= remaining:
            data.append(series)
            remaining -= size
            continue
        # 一条矩阵序列本身也可能超限，保留标签与能容纳的连续样本前缀。
        if kind == "matrix":
            points: list[JsonValue] = []
            partial = {"metric": series["metric"], "values": points}
            remaining -= json_size(partial)
            for point in series["values"]:
                remaining -= json_size(point) + bool(points)
                if remaining < 0:
                    break
                points.append(point)
            if points:
                data.append(partial)
        result["truncated"] = True
        break
    result["count"] = len(data)
    if len(data) < len(raw):
        result["truncated"] = True
    return result
