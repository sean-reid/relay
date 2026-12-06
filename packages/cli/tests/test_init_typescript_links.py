"""init's warnings about what the lockfile links and the lockfile it finds."""

import json
from pathlib import Path
from typing import Any

from test_init_typescript import node as node
from test_init_typescript import package_warnings, spec_in

from relay_cli.init import initialize
from repo_fixture import Repo

LINK = {
    "packages": {
        "": {"name": "toy"},
        "node_modules/helper": {"resolved": "tools/helper", "link": True},
        "tools/helper": {"name": "helper", "version": "1.0.0"},
        "node_modules/zod": {"version": "4.6.7", "resolved": "https://registry.example/zod.tgz"},
    }
}


def warnings_for(repo: Repo, tmp_path: Path, writable: list[str]) -> list[str]:
    def change(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = writable

    made = initialize(spec_in(tmp_path, change), tmp_path / "handoff", repo.root)
    assert made.problems == []
    return [warning for warning in made.warnings if "links into" in warning]


def link_the_helper(repo: Repo) -> None:
    repo.write("package-lock.json", json.dumps(LINK))
    repo.write("tools/helper/index.js", "module.exports = 1;\n")
    repo.commit("link a helper")


WARNING = (
    "task toy may write tools/helper, which package-lock.json links into node_modules, "
    "and no protected path of its checks covers it"
)


def test_a_linked_directory_the_task_may_write_and_no_check_protects_is_warned_of(
    node: Repo, tmp_path: Path
) -> None:
    link_the_helper(node)
    assert warnings_for(node, tmp_path, ["src/**", "tools/**"]) == [WARNING]


def test_a_linked_directory_the_task_may_not_write_gets_no_warning(
    node: Repo, tmp_path: Path
) -> None:
    link_the_helper(node)
    assert warnings_for(node, tmp_path, ["src/**"]) == []


def test_a_linked_directory_a_stated_protected_path_covers_gets_no_warning(
    node: Repo, tmp_path: Path
) -> None:
    link_the_helper(node)

    def protect(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["src/**", "tools/**"]
        for check in data["checks"]:
            check["protected_paths"] = ["tools/**"]

    made = initialize(spec_in(tmp_path, protect), tmp_path / "handoff", node.root)
    assert not [warning for warning in made.warnings if "links into" in warning]


def test_a_lockfile_with_no_links_and_a_missing_lockfile_get_no_warning(
    node: Repo, tmp_path: Path
) -> None:
    assert warnings_for(node, tmp_path, ["src/**", "lib/**"]) == []
    node.git("rm", "-q", "package-lock.json")
    node.commit("no lockfile")
    assert warnings_for(node, tmp_path / "again", ["src/**", "lib/**"]) == []


def test_a_lockfile_that_is_not_json_gets_no_warning_from_this_check(
    node: Repo, tmp_path: Path
) -> None:
    node.write("package-lock.json", "not json")
    node.commit("break the lockfile")
    assert warnings_for(node, tmp_path, ["src/**", "lib/**"]) == []


def test_a_shrinkwrap_file_stands_in_for_the_lockfile(node: Repo, tmp_path: Path) -> None:
    node.git("mv", "package-lock.json", "npm-shrinkwrap.json")
    node.commit("shrinkwrap")
    assert package_warnings(node, tmp_path) == []
