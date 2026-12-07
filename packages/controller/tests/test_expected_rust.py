from pathlib import Path

import pytest
from expected_support import listed

from relay_controller.expected_rust import names_in
from relay_domain.environments import RUST

MANIFEST = '[package]\nname = "toy"\nversion = "0.1.0"\nedition = "2021"\n'
TEST = ("cargo", "test")


def test_test_functions_are_listed_with_their_module_path() -> None:
    source = (
        "#[test]\nfn a() {}\n\n"
        "#[test]\npub fn b() -> Result<(), String> { Ok(()) }\n\n"
        "mod inner {\n    #[test]\n    fn c() {}\n    mod deeper {\n        #[test]\n        fn d() {}\n    }\n}\n"
    )
    assert names_in(source) == ["a", "b", "inner::c", "inner::deeper::d"]


def test_should_panic_and_lint_attributes_keep_a_test() -> None:
    source = '#[allow(unused)]\n#[test]\n#[should_panic(expected = "x")]\nfn a() {}\n'
    assert names_in(source) == ["a"]


@pytest.mark.parametrize(
    "item",
    [
        "#[test]\n#[ignore]\nfn a() {}",
        '#[test]\n#[ignore = "slow"]\nfn a() {}',
        "#[test]\n#[cfg(unix)]\nfn a() {}",
        '#[cfg(feature = "x")]\n#[test]\nfn a() {}',
        "#[cfg_attr(unix, ignore)]\n#[test]\nfn a() {}",
        "#[tokio::test]\nasync fn a() {}",
        "#[test]\nasync fn a() {}",
        "#[test]\nunsafe fn a() {}",
        "#[rstest]\n#[test]\nfn a() {}",
        "#[serial]\n#[test]\nfn a() {}",
        "#[test_case(1)]\nfn a(x: i32) {}",
        "#[test]\nfn a(x: i32) {}",
        "#[test]\nfn a<T>() {}",
        "fn a() {}",
        "#[cfg(test)]\nmod m {\n    #[test]\n    fn a() {}\n}",
        "#[cfg(unix)]\nmod m {\n    #[test]\n    fn a() {}\n}",
        "#[derive(Debug)]\nstruct S;\nimpl S {\n    #[test]\n    fn a() {}\n}",
        "fn outer() {\n    #[test]\n    fn a() {}\n}",
        "macro_rules! t {\n    () => {\n        #[test]\n        fn a() {}\n    };\n}\nt!();",
        "macro_rules! t ( () => ( #[test] fn a() {} ); );",
    ],
)
def test_what_cargo_does_not_run_as_a_plain_test_is_left_out(item: str) -> None:
    assert names_in(item + "\n") == []


def test_the_outer_function_of_nested_test_items_is_kept_and_the_inner_one_is_not() -> None:
    assert names_in("#[test]\nfn a() {\n    #[test]\n    fn inner() {}\n}\n") == ["a"]


def test_an_inner_cfg_attribute_leaves_the_whole_file_out() -> None:
    assert names_in("#![cfg(unix)]\n#[test]\nfn a() {}\n") == []


def test_comments_and_strings_with_test_text_give_no_names() -> None:
    source = (
        "// #[test]\n// fn commented() {}\n/* #[test] fn block() {} /* nested */ #[test] fn also() {} */\n"
        'const S: &str = "#[test] fn in_string() {}";\n'
        'const R: &str = r#"#[test]\nfn in_raw() {}"#;\n'
        'const B: &[u8] = b"#[test] fn bytes() {}";\n'
        "#[test]\nfn real() {}\n"
    )
    assert names_in(source) == ["real"]


def test_lifetimes_and_characters_do_not_swallow_the_next_test() -> None:
    source = (
        "fn pick<'a>(x: &'a str) -> &'a str { x }\n"
        "const C: char = '\\'';\nconst D: char = '{';\n"
        "#[test]\nfn real() {}\n"
    )
    assert names_in(source) == ["real"]


def targets(**extra: str) -> dict[str, str]:
    return {"Cargo.toml": MANIFEST, **extra}


A = "#[test]\nfn a() {}\n"
B = "#[test]\nfn b() {}\n"


def test_integration_targets_are_listed_by_file(tmp_path: Path) -> None:
    tree = targets(**{"tests/one.rs": A, "tests/two.rs": B, "tests/dir/main.rs": A})
    assert listed(tmp_path, tree, TEST, RUST) == [
        "tests/dir/main.rs::a",
        "tests/one.rs::a",
        "tests/two.rs::b",
    ]


def test_helper_modules_and_nested_files_are_not_targets(tmp_path: Path) -> None:
    tree = targets(**{"tests/common/mod.rs": A, "tests/dir/other.rs": A, "tests/one.rs": B})
    assert listed(tmp_path, tree, TEST, RUST) == ["tests/one.rs::b"]


def test_colocated_unit_tests_are_not_listed(tmp_path: Path) -> None:
    tree = targets(**{"src/lib.rs": A, "tests/one.rs": B})
    assert listed(tmp_path, tree, TEST, RUST) == ["tests/one.rs::b"]


