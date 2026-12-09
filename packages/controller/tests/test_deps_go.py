import hashlib

import pytest

from relay_controller import deps_go
from relay_controller.deps_go import GO, fetch, install, resolve
from relay_controller.deps_go_fetch import hash1
from relay_controller.deps_types import Chosen, DependencyError


def choose(files: dict[str, bytes], vendored: tuple[str, ...] = ()) -> Chosen | None:
    """What the ecosystem chooses for a commit that holds `files` and the directories `vendored`."""

    def committed(path: str) -> bool:
        return path in vendored or path in files or any(f.startswith(path + "/") for f in files)

    return deps_go.choose(files, committed)


def h(seed: str) -> str:
    return hash1([("x", hashlib.sha256(seed.encode()).hexdigest())])


def sums(*entries: str) -> bytes:
    """go.sum lines for 'module version' entries: an archive hash for each, a go.mod hash for
    each, and a go.mod hash alone for an entry that ends in /go.mod."""
    lines = []
    for entry in entries:
        module, version = entry.split()
        if version.endswith("/go.mod"):
            lines.append(f"{module} {version} {h(entry)}")
        else:
            lines.append(f"{module} {version} {h(entry)}")
            lines.append(f"{module} {version}/go.mod {h(entry + '/go.mod')}")
    return ("\n".join(lines) + "\n").encode()


def gomod(*lines: str, go: str = "1.27", module: str = "example.com/app") -> bytes:
    return "\n".join([f"module {module}", "", f"go {go}", "", *lines, ""]).encode()


TEXT = "golang.org/x/text v0.44.0"
SYNC = "golang.org/x/sync v0.25.0"
APP = {
    "go.mod": gomod(f"require ({chr(10)}\t{TEXT}{chr(10)}\t{SYNC} // indirect{chr(10)})"),
    "go.sum": sums(TEXT, SYNC),
}


def listing(files: dict[str, bytes]) -> list[list[str]]:
    chosen = choose(files)
    assert chosen is not None
    assert chosen.text is not None
    return [line.split() for line in chosen.text.splitlines()]


def refusal(files: dict[str, bytes]) -> str:
    with pytest.raises(DependencyError) as caught:
        choose(files)
    return str(caught.value)


def test_every_required_module_has_an_archive_and_its_go_mod_hash() -> None:
    found = listing(APP)
    assert [row[:2] for row in found] == [
        ["golang.org/x/sync", "v0.25.0"],
        ["golang.org/x/text", "v0.44.0"],
    ]
    assert found[1] == ["golang.org/x/text", "v0.44.0", h(TEXT), h(TEXT + "/go.mod")]


def test_a_module_go_sum_knows_but_no_go_mod_requires_is_not_fetched_whole() -> None:
    files = {**APP, "go.sum": APP["go.sum"] + sums("github.com/big/test-only v1.0.0")}
    found = {row[0]: row for row in listing(files)}
    assert found["github.com/big/test-only"][2] == "-"
    assert found["github.com/big/test-only"][3] == h("github.com/big/test-only v1.0.0/go.mod")
    assert found["golang.org/x/text"][2] != "-"


def test_a_module_with_only_a_go_mod_hash_in_go_sum_is_fetched_as_a_go_mod() -> None:
    files = {**APP, "go.sum": APP["go.sum"] + sums("github.com/graph/only v1.0.0/go.mod")}
    found = {row[0]: row for row in listing(files)}
    assert found["github.com/graph/only"][2] == "-"


def test_the_list_does_not_depend_on_the_order_of_the_lock() -> None:
    lines = APP["go.sum"].decode().splitlines()
    shuffled = {**APP, "go.sum": ("\n".join(reversed(lines)) + "\n").encode()}
    one, two = choose(APP), choose(shuffled)
    assert one is not None
    assert two is not None
    assert resolve(one, one.text or "").digest == resolve(two, two.text or "").digest


def test_the_names_are_the_modules_that_have_an_archive() -> None:
    files = {**APP, "go.sum": APP["go.sum"] + sums("github.com/graph/only v1.0.0/go.mod")}
    chosen = choose(files)
    assert chosen is not None
    found = resolve(chosen, chosen.text or "")
    assert found.names == {"golang.org/x/text@v0.44.0", "golang.org/x/sync@v0.25.0"}
    assert found.count == 2


