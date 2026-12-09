import pytest
from deps_support import PYPROJECT, lock, wheel

from relay_controller.deps_python import canonical, fallback_text, parse, resolve
from relay_controller.deps_python import choose as choose_with
from relay_controller.deps_types import DependencyError

H = "a" * 64
G = "b" * 64


def choose(files: dict[str, bytes]):  # type: ignore[no-untyped-def]
    return choose_with(files, lambda path: False)


def test_a_hashed_list_is_normalised_and_sorted() -> None:
    found = parse(
        f"# a comment\nZope_Interface==6.1 --hash=sha256:{G} \\\n    --hash=sha256:{H}\n"
        f"requests==2.32.0 ; python_version >= '3.8' --hash=sha256:{H}\n"
    )
    assert found.text.splitlines() == [
        f"requests==2.32.0 ; python_version >= '3.8' --hash=sha256:{H}",
        f"zope-interface==6.1 --hash=sha256:{H} --hash=sha256:{G}",
    ]
    assert found.names == {"requests", "zope-interface"}
    assert parse(found.text).digest == found.digest


def test_the_same_requirements_in_another_order_have_one_digest() -> None:
    one = parse(f"a==1 --hash=sha256:{H}\nb==2 --hash=sha256:{G}\n")
    two = parse(f"b==2 --hash=sha256:{G}\na==1 --hash=sha256:{H}\n")
    assert one.digest == two.digest


@pytest.mark.parametrize(
    ("line", "says"),
    [
        ("--index-url https://example.com/simple", "--index-url"),
        ("--extra-index-url https://example.com/simple", "--extra-index-url"),
        ("--find-links ./wheels", "--find-links"),
        ("-f ./wheels", "-f"),
        ("-r other.txt", "-r"),
        ("-c constraints.txt", "-c"),
        ("-e .", "-e"),
        ("--trusted-host example.com", "--trusted-host"),
        ("--no-binary :all:", "--no-binary"),
        ("git+https://example.com/x.git#egg=x", "git"),
        ("x @ https://example.com/x.whl", "URL"),
        ("https://example.com/x-1.0-py3-none-any.whl", "URL"),
        ("./local/path", "path"),
        ("/abs/path", "path"),
        (f"x>=1.0 --hash=sha256:{H}", "not pinned"),
        ("x==1.0", "no sha256 hash"),
        (f"x==1.0 --hash=md5:{H}", "no sha256 hash"),
        (f"x==1.0 --hash=sha256:{H} --global-option=build", "not a pinned"),
    ],
)
def test_a_line_that_changes_the_source_or_is_not_pinned_is_refused(line: str, says: str) -> None:
    with pytest.raises(DependencyError, match=says):
        parse(f"ok==1.0 --hash=sha256:{H}\n{line}\n")


def test_the_error_names_the_line() -> None:
    with pytest.raises(DependencyError, match="line 2"):
        parse(f"ok==1.0 --hash=sha256:{H}\n--index-url https://x\n")


def test_names_are_compared_the_way_pip_does() -> None:
    assert canonical("Foo_Bar.baz") == "foo-bar-baz"


def test_a_uv_lock_with_its_pyproject_is_chosen_and_wins_over_requirements() -> None:
    name, data = wheel("pkg")
    files = {
        "uv.lock": lock({"pkg": (name, data)}),
        "pyproject.toml": PYPROJECT,
        "requirements.txt": f"other==1.0 --hash=sha256:{H}\n".encode(),
    }
    chosen = choose(files)
    assert chosen is not None
    assert chosen.kind == "uv"
    assert chosen.export is not None


def test_a_requirements_file_with_hashes_is_chosen() -> None:
    chosen = choose({"requirements.txt": f"a==1 --hash=sha256:{H}\n".encode()})
    assert chosen is not None
    assert chosen.kind == "requirements"
    assert chosen.export is None


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"pyproject.toml": PYPROJECT},
        {"requirements.txt": b"pytest\nrequests>=2\n"},
        {"requirements.txt": b""},
    ],
)
def test_nothing_is_chosen_without_a_lock(files: dict[str, bytes]) -> None:
    assert choose(files) is None


def test_a_uv_lock_without_its_pyproject_is_refused() -> None:
    with pytest.raises(DependencyError, match=r"without a usable pyproject\.toml"):
        choose({"uv.lock": lock({})})


