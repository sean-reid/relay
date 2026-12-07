"""Say which CI job groups a change needs, from the changed paths on standard input.

    git diff --no-renames --name-only BASE HEAD | python3 scripts/ci_changes.py

Prints `python=`, `dashboard=`, `infra=`, `cloud=` and `pages=` lines, each `true` or `false`. A path
this file does not know turns every group on.
"""

import sys
from collections.abc import Iterable

GROUPS = ("python", "dashboard", "infra", "cloud", "pages")
PREFIXES = {
    "python": (
        "packages/",
        "scripts/",
        "schemas/",
        "fixtures/",
        "images/",
        "dashboard/tests/real/",
        "infra/platform/worker",
        "infra/relay/worker",
        "pyproject.toml",
        "conftest.py",
        "uv.lock",
        ".python-version",
        "version.txt",
    ),
    "dashboard": ("dashboard/",),
    "infra": ("infra/",),
    "cloud": (
        "packages/cloud/",
        "packages/cli/src/relay_cli/config.py",
        "infra/bootstrap/",
        "infra/platform/",
        "infra/relay/",
        "infra/examples/",
        "scripts/package-api.sh",
        "scripts/package-broker.sh",
        "scripts/deploy_dashboard.py",
        "uv.lock",
        ".python-version",
    ),
    "pages": ("site/", "skills/", "tests/pages/"),
}
NO_JOBS = frozenset(
    {
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        "SECURITY.md",
        "CONTRIBUTING.md",
        ".gitignore",
        ".release-please-manifest.json",
        "release-please-config.json",
        ".github/dependabot.yml",
        ".github/workflows/pages.yml",
        ".github/workflows/pr-title.yml",
        ".github/workflows/release-please.yml",
    }
)


def needed(paths: Iterable[str]) -> dict[str, bool]:
    """The groups whose jobs must run for these changed paths."""
    found = dict.fromkeys(GROUPS, False)
    for path in paths:
        matched = [group for group in GROUPS if path.startswith(PREFIXES[group])]
        if not matched and path not in NO_JOBS:
            return dict.fromkeys(GROUPS, True)
        for group in matched:
            found[group] = True
    return found


def main() -> int:
    paths = [line.strip() for line in sys.stdin if line.strip()]
    for group, on in needed(paths).items():
        print(f"{group}={'true' if on else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