def test_a_required_module_with_no_go_sum_at_all_is_named() -> None:
    says = refusal({"go.mod": APP["go.mod"]})
    assert "golang.org/x/sync v0.25.0" in says or "golang.org/x/text v0.44.0" in says
    assert "go mod tidy" in says


def test_a_required_module_without_a_go_mod_hash_is_refused() -> None:
    only_archive = f"{TEXT.split()[0]} {TEXT.split()[1]} {h('a')}\n{sums(SYNC).decode()}"
    says = refusal({**APP, "go.sum": only_archive.encode()})
    assert TEXT in says


def test_a_requirement_with_only_a_go_mod_hash_is_kept_without_an_archive() -> None:
    files = {
        "go.mod": gomod(f"require {TEXT}", "require github.com/pin/only v1.0.0 // indirect"),
        "go.sum": sums(TEXT, "github.com/pin/only v1.0.0/go.mod"),
    }
    found = {row[0]: row for row in listing(files)}
    assert found["github.com/pin/only"][2] == "-"


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"go.mod": gomod(), "go.sum": b""},
        {"go.mod": gomod(), "go.sum": sums(TEXT)},
        {
            "go.mod": gomod("require example.com/lib v0.0.0", "replace example.com/lib => ./lib"),
            "lib/go.mod": gomod(module="example.com/lib"),
        },
        {"go.sum": sums(TEXT)},
    ],
)
def test_nothing_is_chosen_when_there_is_no_third_party_module(files: dict[str, bytes]) -> None:
    assert choose(files) is None


def test_a_committed_vendor_directory_wins() -> None:
    assert choose(APP) is not None
    assert choose({**APP, "vendor/modules.txt": b"# x\n"}) is None
    assert choose(APP, vendored=("vendor",)) is None


def test_a_workspace_member_that_commits_its_vendor_directory_wins() -> None:
    assert choose(WORK) is not None
    assert choose(WORK, vendored=("b/vendor",)) is None


def test_a_nested_module_outside_the_root_that_commits_its_vendor_directory_does_not_decide() -> (
    None
):
    files = {**APP, "sub/go.mod": gomod(module="example.com/sub")}
    assert choose(files, vendored=("sub/vendor",)) is not None


def test_a_go_line_newer_than_the_image_is_refused() -> None:
    for go in ("1.28", "1.27.5", "1.28rc1", "2.0"):
        says = refusal({**APP, "go.mod": gomod(f"require {TEXT}", go=go)})
        assert "Go 1.27.4" in says
        assert "go.mod asks for go" in says


@pytest.mark.parametrize("go", ["1.27", "1.27.4", "1.21", "1.17", "1.27rc1"])
def test_a_go_line_the_image_can_build_is_accepted(go: str) -> None:
    assert choose({**APP, "go.mod": gomod(f"require {TEXT}", go=go)}) is not None


@pytest.mark.parametrize(
    "line", ["toolchain go1.28.1", "toolchain go1.27.4", "toolchain go1.27.2", "toolchain default"]
)
def test_a_toolchain_line_changes_nothing_because_go_ignores_it_offline(line: str) -> None:
    assert choose({**APP, "go.mod": gomod(f"require {TEXT}", line)}) is not None


def test_a_replacement_by_a_directory_inside_the_repository_needs_nothing_fetched() -> None:
    files = {
        "go.mod": gomod(
            f"require ({chr(10)}\texample.com/lib v0.0.0{chr(10)}\t{TEXT}{chr(10)})",
            "replace example.com/lib => ./lib",
        ),
        "go.sum": sums(TEXT),
        "lib/go.mod": gomod(module="example.com/lib"),
    }
    assert [row[0] for row in listing(files)] == ["golang.org/x/text"]


@pytest.mark.parametrize("target", ["../lib", "../../lib", "/srv/lib", "./../lib", ".\\lib", ".."])
def test_a_replacement_by_a_directory_outside_the_repository_is_refused(target: str) -> None:
    files = {
        **APP,
        "go.mod": gomod(
            f"require {TEXT}",
            "require example.com/lib v0.0.0",
            f"replace example.com/lib => {target}",
        ),
    }
    says = refusal(files)
    assert "example.com/lib" in says
    assert "repository" in says