def test_a_lock_that_names_another_registry_is_refused() -> None:
    text = lock({"pkg": wheel("pkg")}).replace(
        b"https://pypi.org/simple", b"https://packages.example.com/simple"
    )
    with pytest.raises(DependencyError, match=r"pkg comes from registry .*example.com"):
        choose({"uv.lock": text, "pyproject.toml": PYPROJECT})


@pytest.mark.parametrize(
    "source",
    [
        '{ git = "https://github.com/a/b" }',
        '{ url = "https://x.example/p.whl" }',
        '{ path = "../p" }',
    ],
)
def test_a_lock_with_a_git_url_or_path_source_is_refused(source: str) -> None:
    text = lock({"pkg": wheel("pkg")}).replace(
        b'{ registry = "https://pypi.org/simple" }', source.encode()
    )
    with pytest.raises(DependencyError, match="pkg comes from"):
        choose({"uv.lock": text, "pyproject.toml": PYPROJECT})


def test_a_wheel_on_another_host_is_refused() -> None:
    text = lock({"pkg": wheel("pkg")}).replace(b"files.pythonhosted.org", b"cdn.example.com")
    with pytest.raises(DependencyError, match=r"wheel on cdn\.example\.com"):
        choose({"uv.lock": text, "pyproject.toml": PYPROJECT})


def test_a_lock_for_another_python_is_refused() -> None:
    text = lock({"pkg": wheel("pkg")}, requires=">=3.13")
    with pytest.raises(DependencyError, match=r"needs Python >=3.13.*has 3.12"):
        choose({"uv.lock": text, "pyproject.toml": PYPROJECT})


@pytest.mark.parametrize(
    "requires", [">=3.8", ">=3.12", ">=3.10,<3.14", "==3.12.*", "~=3.12", "<4"]
)
def test_a_lock_that_allows_python_3_12_is_accepted(requires: str) -> None:
    assert choose({"uv.lock": lock({}, requires=requires), "pyproject.toml": PYPROJECT})


@pytest.mark.parametrize("requires", [">3.12", "<3.12", ">=3.13", "==3.11.*", "<=3.11"])
def test_a_lock_that_excludes_python_3_12_is_refused(requires: str) -> None:
    with pytest.raises(DependencyError, match="needs Python"):
        choose({"uv.lock": lock({}, requires=requires), "pyproject.toml": PYPROJECT})


def test_a_package_with_only_a_source_distribution_is_named() -> None:
    _, data = wheel("pkg")
    chosen = choose({"uv.lock": lock({"pkg": ("", data)}), "pyproject.toml": PYPROJECT})
    assert chosen is not None
    with pytest.raises(DependencyError, match=r"pkg 1.0 has only a source distribution"):
        resolve(chosen, f"pkg==1.0 --hash=sha256:{H}\n")


def test_a_lock_that_is_not_toml_is_refused() -> None:
    with pytest.raises(DependencyError, match="cannot be read"):
        choose({"uv.lock": b"= not toml", "pyproject.toml": PYPROJECT})


def test_a_lock_file_over_the_limit_is_refused() -> None:
    with pytest.raises(DependencyError, match="over 5 MiB"):
        choose({"uv.lock": b"#" * (6 << 20), "pyproject.toml": PYPROJECT})
    with pytest.raises(DependencyError, match="over 5 MiB"):
        choose({"uv.lock": lock({}), "pyproject.toml": b"#" * (6 << 20)})


def test_a_requirements_file_over_the_limit_counts_as_absent() -> None:
    assert choose({"requirements.txt": b"--hash=" * (1 << 20)}) is None


def test_pytest_is_added_when_the_lock_has_none_and_left_alone_when_it_has_one() -> None:
    without = parse(f"a==1 --hash=sha256:{H}\n")
    text = fallback_text(without)
    assert "pytest==9.2.0" in text
    assert "pluggy==" in text
    with_pytest = parse(f"pytest==8.0.0 --hash=sha256:{H}\n")
    assert fallback_text(with_pytest) == with_pytest.text


def test_a_package_the_lock_has_is_not_added_twice() -> None:
    mine = parse(f"pluggy==0.13.1 --hash=sha256:{H}\n")
    text = fallback_text(mine)
    assert text.count("pluggy==") == 1
    assert "pluggy==0.13.1" in text


def test_the_same_wheel_made_twice_is_the_same_bytes_whatever_the_clock_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    real = time.localtime
    made = []
    for epoch in (1_700_000_000, 1_700_000_007, 1_800_000_001):
        monkeypatch.setattr(time, "localtime", lambda *a, epoch=epoch: real(epoch))
        made.append(wheel("relaytest_pkg"))
    assert made[0] == made[1] == made[2]
