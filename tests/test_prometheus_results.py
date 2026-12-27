"""通过真实工具执行路径检查 PromQL 返回类型、样本完整性和大小边界。"""

import json
from typing import Any

import httpx
import pytest

from microsre.agent.messages import ToolCall, ToolResult
from microsre.tools.prometheus.client import PrometheusClient
from microsre.tools.prometheus.tools import QueryPrometheus
from microsre.tools.registry import ToolRegistry


def execute(data: object, *, limit: int = 10) -> ToolResult:
    """固定执行一次即时查询，让响应类型决定如何解读样本。"""

    def respond(request: httpx.Request) -> httpx.Response:
        """使用原始 JSON 字节，以便模拟非有限时间戳等非法输入。"""
        body = json.dumps({"status": "success", "data": data})
        return httpx.Response(200, content=body, headers={"Content-Type": "application/json"})

    call = ToolCall(
        tool_call_id="sample",
        name="query_prometheus",
        arguments={"query": 'metric{job="private-marker"}', "limit": limit},
    )
    with PrometheusClient(
        "https://metrics.invalid/private-marker", transport=httpx.MockTransport(respond)
    ) as client:
        return ToolRegistry([QueryPrometheus(client)]).execute(call)


def success(kind: str, samples: object, *, limit: int = 10) -> dict[str, Any]:
    """检查成功结果的来源和类型，并按实际紧凑 UTF-8 JSON 计算总字节数。"""
    reply = execute({"resultType": kind, "result": samples}, limit=limit)
    assert reply.status == "success" and isinstance(reply.result, dict)
    result = reply.result
    assert result["source"] == "prometheus" and result["result_type"] == kind
    encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    assert len(encoded.encode("utf-8")) <= 16 * 1024
    assert "private-marker" not in encoded and "metrics.invalid" not in encoded
    return result


@pytest.mark.parametrize(
    ("kind", "samples", "count"),
    [
        ("vector", [], 0),
        ("matrix", [], 0),
        ("vector", [{"metric": {"__name__": "load", "job": "节点"}, "value": [3.75, "0"]}], 1),
        ("matrix", [{"metric": {}, "values": [[1, "NaN"], [2, "+Inf"], [3, "-Inf"]]}], 1),
        ("scalar", [4.5, "-1.000e-05"], 1),
        ("string", [1, "这是文本"], 1),
        ("string", [0, ""], 1),
    ],
)
def test_result_type_preserves_samples(kind: str, samples: object, count: int) -> None:
    """即时查询也可能返回矩阵，零值、空字符串、空序列和特殊值须原样保留。"""
    result = success(kind, samples)
    assert result["data"] == samples and result["count"] == count
    assert result["truncated"] is False


def test_sensitive_labels_and_text_are_masked_before_return() -> None:
    """模型回填和证据快照都只能接收已清理的标签和文本。"""
    labels = {"password": "private-marker", "service": "gateway"}
    for kind, samples in [("vector", {"value": [1, "0"]}), ("matrix", {"values": [[1, "0"]]})]:
        result = success(kind, [{"metric": labels, **samples}])
        assert result["data"] == [
            {"metric": {"password": "[已隐藏]", "service": "gateway"}, **samples}
        ]
    assert success("string", [1, "token=private-marker"])["data"] == [1, "token=[已隐藏]"]


@pytest.mark.parametrize("size", [2, 3, 9])
@pytest.mark.parametrize("kind", ["vector", "matrix"])
def test_sequence_limit(kind: str, size: int) -> None:
    """限制序列数而非采样点数，服务端忽略 limit 时也只保留请求的数量。"""
    series = []
    for i in range(size):
        sample = {"value": [0, "1"]} if kind == "vector" else {"values": [[0, "1"], [5, "2"]]}
        series.append({"metric": {"instance": str(i)}, **sample})
    result = success(kind, series, limit=2)
    assert result["data"] == series[:2] and result["count"] == 2
    assert result["truncated"] is (size > 2)


def test_vector_byte_limit_keeps_whole_labels_and_samples() -> None:
    """必须计入多字节标签及其 JSON 转义开销，超限时不能切开标签或样本。"""
    label = '区域"\\' * 1000
    series = [{"metric": {"region": label + str(i)}, "value": [i, "0"]} for i in range(2)]
    result = success("vector", series)
    assert result["data"] == series[:1] and result["count"] == 1
    assert result["truncated"] is True


def test_matrix_byte_limit_keeps_whole_points() -> None:
    """单条序列超过预算时保留有标签的连续样本前缀，并标记不完整。"""
    labels = {"zone": "分区"}
    points = [[i, "0." + "1" * 60] for i in range(300)]
    result = success("matrix", [{"metric": labels, "values": points}])
    assert result["count"] == 1 and result["truncated"] is True
    (retained,) = result["data"]
    assert retained["metric"] == labels
    kept = retained["values"]
    assert 0 < len(kept) < len(points)
    assert kept == points[: len(kept)]


def test_oversized_string_is_not_an_empty_result() -> None:
    """连一个完整样本都放不下时禁止把截断当作无数据。"""
    result = success("string", [3, "压" * 6000])
    assert result["data"] == [] and result["count"] == 0 and result["truncated"] is True


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"resultType": "matrix"},
        {"resultType": "private-marker", "result": []},
        {"resultType": "vector", "result": {}},
        {"resultType": "vector", "result": [None]},
        {"resultType": "vector", "result": [{"value": [1, "1"]}]},
        {"resultType": "vector", "result": [{"metric": {"job": 1}, "value": [1, "1"]}]},
        {"resultType": "vector", "result": [{"metric": {}, "histogram": [1, {}]}]},
        {"resultType": "matrix", "result": [{"metric": {}, "values": [[0, "1"], [1]]}]},
        {"resultType": "scalar", "result": [1, "private-marker"]},
        {"resultType": "scalar", "result": [1, 0]},
        {"resultType": "scalar", "result": [True, "0"]},
        {"resultType": "scalar", "result": [float("inf"), "0"]},
        {"resultType": "string", "result": ["1", "text"]},
        {"resultType": "string", "result": [1, True]},
        {"resultType": "string", "result": [1, "text", "private-marker"]},
    ],
)
def test_invalid_result_is_redacted(data: object) -> None:
    """结构异常和不支持的样本类型不能变为空结果，也不得回显原文。"""
    reply = execute(data)
    assert reply.tool_call_id == "sample" and reply.status == "error"
    assert reply.error_code == "execution_error" and reply.result is None
    assert "private-marker" not in str(reply) and "metrics.invalid" not in str(reply)


@pytest.mark.parametrize("limit", [1, 2])
def test_mixed_histograms_cannot_be_silently_dropped(limit: int) -> None:
    """响应中混有原生直方图时须报错，即使含直方图的序列会被本地截断。"""
    first = {"metric": {"id": "first"}, "values": [[0, "0"]]}
    series = {"metric": {}, "values": [[0, "1"]], "histograms": [[1, {"count": "2"}]]}
    reply = execute({"resultType": "matrix", "result": [first, series]}, limit=limit)
    assert reply.error_code == "execution_error" and reply.result is None
    assert "UnsupportedPrometheusResult" in str(reply.error)
