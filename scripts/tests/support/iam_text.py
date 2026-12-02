"""The worker role's statements, read from `infra/platform/worker_iam.tf`, and what they allow.

`allows` follows the IAM rules the role relies on: an action on a resource is allowed when a
statement lists the action and the resource and every condition holds. `ForAllValues` on
`dynamodb:LeadingKeys` holds when each key of the check matches a listed value, and `Null` set
to false holds when the check carries a key. A transaction is checked one item at a time, a
`BatchGetItem` with every item's partition key in one check.
"""

import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORKER_IAM = ROOT / "infra" / "platform" / "worker_iam.tf"
LEADING = "dynamodb:LeadingKeys"
PREFIX = "s3:prefix"


@dataclass(frozen=True)
class Condition:
    test: str
    variable: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class Statement:
    sid: str
    actions: frozenset[str]
    resources: tuple[tuple[str, str, str], ...]
    conditions: tuple[Condition, ...]


def _brackets(text: str, start: int) -> str:
    depth = 0
    for end in range(start, len(text)):
        depth += {"[": 1, "]": -1}.get(text[end], 0)
        if depth == 0:
            return text[start + 1 : end]
    raise ValueError("unbalanced brackets")


def _list(text: str, name: str) -> str:
    match = re.search(rf"\b{name}\s*=\s*\[", text)
    assert match, name
    return _brackets(text, match.end() - 1)


def _locals(text: str) -> dict[str, tuple[str, ...]]:
    found = {}
    for match in re.finditer(r"^\s*(worker_\w+)\s*=\s*\[", text, re.M):
        found[match.group(1)] = tuple(re.findall(r'"([^"]*)"', _brackets(text, match.end() - 1)))
    return found


def _resource(text: str) -> tuple[str, str, str]:
    """(service, bucket role or table, path): the table and indexes are `table` and `index`."""
    text = text.strip().strip('"')
    if text == "*" or text.startswith("data.aws_kms_alias."):
        return ("other", text, "")
    if (
        found := re.fullmatch(r"\$\{aws_dynamodb_table\.main\.arn\}/index/([\w*]+)", text)
    ) is not None:
        return ("dynamodb", "index", found.group(1))
    if text == "aws_sns_topic.owner.arn":
        return ("sns", "owner", "")
    if text == "aws_lambda_alias.broker_live[0].arn":
        return ("lambda", "live", "")
    if text == "aws_lambda_function.broker[0].arn":
        return ("lambda", "function", "")
    if text == "aws_dynamodb_table.main.arn":
        return ("dynamodb", "table", "")
    bucket = re.fullmatch(r'\$?\{?aws_s3_bucket\.data\["(\w+)"\]\.arn\}?(?:/(.*))?', text)
    if bucket is not None:
        return ("s3", bucket.group(1), bucket.group(2) or "")
    raise ValueError(f"a resource this reader does not know: {text}")


def _conditions(part: str, known: dict[str, tuple[str, ...]]) -> tuple[Condition, ...]:
    found = []
    for body in part.split("condition {")[1:]:
        test = re.search(r'test\s*=\s*"([^"]+)"', body)
        variable = re.search(r'variable\s*=\s*"([^"]+)"', body)
        inline = re.search(r"values\s*=\s*\[", body)
        named = re.search(r"values\s*=\s*local\.(\w+)", body)
        assert test
        assert variable
        if inline:
            values = tuple(re.findall(r'"([^"]*)"', _brackets(body, inline.end() - 1)))
        else:
            assert named
            values = known[named.group(1)]
        found.append(Condition(test.group(1), variable.group(1), values))
    return tuple(found)


def statements(text: str | None = None) -> list[Statement]:
    """The table, bucket, topic and function statements of the worker's own policy document, in file order."""
    text = WORKER_IAM.read_text("utf-8") if text is None else text
    start = text.index('data "aws_iam_policy_document" "worker"')
    body = text[start:].split("\n}\n")[0]
    known = _locals(text)
    found = []
    for part in body.split("\n  statement {")[1:]:
        sid = re.search(r'sid\s*=\s*"(\w+)"', part)
        assert sid
        actions = frozenset(re.findall(r'"([^"]+)"', _list(part, "actions")))
        if not all(
            action.startswith(("dynamodb:", "s3:", "sns:", "lambda:")) for action in actions
        ):
            continue
        found.append(
            Statement(
                sid.group(1),
                actions,
                tuple(_resource(r) for r in _split(_list(part, "resources"))),
                _conditions(part, known),
            )
        )
    return found


def _split(text: str) -> list[str]:
    """The entries of a resource list, whole, whatever brackets they hold."""
    entries, depth, current = [], 0, ""
    for char in text:
        depth += {"[": 1, "]": -1, "{": 1, "}": -1}.get(char, 0)
        if char == "," and depth == 0:
            entries.append(current)
            current = ""
        else:
            current += char
    return [entry for entry in [*entries, current] if entry.strip()]


def like(pattern: str, value: str) -> bool:
    expression = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(expression, value, re.S) is not None


@dataclass(frozen=True)
class Check:
    """One IAM check the recording produced."""

    action: str
    service: str
    resource: str
    name: str
    keys: tuple[str, ...]
    path: str


def holds(condition: Condition, check: Check) -> bool:
    test = condition.test
    if condition.variable == LEADING:
        if test == "Null":
            return (condition.values == ("false",)) == bool(check.keys)
        like_all = test.startswith("ForAllValues:String")
        assert like_all, test
        match = like if test.endswith("Like") else (lambda pattern, value: pattern == value)
        return all(any(match(p, key) for p in condition.values) for key in check.keys)
    if condition.variable == PREFIX:
        assert test == "StringLike", test
        return any(like(p, check.path) for p in condition.values)
    raise ValueError(f"a condition this reader does not know: {condition.variable}")


def covers(statement: Statement, check: Check) -> bool:
    """Whether `statement` alone allows `check`."""
    if check.action not in statement.actions:
        return False
    if not any(_on(resource, check) for resource in statement.resources):
        return False
    return all(holds(condition, check) for condition in statement.conditions)


def _on(resource: tuple[str, str, str], check: Check) -> bool:
    service, name, path = resource
    if service != check.service or name != check.name:
        return False
    if check.action == "s3:ListBucket":
        return path == ""
    return like(path, check.path) if service == "s3" else (name == "table" or path == check.path)


def allows(found: list[Statement], check: Check) -> bool:
    return any(covers(statement, check) for statement in found)


def unused(found: list[Statement], checks: list[Check]) -> list[str]:
    """What the statements grant that no check needed: an action, a leading key value, a
    prefix, a bucket or an object path pattern, each named with its statement."""
    extra = []
    for statement in found:
        mine = [c for c in checks if covers(statement, c)]
        for action in sorted(statement.actions):
            if not any(c.action == action for c in mine):
                extra.append(f"{statement.sid}: action {action}")
        for resource in statement.resources:
            service, name, path = resource
            if service == "other":
                continue
            if path.split("/")[0] == "*" or not any(_on(resource, c) for c in mine):
                extra.append(f"{statement.sid}: resource {name}{'/' + path if path else ''}")
        for condition in statement.conditions:
            if condition.variable not in {LEADING, PREFIX} or condition.test == "Null":
                continue
            for value in condition.values:
                used = [
                    k
                    for c in mine
                    for k in (c.keys if condition.variable == LEADING else (c.path,))
                ]
                if not any(like(value, k) for k in used):
                    extra.append(f"{statement.sid}: {condition.variable} {value}")
    return extra