def test_a_replacement_that_climbs_out_from_a_nested_module_is_refused() -> None:
    files = {
        "sub/go.mod": gomod(
            f"require {TEXT}",
            "require example.com/lib v0.0.0",
            "replace example.com/lib => ../../lib",
            module="example.com/sub",
        ),
        "sub/go.sum": sums(TEXT),
    }
    assert "outside the repository" in refusal(files)


def test_a_replacement_that_climbs_to_a_directory_still_inside_is_accepted() -> None:
    files = {
        "lib/go.mod": gomod(module="example.com/lib"),
        "sub/go.mod": gomod(
            f"require {TEXT}",
            "require example.com/lib v0.0.0",
            "replace example.com/lib => ../lib",
            module="example.com/sub",
        ),
        "sub/go.sum": sums(TEXT),
    }
    assert [row[0] for row in listing(files)] == ["golang.org/x/text"]


def test_a_replacement_directory_with_no_go_mod_in_the_commit_is_refused() -> None:
    files = {
        **APP,
        "go.mod": gomod(
            f"require {TEXT}",
            "require example.com/lib v0.0.0",
            "replace example.com/lib => ./missing",
        ),
    }
    assert "no go.mod in the commit" in refusal(files)


def test_a_replacement_by_another_module_is_fetched_under_its_own_name() -> None:
    other = "example.net/fork v1.2.3"
    files = {
        "go.mod": gomod(f"require {TEXT}", f"replace {TEXT.split()[0]} => {other}"),
        "go.sum": sums(other),
    }
    found = {row[0]: row for row in listing(files)}
    assert found["example.net/fork"][1] == "v1.2.3"
    assert found["example.net/fork"][2] != "-"
    assert "golang.org/x/text" not in found


def test_a_replacement_that_go_sum_does_not_cover_is_named() -> None:
    files = {
        "go.mod": gomod(f"require {TEXT}", "replace golang.org/x/text => example.net/fork v1.2.3"),
        "go.sum": sums(TEXT),
    }
    assert "example.net/fork v1.2.3" in refusal(files)


def test_a_replacement_of_one_version_leaves_the_others() -> None:
    other = "example.net/fork v1.2.3"
    files = {
        "go.mod": gomod(
            f"require ({chr(10)}\t{TEXT}{chr(10)}\t{SYNC}{chr(10)})", f"replace {TEXT} => {other}"
        ),
        "go.sum": sums(other, SYNC),
    }
    assert sorted(row[0] for row in listing(files)) == ["example.net/fork", "golang.org/x/sync"]


def test_a_required_version_that_is_also_excluded_is_refused() -> None:
    files = {**APP, "go.mod": gomod(f"require {TEXT}", f"exclude {TEXT}")}
    assert "excludes it" in refusal(files)


def test_an_exclude_of_another_version_and_a_retract_change_nothing() -> None:
    files = {
        **APP,
        "go.mod": gomod(
            f"require {TEXT}",
            "exclude golang.org/x/text v0.1.0",
            "retract (",
            "\tv1.0.0 // oops",
            "\t[v1.1.0, v1.2.0]",
            ")",
        ),
    }
    assert [row[0] for row in listing(files)] == ["golang.org/x/sync", "golang.org/x/text"]


@pytest.mark.parametrize(
    "module",
    [
        "corp/internal",
        "localhost/x",
        "https://example.com/x",
        "example.com/../x",
        "example.com/x y",
        "example.com/x;rm",
        "-flag.example.com/x",
        "example.com//x",
        "example.com/x/",
    ],
)
def test_a_module_the_public_proxy_cannot_serve_is_refused(module: str) -> None:
    files = {
        "go.mod": gomod(f'require "{module}" v1.0.0'),
        "go.sum": f"{module.replace(' ', '')} v1.0.0 {h('a')}\n{module.replace(' ', '')} v1.0.0/go.mod {h('b')}\n".encode(),
    }
    with pytest.raises(DependencyError):
        choose(files)


