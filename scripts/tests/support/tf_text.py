"""Reading the relay module's OpenTofu text: blocks, statements, their actions and resources."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLATFORM = ROOT / "infra" / "relay"
TEXT = "\n".join(path.read_text("utf-8") for path in sorted(PLATFORM.glob("worker*.tf")))
ALL = "\n".join(path.read_text("utf-8") for path in sorted(PLATFORM.glob("*.tf")))
POLICY = "aws_iam_policy_document"
FLAG = re.compile(
    r"(count|for_each)\s*=\s*[^\n]*(var\.worker_enabled|local\.worker_count|local\.worker_network_count)"
)


def block(kind: str, type_: str, name: str, source: str = TEXT) -> str:
    start = source.index(f'{kind} "{type_}" "{name}"')
    return source[start:].split("\n}\n")[0]


def blocks(kind: str) -> list[str]:
    return [b.split("\n}\n")[0] for b in TEXT.split(f"\n{kind} ")[1:]]


def statements(body: str) -> dict[str, str]:
    found = {}
    for part in body.split("\n  statement {")[1:]:
        found[re.search(r'sid\s*=\s*"(\w+)"', part).group(1)] = part  # type: ignore[union-attr]
    return found


def actions(body: str) -> set[str]:
    match = re.search(r"actions\s*=\s*\[(.*?)\]", body, re.S)
    assert match
    return set(re.findall(r'"([^"]+)"', match.group(1)))


def grants(body: str) -> dict[str, set[str]]:
    return {sid: actions(part) for sid, part in statements(body).items()}


def resources(body: str) -> str:
    start = body.index("resources", body.index("actions")) if "resources" in body else -1
    assert start >= 0
    start = body.index("[", start)
    depth = 0
    for end in range(start, len(body)):
        depth += {"[": 1, "]": -1}.get(body[end], 0)
        if depth == 0:
            break
    return re.sub(r"\s+", " ", body[start : end + 1])
