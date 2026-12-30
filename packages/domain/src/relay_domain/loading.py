"""Loading for files a person reviews: one meaning per file."""

import json
from collections.abc import Hashable
from typing import Any

import yaml
from pydantic import ValidationError

_MERGE_TAG = "tag:yaml.org,2002:merge"


class _StrictLoader(yaml.SafeLoader):
    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node:
        if self.check_event(yaml.AliasEvent):
            raise yaml.constructor.ConstructorError(None, None, "aliases are not allowed", None)
        node = super().compose_node(parent, index)
        # PyYAML returns a node or raises, though some versions of its stubs allow None.
        assert node is not None
        return node

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        seen: set[Hashable] = set()
        for key_node, _ in node.value:
            if key_node.tag == _MERGE_TAG:
                raise yaml.constructor.ConstructorError(
                    None, None, "merge keys are not allowed", key_node.start_mark
                )
            key = self.construct_object(key_node, deep=True)
            if not isinstance(key, Hashable):
                raise yaml.constructor.ConstructorError(
                    None, None, "mapping keys are scalars", key_node.start_mark
                )
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep)


def load_yaml(text: str) -> Any:
    """Parse YAML, refusing duplicate keys, merge keys, and aliases."""
    return yaml.load(text, Loader=_StrictLoader)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def load_json(text: str) -> Any:
    """Parse JSON, refusing duplicate keys."""
    return json.loads(text, object_pairs_hook=_unique_object)


def explain(error: Exception) -> str:
    """One line a person can act on, for an error raised while reading a bundle file."""
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in issue['loc']) or 'file'}: {issue['msg']}"
            for issue in error.errors()
        )
    if isinstance(error, FileNotFoundError):
        return "is missing"
    if isinstance(error, yaml.YAMLError):
        return " ".join(str(error).split())
    return str(error)