def test_only_trusted_files_are_read(tmp_path: Path) -> None:
    tree = targets(**{"tests/one.rs": A, "tests/two.rs": B})
    assert listed(tmp_path / "a", tree, TEST, RUST, protected=("tests/one.rs",)) == [
        "tests/one.rs::a"
    ]
    assert listed(tmp_path / "b", tree, TEST, RUST, protected=(), landed=("tests/two.rs",)) == [
        "tests/two.rs::b"
    ]


def test_a_test_flag_narrows_to_those_targets(tmp_path: Path) -> None:
    tree = targets(**{"tests/one.rs": A, "tests/two.rs": B})
    assert listed(tmp_path / "1", tree, (*TEST, "--test", "two"), RUST) == ["tests/two.rs::b"]
    assert listed(tmp_path / "2", tree, (*TEST, "--test=one", "--release"), RUST) == [
        "tests/one.rs::a"
    ]
    assert listed(tmp_path / "3", tree, (*TEST, "--test", "one", "--test", "two"), RUST) == [
        "tests/one.rs::a",
        "tests/two.rs::b",
    ]
    assert listed(tmp_path / "4", tree, (*TEST, "--tests"), RUST) == [
        "tests/one.rs::a",
        "tests/two.rs::b",
    ]


def test_arguments_that_pick_other_targets_list_nothing(tmp_path: Path) -> None:
    tree = targets(**{"tests/one.rs": A})
    for flag in (("--lib",), ("--doc",), ("--bin", "toy"), ("--lib", "--bins")):
        assert listed(tmp_path / flag[0], tree, (*TEST, *flag), RUST) == []


@pytest.mark.parametrize(
    "arguments",
    [
        ("a",),
        ("--", "a"),
        ("--", "--exact", "a"),
        ("--", "--skip", "a"),
        ("--", "--ignored"),
        ("--", "--include-ignored"),
        ("--", "--list"),
        ("-p", "toy"),
        ("--package", "toy"),
        ("--workspace",),
        ("--manifest-path", "x/Cargo.toml"),
        ("--no-run",),
        ("--exclude", "x"),
        ("--bogus",),
    ],
)
def test_a_name_filter_or_a_package_selection_gives_no_list(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    tree = targets(**{"tests/one.rs": A})
    assert listed(tmp_path, tree, (*TEST, *arguments), RUST) is None


def test_harmless_harness_arguments_keep_the_list(tmp_path: Path) -> None:
    tree = targets(**{"tests/one.rs": A})
    arguments = ("--", "--nocapture", "--test-threads=1", "--test-threads", "2", "-q")
    assert listed(tmp_path, tree, (*TEST, *arguments), RUST) == ["tests/one.rs::a"]


@pytest.mark.parametrize(
    "manifest",
    [
        '[workspace]\nmembers = ["a"]\n',
        MANIFEST + "autotests = false\n",
        MANIFEST + '[workspace]\ndefault-members = ["."]\n',
        "not toml [[[",
    ],
)
def test_a_manifest_that_is_not_one_package_with_automatic_tests_gives_no_list(
    tmp_path: Path, manifest: str
) -> None:
    assert listed(tmp_path, {"Cargo.toml": manifest, "tests/one.rs": A}, TEST, RUST) is None


def test_a_declared_test_target_is_left_out(tmp_path: Path) -> None:
    manifest = MANIFEST + '[[test]]\nname = "one"\nharness = false\n'
    tree = {"Cargo.toml": manifest, "tests/one.rs": A, "tests/two.rs": B}
    assert listed(tmp_path / "n", tree, TEST, RUST) == ["tests/two.rs::b"]
    manifest = MANIFEST + '[[test]]\nname = "x"\npath = "tests/two.rs"\n'
    tree = {"Cargo.toml": manifest, "tests/one.rs": A, "tests/two.rs": B}
    assert listed(tmp_path / "p", tree, TEST, RUST) == ["tests/one.rs::a"]


def test_a_missing_manifest_gives_no_list(tmp_path: Path) -> None:
    assert listed(tmp_path, {"tests/one.rs": A}, TEST, RUST) is None


@pytest.mark.parametrize(
    "path", ["./tests/two.rs", "tests//two.rs", "tests/../tests/two.rs", "tests\\two.rs"]
)
def test_a_declared_path_is_compared_after_it_is_normalised(tmp_path: Path, path: str) -> None:
    manifest = MANIFEST + f'[[test]]\nname = "x"\npath = {path!r}\n'
    tree = {"Cargo.toml": manifest, "tests/one.rs": A, "tests/two.rs": B}
    assert listed(tmp_path, tree, TEST, RUST) == ["tests/one.rs::a"]


@pytest.mark.parametrize(
    "target",
    [
        'name = "two"\nharness = false\n',
        'name = "two"\nrequired-features = ["slow"]\n',
        'name = "two"\ntest = false\n',
    ],
)
def test_targets_without_the_default_harness_or_behind_features_are_out(
    tmp_path: Path, target: str
) -> None:
    tree = {"Cargo.toml": MANIFEST + f"[[test]]\n{target}", "tests/one.rs": A, "tests/two.rs": B}
    assert listed(tmp_path, tree, TEST, RUST) == ["tests/one.rs::a"]
