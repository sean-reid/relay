"""What the toy's fetched npm cache must hold for the sandbox to install offline."""

from pathlib import Path

from node_support import missing_tarballs, native_tarballs


def test_the_lockfiles_linux_binaries_are_named_for_both_platforms() -> None:
    found = native_tarballs()
    for name in ("@esbuild/linux-arm64", "@esbuild/linux-x64", "rolldown/binding-linux-x64-gnu"):
        assert any(name in url for url in found), name
    assert not any("darwin" in url or "musl" in url for url in found)


def test_a_cache_without_those_tarballs_is_reported_missing(tmp_path: Path) -> None:
    index = tmp_path / "_cacache" / "index-v5" / "aa"
    index.mkdir(parents=True)
    (index / "entry").write_text(native_tarballs()[0])
    assert missing_tarballs(tmp_path) == native_tarballs()[1:]
