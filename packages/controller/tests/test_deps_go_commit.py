"""What the Go ecosystem asks of a real git commit: the vendor check, workspaces whose members
need each other, and the limits on what is read."""

import pytest
from deps_git import commit_source
from deps_go_lock import SYNC, TEXT, gomod, sums

from relay_controller import deps_go
from relay_controller.deps import read_files
from relay_controller.deps_go import GO
from relay_controller.deps_types import Chosen, DependencyError


def chosen(files: dict[str, bytes]) -> Chosen | None:
    source = commit_source(files)
    return deps_go.choose(read_files(GO, source), source.committed)


def names(found: Chosen | None) -> list[str]:
    assert found is not None
    return [line.split()[0] for line in (found.text or "").splitlines()]


APP = {"go.mod": gomod(f"require {TEXT}"), "go.sum": sums(TEXT)}


def test_a_root_module_is_chosen_from_a_real_commit_without_a_rooted_path_reaching_git() -> None:
    assert names(chosen(APP)) == ["golang.org/x/text"]


@pytest.mark.parametrize(
    "files",
    [
        {"go.mod": b"frobnicate\n", "go.sum": b"not a sum"},
        {"go.mod": gomod(f"require {TEXT}", go="1.99"), "go.sum": sums(TEXT)},
        {**APP, "go.sum": b"#" * (6 << 20)},
        {"go.mod": b"module x\n\nreplace a => ../b\n", "go.sum": b""},
    ],
)
def test_a_committed_vendor_directory_wins_before_anything_is_parsed_or_refused(
    files: dict[str, bytes],
) -> None:
    assert chosen({**files, "vendor/modules.txt": b"# x\n"}) is None


def test_a_committed_vendor_directory_wins_over_a_workspace_that_is_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deps_go, "MAX_MORE", 4)
    members = {f"m{i}/go.mod": gomod(module=f"example.com/m{i}") for i in range(5)}
    work = b"go 1.27\n\nuse (\n" + b"".join(f"\t./m{i}\n".encode() for i in range(5)) + b")\n"
    files = {"go.work": work, **members}
    with pytest.raises(DependencyError, match=r"go\.work uses 5 modules"):
        chosen(files)
    assert chosen({**files, "vendor/modules.txt": b"# x\n"}) is None


def test_a_member_that_commits_its_vendor_directory_wins() -> None:
    work = {
        "go.work": b"go 1.27\n\nuse ./a\n",
        "a/go.mod": gomod(f"require {TEXT}"),
        "a/go.sum": sums(TEXT),
    }
    assert chosen(work) is not None
    assert chosen({**work, "a/vendor/modules.txt": b"# x\n"}) is None


def members(extra: str = "") -> dict[str, bytes]:
    return {
        "go.work": b"go 1.27\n\nuse (\n\t./a\n\t./b\n)\n" + extra.encode(),
        "a/go.mod": gomod(f"require {TEXT}", module="example.com/a"),
        "a/go.sum": sums(TEXT),
        "b/go.mod": gomod(
            "require example.com/a v0.0.0", f"require {SYNC}", module="example.com/b"
        ),
        "b/go.sum": sums(SYNC),
    }


def test_a_workspace_member_that_requires_another_member_needs_no_hash_for_it() -> None:
    assert names(chosen(members())) == ["golang.org/x/sync", "golang.org/x/text"]


def test_a_module_that_is_not_a_member_still_needs_its_hash() -> None:
    files = members()
    files["b/go.mod"] = gomod("require example.com/other v0.0.0", module="example.com/b")
    with pytest.raises(
        DependencyError, match=r"example\.com/other v0\.0\.0 is required by b/go\.mod"
    ):
        chosen(files)


def test_nested_modules_past_the_limit_are_left_out_without_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deps_go, "MAX_MORE", 4)
    files = dict(APP)
    for i, version in enumerate(("v0.1.0", "v0.2.0", "v0.3.0")):
        mod = f"example.com/n{i} {version}"
        files[f"n{i}/go.mod"] = gomod(f"require {mod}", module=f"example.com/nested{i}")
        files[f"n{i}/go.sum"] = sums(mod)
    assert names(chosen(files)) == ["example.com/n0", "example.com/n1", "golang.org/x/text"]


def test_a_workspace_over_the_limit_is_refused_with_a_sentence_that_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deps_go, "MAX_MORE", 4)
    files = {"go.work": b"go 1.27\n\nuse (\n\t./a\n\t./b\n\t./c\n)\n"}
    for name in "abc":
        files[f"{name}/go.mod"] = gomod(module=f"example.com/{name}")
    with pytest.raises(DependencyError, match=r"go\.work uses 3 modules; .* at most 2"):
        chosen(files)


def test_a_commit_with_modules_and_no_root_is_refused_past_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deps_go, "MAX_MORE", 4)
    files = {f"{n}/go.mod": gomod(module=f"example.com/{n}") for n in "abc"}
    with pytest.raises(DependencyError, match=r"3 modules and no root go\.mod or go\.work.* 2"):
        chosen(files)
