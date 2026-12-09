"""The paths a cargo workspace member pattern matches, in time that grows with the product of the
pattern's and the path's lengths and never with their combinations. Cargo reads the patterns with
the `glob` crate: `*` and `?` stay in one path segment, `[abc]`, `[a-z]` and `[!abc]` pick one
character, and a segment that is only `**` stands for any number of directories."""

import re

WILD = re.compile(r"[*?\[]")
MAX_SEGMENTS = 64

Token = tuple[str, str | tuple[bool, str]]


def is_literal(pattern: str) -> bool:
    return WILD.search(pattern) is None


def _tokens(segment: str) -> list[Token]:
    found: list[Token] = []
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "*":
            if not found or found[-1][0] != "*":
                found.append(("*", ""))
        elif char == "?":
            found.append(("?", ""))
        elif char == "[" and (end := segment.find("]", index + 2)) != -1:
            body = segment[index + 1 : end]
            negated = body[:1] in ("!", "^")
            found.append(("[", (negated, body[1:] if negated else body)))
            index = end
        else:
            found.append(("c", char))
        index += 1
    return found


def _in_set(body: str, char: str) -> bool:
    index = 0
    while index < len(body):
        if index + 2 < len(body) and body[index + 1] == "-":
            if body[index] <= char <= body[index + 2]:
                return True
            index += 3
        else:
            if body[index] == char:
                return True
            index += 1
    return False


def _one(token: Token, char: str) -> bool:
    kind, value = token
    if kind == "?":
        return True
    if kind == "c":
        return value == char
    assert isinstance(value, tuple)
    return _in_set(value[1], char) != value[0]


def segment_matches(pattern: str, text: str) -> bool:
    """Whether one path segment fits one pattern segment: the usual greedy match that remembers
    only the last `*`."""
    tokens = _tokens(pattern)
    t = p = 0
    star = mark = -1
    while t < len(text):
        if p < len(tokens) and tokens[p][0] == "*":
            star, mark = p, t
            p += 1
        elif p < len(tokens) and _one(tokens[p], text[t]):
            p += 1
            t += 1
        elif star != -1:
            mark += 1
            t, p = mark, star + 1
        else:
            return False
    return all(token[0] == "*" for token in tokens[p:])


def matches(pattern: str, path: str) -> bool:
    """Whether the slash-separated `path` fits `pattern`, with `**` as a whole segment matching
    any number of segments. The work is the number of pattern segments times the path's."""
    parts, segments = pattern.strip("/").split("/"), path.strip("/").split("/")
    if len(parts) > MAX_SEGMENTS or len(segments) > MAX_SEGMENTS * 4:
        return False
    # reach[j]: the pattern so far can have consumed exactly the first j path segments
    reach = [True] + [False] * len(segments)
    for part in parts:
        following = [False] * (len(segments) + 1)
        if part == "**":
            seen = False
            for j in range(len(segments) + 1):
                seen = seen or reach[j]
                following[j] = seen
        else:
            for j in range(len(segments)):
                following[j + 1] = reach[j] and segment_matches(part, segments[j])
        reach = following
    return reach[len(segments)]
