"""Tool schemas must be simple enough for Claude, Gemini and OpenAI function calling."""

import json
import re

import pytest

from ycomputer_use.tools import BY_NAME, TOOLS, ArgError, coerce_args

FORBIDDEN = ("anyOf", "oneOf", "allOf", "$ref", "$defs", "not", "additionalProperties")


def _walk(node, path="$"):
    if isinstance(node, dict):
        for k, v in node.items():
            yield path, k, v
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")


def test_tool_schemas_are_portable():
    assert len(TOOLS) == 21
    names = set()
    for t in TOOLS:
        mcp = t.to_mcp()
        json.dumps(mcp)  # serialisable
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", t.name), t.name
        assert t.name not in names
        names.add(t.name)
        assert t.description and len(t.description) < 1200, t.name
        schema = mcp["inputSchema"]
        assert schema["type"] == "object"
        for path, key, _value in _walk(schema):
            if path.endswith(".properties"):
                continue  # property names, not schema keywords
            assert key not in FORBIDDEN, f"{t.name}: {key} at {path}"
        for prop, spec in schema["properties"].items():
            assert spec.get("type") in ("integer", "number", "boolean", "string", "array"), (t.name, prop)
            assert spec.get("description"), f"{t.name}.{prop} has no description"
            if "enum" in spec:
                assert spec["type"] == "string"
        for req in schema.get("required", []):
            assert req in schema["properties"]


def test_every_tool_maps_to_an_engine_method():
    from ycomputer_use.engine import Engine

    for t in TOOLS:
        assert callable(getattr(Engine, t.method, None)), t.method


def test_coercion_is_forgiving_but_strict_about_names():
    click = BY_NAME["click"]
    args = coerce_args(click, {"x": "12", "y": 30.0, "screenshot": "true"})
    assert args["x"] == 12 and args["y"] == 30 and args["screenshot"] is True and args["button"] == "left"
    with pytest.raises(ArgError):
        coerce_args(click, {"bogus": 1})
    with pytest.raises(ArgError):
        coerce_args(click, {"button": "sideways"})
    with pytest.raises(ArgError):
        coerce_args(BY_NAME["type_text"], {})  # text is required
    assert coerce_args(BY_NAME["batch"], {"steps": [{"action": "wait", "seconds": 1}]})["stop_on_error"] is True
