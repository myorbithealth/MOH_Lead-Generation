"""The extraction schema sent to Claude must be strict: closed objects, every key required."""

from moh_leadgen.enrich.llm import Extraction, strict_schema


def _schema_nodes(node, path="$", is_schema=True):
    """Every schema node; the values of `properties` and `$defs` maps are schemas, their keys are names."""
    if isinstance(node, dict):
        if not is_schema:
            for key, value in node.items():
                yield from _schema_nodes(value, f"{path}.{key}", True)
            return
        yield path, node
        for key, value in node.items():
            yield from _schema_nodes(value, f"{path}.{key}", key not in ("properties", "$defs"))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _schema_nodes(value, f"{path}[{i}]", True)


def _objects(node):
    for path, n in _schema_nodes(node):
        if n.get("type") == "object" or "properties" in n:
            yield path, n


def test_extraction_schema_is_strict():
    raw = Extraction.model_json_schema()
    assert raw.get("additionalProperties") is None  # what pydantic gives us, and what the API rejected
    schema = strict_schema(raw)
    objects = list(_objects(schema))
    assert len(objects) >= 2  # Extraction and ExtractedPerson (under $defs)
    for path, obj in objects:
        assert obj["additionalProperties"] is False, path
        assert sorted(obj["required"]) == sorted(obj["properties"]), path
    for path, n in _schema_nodes(schema):
        assert "default" not in n and "title" not in n, path  # keywords dropped; the `title` property stays
    assert "title" in schema["$defs"]["ExtractedPerson"]["properties"]
    # nullable optionals keep their null branch so the model may still omit a value
    assert any(opt.get("type") == "null" for opt in schema["properties"]["company_name"]["anyOf"])
    assert raw != schema  # the input was not mutated in place
    assert "additionalProperties" not in raw
