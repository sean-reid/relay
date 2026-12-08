"""Say which CI job groups a change needs, from the changed paths on standard input.

    git diff --no-renames --name-only BASE HEAD | python3 scripts/ci_changes.py

Prints `python=`, `dashboard=`, `infra=`, `cloud=` and `pages=` lines, each `true` or `false`. A path
this file does not know turns every group on.

A last line, `heavy=`, says whether the jobs that nothing in LEAF can change must run: it is `python`
unless --narrow is given, and with it a change that touches only LEAF files turns it off.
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
        "scripts/package-api.sh",
        "scripts/package-broker.sh",
        "scripts/deploy_dashboard.py",
        "scripts/ci_cloud_tests.py",
        "uv.lock",
        ".python-version",
    ),
    "pages": ("site/", "skills/", "tests/pages/"),
}
LEAF = (
    "packages/cloud/",
    "scripts/ci_cloud_tests.py",
    "scripts/tests/test_ci_cloud_groups.py",
    "scripts/tests/test_ci_cloud_tests.py",
    "scripts/tests/test_cloud_tests_leave_no_aws_variables.py",
)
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


def heavy(paths: Iterable[str], narrow: bool = False) -> bool:
    """Whether the jobs outside the leaf must run: any python path, or one nobody listed, counts,
    and with `narrow` a path under LEAF does not."""
    for path in paths:
        if path in NO_JOBS:
            continue
        if not any(path.startswith(PREFIXES[group]) for group in GROUPS):
            return True
        if path.startswith(PREFIXES["python"]) and not (narrow and path.startswith(LEAF)):
            return True
    return False


def main(argv: list[str]) -> int:
    paths = [line.strip() for line in sys.stdin if line.strip()]
    for group, on in needed(paths).items():
        print(f"{group}={'true' if on else 'false'}")
    print(f"heavy={'true' if heavy(paths, '--narrow' in argv) else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
