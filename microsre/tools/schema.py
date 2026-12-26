"""离线检查工具提供的 JSON Schema，生成可跨调查复用的校验器。"""

import json
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012, SchemaRegistry, SchemaResource, UnknownDialect


def _check_references(schema: dict[str, Any], registry: SchemaRegistry) -> None:
    """遍历子 Schema，检查本地引用，避免把默认值和示例当作可执行约束。"""
    root: SchemaResource = (
        Resource.from_contents(schema)
        if "$schema" in schema
        else DRAFT202012.create_resource(schema)
    )
    pending = [(root, registry.resolver_with_root(root))]
    inspected: set[int] = set()
    targets: set[int] = set()
    while pending:
        resource, resolver = pending.pop()
        node = resource.contents
        inspected.add(id(node))
        if isinstance(node, bool):
            continue
        if "timeout_seconds" in node.get("properties", {}) or "timeout_seconds" in node.get(
            "required", []
        ):
            raise ValueError("工具不能将 timeout_seconds 声明为参数")
        for key in ("$ref", "$dynamicRef", "$recursiveRef"):
            if key not in node:
                continue
            ref = node[key]
            if not isinstance(ref, str) or not ref.startswith("#"):
                raise ValueError("工具参数 Schema 不允许外部引用")
            # 只解析目标，不展开引用，允许树状数据用本地引用表达递归。
            target = resolver.lookup(ref).contents
            if target is node:
                raise ValueError("工具参数 Schema 不能原地引用自身")
            targets.add(id(target))
        for child in resource.subresources():
            pending.append((child, resolver.in_subresource(child)))
    # JSON 指针还可指向示例、默认值等任意数据，禁止将未检查的内容当作子 Schema。
    if not targets.issubset(inspected):
        raise ValueError("工具参数引用必须指向本地子 Schema")


def compile_schema(schema: dict[str, Any]) -> Validator:
    """按声明的草案检查 Schema，缺省使用 2020-12，禁止校验器自行获取外部资源。"""
    registry: SchemaRegistry = Registry()
    try:
        json.dumps(schema, allow_nan=False)
        validator = validator_for(schema, default=Draft202012Validator)
        validator.check_schema(schema)
        _check_references(schema, registry)
        return validator(schema, registry=registry)
    except (SchemaError, Unresolvable, UnknownDialect, TypeError, ValueError, RecursionError):
        # 原始异常可能携带完整 Schema、引用地址和默认值。
        raise ValueError("工具参数 JSON Schema 无效或包含无法在本地解析的引用") from None