@pytest.mark.parametrize(
    "version", ["latest", "master", "v1", "v1.2", "1.2.3", "v1.2.3;x", "v1.2.3+meta"]
)
def test_a_version_that_is_not_a_release_is_refused(version: str) -> None:
    files = {
        "go.mod": gomod(f"require example.com/x {version}"),
        "go.sum": f"example.com/x {version} {h('a')}\nexample.com/x {version}/go.mod {h('b')}\n".encode(),
    }
    with pytest.raises(DependencyError, match=r"example\.com/x"):
        choose(files)


@pytest.mark.parametrize(
    "version",
    ["v1.2.3", "v0.0.0-20240101000000-abcdefabcdef", "v2.0.0+incompatible", "v1.0.0-rc.1"],
)
def test_release_pseudo_and_incompatible_versions_are_accepted(version: str) -> None:
    files = {
        "go.mod": gomod(f"require example.com/x {version}"),
        "go.sum": sums(f"example.com/x {version}"),
    }
    assert listing(files)[0][1] == version


@pytest.mark.parametrize(
    ("line", "says"),
    [
        ("golang.org/x/text v0.44.0 sha1:" + "a" * 40, "line 1"),
        ("golang.org/x/text v0.44.0", "line 1"),
        ("golang.org/x/text v0.44.0 h1:short=", "line 1"),
        ("golang.org/x/text v0.44.0 h1:" + "A" * 43 + "= trailing", "line 1"),
    ],
)
def test_a_go_sum_line_that_is_not_an_h1_hash_is_refused_with_its_number(
    line: str, says: str
) -> None:
    assert says in refusal({**APP, "go.sum": line.encode()})


def test_two_different_hashes_for_one_module_are_refused() -> None:
    again = f"golang.org/x/text v0.44.0 {h('another')}\n".encode()
    assert "two different hashes" in refusal({**APP, "go.sum": APP["go.sum"] + again})


def test_two_go_sum_files_that_disagree_are_refused() -> None:
    files = {
        "a/go.mod": gomod(f"require {TEXT}", module="example.com/a"),
        "a/go.sum": sums(TEXT),
        "b/go.mod": gomod(f"require {TEXT}", module="example.com/b"),
        "b/go.sum": f"golang.org/x/text v0.44.0 {h('x')}\ngolang.org/x/text v0.44.0/go.mod {h('y')}\n".encode(),
    }
    assert "different hashes" in refusal(files)


def test_a_module_older_than_graph_pruning_takes_every_archive_go_sum_names() -> None:
    files = {"go.mod": gomod(f"require {TEXT}", go="1.16"), "go.sum": sums(TEXT, SYNC)}
    assert [row[0] for row in listing(files) if row[2] != "-"] == [
        "golang.org/x/sync",
        "golang.org/x/text",
    ]
    files = {
        "go.mod": f"module example.com/app\n\nrequire {TEXT}\n".encode(),
        "go.sum": sums(TEXT, SYNC),
    }
    assert len([row for row in listing(files) if row[2] != "-"]) == 2


def test_nested_modules_each_use_their_own_go_sum() -> None:
    files = {
        "go.mod": gomod(f"require {TEXT}", module="example.com/root"),
        "go.sum": sums(TEXT),
        "tools/go.mod": gomod(f"require {SYNC}", module="example.com/tools"),
        "tools/go.sum": sums(SYNC),
    }
    assert sorted(row[0] for row in listing(files)) == ["golang.org/x/sync", "golang.org/x/text"]


def test_a_nested_module_with_no_go_sum_of_its_own_does_not_block_the_root() -> None:
    files = {
        "go.mod": gomod(f"require {TEXT}", module="example.com/root"),
        "go.sum": sums(TEXT),
        "tools/go.mod": gomod(f"require {SYNC}", module="example.com/tools"),
    }
    assert [row[0] for row in listing(files)] == ["golang.org/x/text"]


