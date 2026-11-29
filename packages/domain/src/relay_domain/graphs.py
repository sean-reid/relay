"""Graph checks the manifest validators share."""


def find_cycle(graph: dict[str, tuple[str, ...]]) -> list[str]:
    done: set[str] = set()
    for start in graph:
        if start in done:
            continue
        trail: list[str] = []
        on_trail: set[str] = set()
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, index = stack.pop()
            if index == 0:
                trail.append(node)
                on_trail.add(node)
            deps = graph[node]
            if index < len(deps):
                stack.append((node, index + 1))
                nxt = deps[index]
                if nxt in on_trail:
                    return [*trail[trail.index(nxt) :], nxt]
                if nxt not in done:
                    stack.append((nxt, 0))
            else:
                done.add(node)
                on_trail.discard(node)
                trail.pop()
    return []
