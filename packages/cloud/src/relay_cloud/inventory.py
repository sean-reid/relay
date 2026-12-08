"""What a platform state records, read from its text. Nothing is called.

A resource is found by its type and name whether or not its address starts with a module, so the
same code reads a state made before and after the platform moved into a module.
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from relay_cloud.errors import CloudError

ARN = re.compile(r"^arn:[^:]*:[^:]*:([^:]*):([0-9]{12})?:")
ALIAS = re.compile(r'/aws"\]\.([A-Za-z0-9_-]+)$')


@dataclass(frozen=True)
class Resource:
    type: str
    name: str
    module: str
    index: str | int | None
    provider: str
    attributes: dict[str, Any] = field(repr=False)

    @property
    def address(self) -> str:
        base = f"{self.type}.{self.name}"
        if self.module:
            base = f"{self.module}.{base}"
        if isinstance(self.index, str):
            return f"{base}[{json.dumps(self.index)}]"
        if isinstance(self.index, int):
            return f"{base}[{self.index}]"
        return base

    @property
    def id(self) -> str:
        return str(self.attributes.get("id") or "")


@dataclass(frozen=True)
class Inventory:
    resources: tuple[Resource, ...]
    account: str | None
    outputs: dict[str, Any] = field(repr=False)
    lineage: str = ""
    serial: int = -1

    def fingerprint(self) -> tuple[str, int, tuple[tuple[str, str], ...]]:
        """What a removal was shown: the state's lineage and serial, and every address and id."""
        return self.lineage, self.serial, tuple(sorted((r.address, r.id) for r in self.resources))

    def of(self, kind: str) -> list[Resource]:
        return [r for r in self.resources if r.type == kind]

    def one(self, kind: str, name: str) -> Resource | None:
        return next((r for r in self.resources if r.type == kind and r.name == name), None)

    def output(self, name: str) -> Any:
        found = self.outputs.get(name)
        return found.get("value") if isinstance(found, dict) else None

    def attribute(self, kind: str, name: str, key: str) -> str | None:
        found = self.one(kind, name)
        value = found.attributes.get(key) if found else None
        return str(value) if value else None

    def accounts(self) -> set[str]:
        """Every account the state names: the one it asked AWS for, and the one in each ARN."""
        found = {self.account} if self.account else set()
        for resource in self.resources:
            match = ARN.match(str(resource.attributes.get("arn") or ""))
            if match and match.group(2):
                found.add(match.group(2))
        return found

    def regions(self) -> set[str]:
        """The regions the ARNs of the recorded resources name, leaving out the resources made
        through an aliased provider, which may be in another region on purpose."""
        found = set()
        for resource in self.resources:
            if ALIAS.search(resource.provider):
                continue
            match = ARN.match(str(resource.attributes.get("arn") or ""))
            if match and match.group(1):
                found.add(match.group(1))
        return found

    def aliases(self) -> list[str]:
        """The provider aliases the resources were made with, such as us_east_1."""
        found = {
            match.group(1)
            for resource in self.resources
            if (match := ALIAS.search(resource.provider))
        }
        return sorted(found)


def _instances(resource: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for instance in resource.get("instances") or []:
        if isinstance(instance, dict):
            yield instance


def parse(text: str) -> Inventory:
    try:
        document = json.loads(text)
        resources = document["resources"]
        outputs = document.get("outputs") or {}
        if not isinstance(resources, list) or not isinstance(outputs, dict):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        raise CloudError(
            "The platform state in the bucket is not something I can read. I changed nothing. "
            "Look at it with tofu by hand."
        ) from None
    found: list[Resource] = []
    account: str | None = None
    for item in resources:
        if not isinstance(item, dict):
            continue
        for instance in _instances(item):
            attributes = instance.get("attributes")
            attributes = attributes if isinstance(attributes, dict) else {}
            if item.get("mode") == "data":
                if item.get("type") == "aws_caller_identity" and item.get("name") == "routing":
                    account = str(attributes.get("account_id") or "") or account
                continue
            found.append(
                Resource(
                    type=str(item.get("type", "")),
                    name=str(item.get("name", "")),
                    module=str(item.get("module") or ""),
                    index=instance.get("index_key"),
                    provider=str(item.get("provider", "")),
                    attributes=attributes,
                )
            )
    serial = document.get("serial")
    return Inventory(
        tuple(found),
        account,
        outputs,
        str(document.get("lineage") or ""),
        serial if isinstance(serial, int) and not isinstance(serial, bool) else -1,
    )