def test_a_broken_nested_module_does_not_block_the_root_and_a_good_one_still_counts() -> None:
    files = {
        "go.mod": gomod(f"require {TEXT}", module="example.com/root"),
        "go.sum": sums(TEXT),
        "bad/go.mod": gomod("require example.com/x v1.0.0", "replace example.com/x => ../../x"),
        "worse/go.mod": b"frobnicate\n",
        "good/go.mod": gomod(f"require {SYNC}", module="example.com/good"),
        "good/go.sum": sums(SYNC),
    }
    assert [row[0] for row in listing(files)] == ["golang.org/x/sync", "golang.org/x/text"]


def test_a_repository_with_no_root_module_needs_every_module_to_be_usable() -> None:
    files = {
        "a/go.mod": gomod(f"require {TEXT}", module="example.com/a"),
        "a/go.sum": sums(TEXT),
        "b/go.mod": gomod(f"require {SYNC}", module="example.com/b"),
    }
    assert "golang.org/x/sync v0.25.0 is required by b/go.mod" in refusal(files)


def test_a_nested_module_that_agrees_on_a_hash_adds_the_archive_the_root_only_pins() -> None:
    files = {
        "go.mod": gomod(f"require {TEXT}", module="example.com/root"),
        "go.sum": sums("golang.org/x/text v0.44.0/go.mod"),
        "sub/go.mod": gomod(f"require {TEXT}", module="example.com/sub"),
        "sub/go.sum": sums(TEXT),
    }
    assert listing(files)[0][2] == h(TEXT)


@pytest.mark.parametrize("directory", ["testdata/mod", ".hidden/m", "_skip/m", "a/testdata/m"])
def test_go_mod_files_go_ignores_are_ignored(directory: str) -> None:
    files = {
        **APP,
        f"{directory}/go.mod": gomod("require example.com/ghost v9.9.9", module="x.test/m"),
    }
    assert [row[0] for row in listing(files)] == ["golang.org/x/sync", "golang.org/x/text"]


WORK = {
    "go.work": b"go 1.27\n\nuse (\n\t./a\n\t./b\n)\n",
    "a/go.mod": gomod(f"require {TEXT}", module="example.com/a"),
    "a/go.sum": sums(TEXT),
    "b/go.mod": gomod(f"require {SYNC}", module="example.com/b"),
    "b/go.sum": sums(SYNC),
}


def test_a_workspace_reads_the_modules_it_uses() -> None:
    assert sorted(row[0] for row in listing(WORK)) == ["golang.org/x/sync", "golang.org/x/text"]


def test_a_workspace_takes_hashes_from_go_work_sum_and_every_go_sum() -> None:
    files = {**WORK, "b/go.sum": b"", "go.work.sum": sums(SYNC)}
    assert sorted(row[0] for row in listing(files)) == ["golang.org/x/sync", "golang.org/x/text"]
    files = {**WORK, "b/go.sum": b"", "a/go.sum": sums(TEXT, SYNC)}
    assert len(listing(files)) == 2


def test_a_module_the_workspace_does_not_use_is_left_alone() -> None:
    files = {**WORK, "go.work": b"go 1.27\n\nuse ./a\n"}
    assert [row[0] for row in listing(files)] == ["golang.org/x/text"]


@pytest.mark.parametrize("use", ["../elsewhere", "/abs", "./missing"])
def test_a_workspace_member_outside_the_commit_is_refused(use: str) -> None:
    says = refusal({**WORK, "go.work": f"go 1.27\n\nuse {use}\n".encode()})
    assert use in says


def test_a_workspace_with_a_newer_go_line_is_refused() -> None:
    assert "go.work asks for go 1.28" in refusal({**WORK, "go.work": b"go 1.28\n\nuse ./a\n"})


def test_a_workspace_replacement_outside_the_repository_is_refused() -> None:
    files = {**WORK, "go.work": b"go 1.27\n\nuse ./a\n\nreplace example.com/x => ../x\n"}
    files["a/go.mod"] = gomod(
        f"require {TEXT}", "require example.com/x v0.0.0", module="example.com/a"
    )
    assert "outside the repository" in refusal(files)


@pytest.mark.parametrize(
    "text",
    [
        "frobnicate x\n",
        "require (\n\tgolang.org/x/text v0.44.0\n",
        'require "unterminated v1.0.0\n',
        'require "a\\x41" v1.0.0\n',
        "replace a b\n",
        "replace a => b c d\n",
    ],
)
def test_a_go_mod_that_cannot_be_read_as_data_is_refused(text: str) -> None:
    with pytest.raises(DependencyError):
        choose({**APP, "go.mod": gomod() + text.encode()})


