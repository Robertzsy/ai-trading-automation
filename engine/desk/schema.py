"""Minimal JSON Schema validator for desk artifacts.

The bundled product Python does not ship ``jsonschema``; the desk contracts only use a
small, well-defined subset of draft 2020-12, so validating them here keeps the product
runtime dependency-free and the rules deterministic.
"""
from __future__ import annotations

from typing import Any, Dict, Iterator, List, Mapping, Tuple

TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "null": lambda value: value is None,
}


def _type_ok(value: Any, expected: str) -> bool:
    checker = TYPES.get(expected)
    return True if checker is None else checker(value)


def check(instance: Any, schema: Mapping[str, Any], path: str = "") -> Iterator[Dict[str, Any]]:
    """Yield ``{path, message}`` errors for the supported JSON Schema subset."""
    if not isinstance(schema, Mapping):
        return
    expected = schema.get("type")
    if isinstance(expected, str) and not _type_ok(instance, expected):
        yield {"path": path, "message": f"{instance!r} is not of type '{expected}'"}
        return
    if isinstance(expected, list) and not any(_type_ok(instance, item) for item in expected):
        yield {"path": path, "message": f"{instance!r} is not one of types {expected}"}
        return

    enum = schema.get("enum")
    if isinstance(enum, list) and instance not in enum:
        yield {"path": path, "message": f"{instance!r} is not one of {enum}"}

    if isinstance(instance, str):
        limit = schema.get("maxLength")
        if isinstance(limit, int) and len(instance) > limit:
            yield {"path": path, "message": f"string is too long ({len(instance)} > {limit})"}
        minimum = schema.get("minLength")
        if isinstance(minimum, int) and len(instance) < minimum:
            yield {"path": path, "message": f"string is too short ({len(instance)} < {minimum})"}

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            yield {"path": path, "message": f"{instance} is less than the minimum {schema['minimum']}"}
        if "maximum" in schema and instance > schema["maximum"]:
            yield {"path": path, "message": f"{instance} is greater than the maximum {schema['maximum']}"}

    if isinstance(instance, list):
        minimum = schema.get("minItems")
        if isinstance(minimum, int) and len(instance) < minimum:
            yield {"path": path, "message": f"array is too short ({len(instance)} < {minimum})"}
        maximum = schema.get("maxItems")
        if isinstance(maximum, int) and len(instance) > maximum:
            yield {"path": path, "message": f"array is too long ({len(instance)} > {maximum})"}
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, item in enumerate(instance):
                yield from check(item, items, f"{path}/{index}".strip("/"))

    if isinstance(instance, dict):
        properties = schema.get("properties") or {}
        required = schema.get("required") or []
        for name in required:
            if name not in instance:
                yield {"path": (path + "/" + name).strip("/"), "message": f"'{name}' is a required property"}
        if schema.get("additionalProperties") is False:
            for name in instance:
                if name not in properties:
                    yield {"path": (path + "/" + name).strip("/"),
                           "message": f"additional property '{name}' is not allowed"}
        for name, subschema in properties.items():
            if name in instance:
                yield from check(instance[name], subschema, f"{path}/{name}".strip("/"))


def validate(instance: Any, schema: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return list(check(instance, schema))
