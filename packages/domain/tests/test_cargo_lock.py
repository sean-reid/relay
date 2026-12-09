import pytest

from relay_domain.cargo_lock import MAX_PACKAGES, LockError, opened, read

SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
H = "a" * 64


def package(
    name: str, version: str = "1.0.0", source: str | None = SOURCE, sha: str | None = H
) -> str:
    text = f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
    text += f'source = "{source}"\n' if source else ""
    return text + (f'checksum = "{sha}"\n' if sha else "")


def lock(*packages: str, version: object = 4) -> bytes:
    return (f"version = {version}\n" + "\n".join(packages)).encode()


def test_a_v3_and_a_v4_lock_give_the_same_sorted_crates() -> None:
    body = (package("b", "2.0.0"), package("a"), package("app", source=None, sha=None))
    old, new = read(lock(*body, version=3)), read(lock(*body, version=4))
    assert old is not None
    assert old == new
    assert old.crates == (("a", "1.0.0", H), ("b", "2.0.0", H))
    assert old.names["app"] == {"1.0.0"}


@pytest.mark.parametrize("version", [1, 2, 5, '"4"'])
def test_another_format_with_crates_io_packages_is_refused(version: object) -> None:
    with pytest.raises(LockError, match="relay reads versions 3 and 4"):
        read(lock(package("a"), version=version))


@pytest.mark.parametrize("version", [1, 2, 5, '"junk"'])
def test_a_lock_without_a_crates_io_package_is_none_in_any_format(version: object) -> None:
    git = package("g", source="git+https://example.com/g", sha=None)
    assert read(lock(git, version=version)) is None
    assert read(lock(package("app", source=None, sha=None), version=version)) is None
    assert read(lock(version=version)) is None
    assert opened(b"package = 3\n") is None
    assert opened(b'package = [1, "x", { name = 1 }]\n') is None


def test_a_lock_that_cannot_be_read_is_an_error_that_names_the_file() -> None:
    for raw in (b"[[[", b"\xff\xfe", b"a = " + b"[" * 100_000):
        with pytest.raises(LockError, match=r"Cargo\.lock cannot be read"):
            opened(raw)


@pytest.mark.parametrize(
    ("body", "says"),
    [
        (package("g", source="git+https://example.com/g", sha=None), "g 1.0.0 is a git dependency"),
        (
            package("g", source="registry+https://example.com/index"),
            "g 1.0.0 is from another registry",
        ),
        (package("g", source="sparse+https://example.com/"), "g 1.0.0 is from another registry"),
        (package("g", source="weird"), "g 1.0.0 is from a source relay does not know"),
        (package("g", sha=None), "g 1.0.0 has no sha256 checksum"),
        (package("g", sha="A" * 64), "g 1.0.0 has no sha256 checksum"),
        (package("../g"), "package named"),
        (package("g", "1"), "has the version"),
        (package("g", "1" * 20 + ".0.0"), "has the version"),
        (package("a") + package("a"), "a 1.0.0 is listed twice"),
        (package("Aa") + package("aa"), "listed twice with different case"),
    ],
)
def test_a_package_relay_cannot_install_is_refused_by_name(body: str, says: str) -> None:
    with pytest.raises(LockError, match=says):
        read(lock(package("ok"), body))


def test_too_many_packages_are_refused() -> None:
    many = [package(f"c{i}") for i in range(MAX_PACKAGES + 1)]
    with pytest.raises(LockError, match="more than 4000"):
        read(lock(*many))