def test_comments_quotes_and_blocks_are_read_the_way_go_reads_them() -> None:
    mod = (
        "// the app\nmodule example.com/app // trailing\n\ngo 1.27\n\n"
        'require (\n\t"golang.org/x/text" v0.44.0 // direct\n\t`golang.org/x/sync` v0.25.0\n)\n'
        "godebug (\n\tdefault=go1.21\n)\n"
        "tool golang.org/x/tools/cmd/stringer\n"
        "ignore ./node_modules\n"
    )
    found = listing({**APP, "go.mod": mod.encode()})
    assert [row[0] for row in found] == ["golang.org/x/sync", "golang.org/x/text"]


def test_a_non_utf8_file_is_refused() -> None:
    assert "UTF-8" in refusal({**APP, "go.mod": b"module x\xff\n"})
    assert "UTF-8" in refusal({**APP, "go.sum": b"\xff\xfe"})


def test_a_file_over_the_limit_is_refused() -> None:
    assert "over 5 MiB" in refusal({**APP, "go.sum": b"#" * (6 << 20)})


def test_too_many_go_mod_files_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_go, "MAX_GO_MOD_FILES", 2)
    files = {**APP, "a/go.mod": gomod(module="x.test/a"), "b/go.mod": gomod(module="x.test/b")}
    assert "3 go.mod files" in refusal(files)


def test_too_many_modules_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_go, "MAX_MODULES", 1)
    assert "limit is 1" in refusal(APP)


def test_a_tampered_list_is_refused_when_it_is_resolved() -> None:
    chosen = choose(APP)
    assert chosen is not None
    good = chosen.text or ""
    for bad in (
        good + "x.test/y v1.0.0 - -\n",
        good + good.splitlines()[0] + "\n",
        "golang.org/x/text v0.44.0 -\n",
        "--help v1.0.0 - " + h("a") + "\n",
        f"golang.org/x/text v0.44.0 {h('a')} {h('b')} extra\n",
        f"golang.org/x/text $(id) {h('a')} {h('b')}\n",
        f"golang.org/x/text v0.44.0 {h('a')} sha256:{'a' * 64}\n",
    ):
        with pytest.raises(DependencyError):
            resolve(chosen, bad)


def test_the_install_never_puts_a_value_from_the_lock_where_a_shell_or_go_reads_an_option() -> None:
    chosen = choose(APP)
    assert chosen is not None
    step = install(resolve(chosen, chosen.text or ""))
    assert step.argv[:3] == ("sh", "-c", deps_go.INSTALL)
    assert step.argv[3:] == ("sh", "golang.org/x/sync@v0.25.0", "golang.org/x/text@v0.44.0")
    assert not any(word.startswith("-") for word in step.argv[4:])
    assert b"module relay.invalid/install" in step.files["go.mod"]
    assert step.files["go.sum"].decode().count("\n") == 4
    assert step.env["GOPROXY"] == "file:///relay/fetched"
    assert step.env["GOFLAGS"] == "-mod=readonly"
    assert step.env["GOTOOLCHAIN"] == "local"
    assert step.env["GOMODCACHE"] == GO.mount


def test_the_fetch_ships_the_downloader_and_the_list_and_nothing_from_the_repository() -> None:
    chosen = choose(APP)
    assert chosen is not None
    found = resolve(chosen, chosen.text or "")
    step = fetch(found)
    assert set(step.files) == {"fetch.py", "list"}
    assert step.files["list"].decode() == found.text
    assert step.argv == ("python", "/relay/in/fetch.py")


def test_the_ecosystem_is_what_the_sandbox_and_the_proxy_need() -> None:
    assert GO.hosts == ("proxy.golang.org", "storage.googleapis.com")
    assert GO.environments == {"go@1.27"}
    assert GO.variables == {"GOMODCACHE": GO.mount, "GOPROXY": "off", "GOFLAGS": "-mod=readonly"}
    assert GO.reads == ("go.mod", "go.sum", "go.work", "go.work.sum")
