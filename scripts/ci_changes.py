"""Say which CI job groups a change needs, from the changed paths on standard input.

    git diff --no-renames --name-only BASE HEAD | python3 scripts/ci_changes.py

Prints `python=`, `dashboard=`, `infra=`, `cloud=`, `pages=`, `lean=` and `container=` lines, each `true`
or `false`. A path this file does not know turns every group on.

A last line, `heavy=`, says whether the jobs that nothing in LEAF can change must run: it is `python`
unless --narrow is given, and with it a change that touches only LEAF files turns it off.

With --fast only `python` and `pages` can be true, and `heavy` is false: the run is a push to main, whose
change a pull request already tested in full.
"""

import sys
from collections.abc import Iterable

GROUPS = ("python", "dashboard", "infra", "cloud", "pages", "lean", "container")
FAST = ("python", "pages")
CONTAINER = (
    "packages/api/",
    "packages/auth/",
    "packages/cli/",
    "packages/controller/",
    "packages/domain/",
    "packages/gateway/",
    "packages/publish/",
    "packages/routing/",
    "packages/store/",
    "packages/worker/",
    "scripts/tests/",
    "scripts/ci_shard_plugin.py",
    "scripts/ci_shards.py",
    "scripts/deploy_dashboard.py",
    "dashboard/",
    "schemas/",
    "fixtures/",
    "images/",
    "conftest.py",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    "version.txt",
)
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
        "scripts/ci_cloud_tests.py",
        "scripts/ci_cloud_times.py",
        "scripts/ci_provider_mirror.py",
        "uv.lock",
        ".python-version",
        ".gitattributes",
    ),
    "pages": ("site/", "skills/", "tests/pages/"),
    "lean": (
        "images/lean/",
        "fixtures/handoffs/lean-proof/",
        "packages/controller/src/relay_controller/lean_",
        "packages/controller/src/relay_controller/container",
        "packages/controller/src/relay_controller/check_result.py",
        "packages/controller/src/relay_controller/dockerio.py",
        "packages/controller/src/relay_controller/environments.py",
        "packages/controller/src/relay_controller/sandbox_",
        "packages/controller/src/relay_controller/relay_pipe.py",
        "packages/controller/src/relay_controller/checks.py",
        "packages/controller/tests/conftest.py",
        "packages/controller/tests/lean_",
        "packages/controller/tests/support/lean_",
        "packages/cli/tests/repo_fixture.py",
        "packages/controller/tests/support/sandbox_fixtures.py",
        "packages/controller/tests/test_lean_",
        "packages/domain/src/relay_domain/acceptance.py",
        "packages/domain/src/relay_domain/lean_imports.py",
        "packages/domain/tests/test_lean_",
        "packages/worker/tests/test_script_lean.py",
    ),
    "container": CONTAINER,
}
LEAF = (
    "packages/cloud/",
    "scripts/ci_cloud_tests.py",
    "scripts/ci_cloud_times.py",
    "scripts/tests/test_ci_cloud_groups.py",
    "scripts/tests/test_ci_cloud_tests.py",
    "scripts/tests/test_ci_cloud_times.py",
    "scripts/tests/test_ci_provider_mirror.py",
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
    fast = "--fast" in argv
    for group, on in needed(paths).items():
        print(f"{group}={'true' if on and (group in FAST or not fast) else 'false'}")
    on = heavy(paths, "--narrow" in argv) and not fast
    print(f"heavy={'true' if on else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
