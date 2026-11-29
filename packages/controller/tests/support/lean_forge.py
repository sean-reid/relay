"""Edit lean4export records the way a hostile build could, and run them through the verifier."""

import copy
import json
from pathlib import Path
from typing import Any

Records = list[dict[str, Any]]
DECLARATIONS = ("axiom", "def", "thm", "opaque", "quot", "inductive")
EXPRESSIONS = (
    "bvar",
    "sort",
    "const",
    "app",
    "lam",
    "forallE",
    "letE",
    "proj",
    "natVal",
    "strVal",
)


def read_records(path: Path) -> Records:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def write_records(path: Path, records: Records) -> Path:
    path.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
    return path


class Forge:
    def __init__(self, records: Records) -> None:
        self.records = copy.deepcopy(records)

    def _count(self, key: str) -> int:
        return len([item for item in self.records if key in item])

    def name_parts(self) -> dict[int, tuple[Any, ...]]:
        found: dict[int, tuple[Any, ...]] = {0: ()}
        for item in self.records:
            if "in" in item:
                body = item.get("str") or item["num"]
                part = body["str"] if "str" in item else body["i"]
                found[item["in"]] = (*found[body["pre"]], part)
        return found

    def name(self, text: str) -> int:
        """The id of a dotted name, adding the records for any part that is missing."""
        parts = tuple(int(p) if p.isdigit() else p for p in text.split("."))
        known = {value: key for key, value in self.name_parts().items()}
        current = 0
        for index in range(1, len(parts) + 1):
            prefix = parts[:index]
            if prefix in known:
                current = known[prefix]
                continue
            fresh = self._count("in") + 1
            part = prefix[-1]
            body = (
                {"pre": current, "str": part}
                if isinstance(part, str)
                else {"pre": current, "i": part}
            )
            self.records.append({"in": fresh, "str" if isinstance(part, str) else "num": body})
            known[prefix] = current = fresh
        return current

    @staticmethod
    def _shape(body: dict[str, Any]) -> dict[str, Any]:
        """`body` without what the checkers ignore: binder names, binder info and nondep."""
        return {
            tag: {k: v for k, v in value.items() if k not in ("name", "binderInfo", "nondep")}
            if tag in ("lam", "forallE", "letE")
            else value
            for tag, value in body.items()
        }

    def expr(self, **body: Any) -> int:
        """The id of an expression, reusing an equal record or appending a new one."""
        for item in self.records:
            if "ie" in item and self._shape(
                {k: v for k, v in item.items() if k != "ie"}
            ) == self._shape(body):
                return int(item["ie"])
        fresh = self._count("ie")
        self.records.append({"ie": fresh, **body})
        return fresh

    def declaration(self, kind: str, name: int) -> dict[str, Any]:
        for item in self.records:
            if kind in item and item[kind].get("name") == name:
                return item[kind]  # type: ignore[no-any-return]
        raise KeyError((kind, name))

    def remove(self, kind: str, name: int) -> dict[str, Any]:
        body = self.declaration(kind, name)
        self.records = [item for item in self.records if item.get(kind) is not body]
        return body

    def append(self, kind: str, body: dict[str, Any]) -> None:
        self.records.append({kind: body})

    def prop_forall(self) -> int:
        """`forall p : Prop, p`."""
        sort = self.expr(sort=0)
        bvar = self.expr(bvar=0)
        return self.expr(forallE={"name": 0, "type": sort, "body": bvar, "binderInfo": "default"})

    def lies(self, text: str) -> int:
        """An axiom named `text` that proves everything, appended; returns the name id."""
        name = self.name(text)
        self.append(
            "axiom",
            {"name": name, "levelParams": [], "type": self.prop_forall(), "isUnsafe": False},
        )
        return name

    def prove_with(self, target: int, axiom: int) -> None:
        """Give the theorem `target` the value `axiom <its own statement>`."""
        body = self.remove("thm", target)
        const = self.expr(const={"name": axiom, "us": []})
        body["value"] = self.expr(app={"fn": const, "arg": body["type"]})
        self.append("thm", body)

    def inductive(
        self,
        types: list[str],
        ctors: list[tuple[str, str]],
        recs: list[tuple[str, list[str]]],
        shown: int,
        unsafe: bool = False,
    ) -> dict[str, Any]:
        """Append an inductive record of Prop-valued types, each constructor and recursor made
        up with `shown` as its type, and return it."""
        prop = self.expr(sort=0)
        name = self.name
        body: dict[str, Any] = {
            "types": [
                {
                    "name": name(t),
                    "levelParams": [],
                    "type": prop,
                    "numParams": 0,
                    "numIndices": 0,
                    "all": [name(x) for x in types],
                    "ctors": [name(c) for c, owner in ctors if owner == t],
                    "numNested": 0,
                    "isRec": False,
                    "isReflexive": False,
                    "isUnsafe": unsafe,
                }
                for t in types
            ],
            "ctors": [
                {
                    "name": name(c),
                    "levelParams": [],
                    "type": self.expr(const={"name": name(owner), "us": []}),
                    "induct": name(owner),
                    "cidx": 0,
                    "numParams": 0,
                    "numFields": 0,
                    "isUnsafe": unsafe,
                }
                for c, owner in ctors
            ],
            "recs": [
                {
                    "name": name(r),
                    "levelParams": [],
                    "type": shown,
                    "all": [name(x) for x in owners],
                    "numParams": 0,
                    "numIndices": 0,
                    "numMotives": 1,
                    "numMinors": 1,
                    "rules": [],
                    "k": False,
                    "isUnsafe": unsafe,
                }
                for r, owners in recs
            ],
        }
        self.records.append({"inductive": body})
        return body
