"""Say which parts a deploy must publish, from the changed paths on standard input.

    git diff --no-renames --name-only LAST HEAD | python3 scripts/deploy_changes.py [--all]

Prints `dashboard=` and `api=` lines, each `true` or `false`. --all turns both on.
"""

import sys
from collections.abc import Iterable, Sequence

PREFIXES = {
    "dashboard": ("dashboard/", "scripts/deploy_dashboard.py"),
    "api": (
        "packages/domain/",
        "packages/routing/",
        "packages/store/",
        "packages/api/",
        "packages/lifecycle/",
        "packages/notify/",
        "pyproject.toml",
        "uv.lock",
        "version.txt",
        "scripts/package-api.sh",
        "scripts/deploy_api.py",
    ),
}


def needed(paths: Iterable[str]) -> dict[str, bool]:
    """The parts whose published files these changed paths can alter.

    An entry ending in a slash is a directory; any other entry is one file, matched exactly.
    """
    found = dict.fromkeys(PREFIXES, False)
    for path in paths:
        for part, prefixes in PREFIXES.items():
            if any(path.startswith(p) if p.endswith("/") else path == p for p in prefixes):
                found[part] = True
    return found


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args not in ([], ["--all"]):
        print(__doc__, file=sys.stderr)
        return 2
    paths = [line.strip() for line in sys.stdin if line.strip()]
    for part, on in needed(paths).items():
        print(f"{part}={'true' if on or args else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
