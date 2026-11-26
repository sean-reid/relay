import os
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from idp_fixture import CLIENT_ID, FakeIdp
from test_auth import config, seed

from relay_cli.auth import AuthConfig, Tokens, access_token
from relay_cli.tokenstore import FileStore, TokenStoreError, default_directory


def mode(path: Path) -> int:
    return path.lstat().st_mode & 0o777


def test_directory_is_created_0700_and_the_file_0600(tmp_path: Path) -> None:
    directory = tmp_path / "nested" / "auth"
    store = FileStore(directory)
    store.set("client", "value")
    assert mode(directory) == 0o700
    files = [entry for entry in directory.iterdir() if entry.suffix == ".json"]
    assert len(files) == 1
    assert mode(files[0]) == 0o600
    assert store.get("client") == "value"
    assert [entry.name for entry in directory.iterdir() if entry.suffix == ".tmp"] == []


def test_file_is_created_0600_whatever_the_umask(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "auth")
    previous = os.umask(0)
    try:
        store.set("client", "value")
    finally:
        os.umask(previous)
    assert mode(tmp_path / "auth") == 0o700
    assert {mode(entry) for entry in (tmp_path / "auth").iterdir() if entry.suffix == ".json"} == {
        0o600
    }


def test_missing_entry_and_missing_directory_read_as_nothing(tmp_path: Path) -> None:
    assert FileStore(tmp_path / "absent").get("client") is None
    store = FileStore(tmp_path / "auth")
    store.set("other", "value")
    assert store.get("client") is None


def test_set_replaces_and_delete_removes(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "auth")
    store.set("client", "one")
    store.set("client", "two")
    assert store.get("client") == "two"
    store.delete("client")
    store.delete("client")
    assert store.get("client") is None


def test_wide_directory_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "auth"
    store = FileStore(directory)
    store.set("client", "value")
    directory.chmod(0o750)
    with pytest.raises(TokenStoreError, match="0700"):
        store.get("client")
    with pytest.raises(TokenStoreError, match="0700"):
        store.set("client", "value")


def test_wide_file_is_refused(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "auth")
    store.set("client", "value")
    (file,) = (tmp_path / "auth").glob("*.json")
    file.chmod(0o644)
    with pytest.raises(TokenStoreError, match="0600"):
        store.get("client")


def test_symlinked_file_is_refused(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "auth")
    store.set("client", "value")
    (file,) = (tmp_path / "auth").glob("*.json")
    target = tmp_path / "elsewhere"
    target.write_text("stolen")
    target.chmod(0o600)
    file.unlink()
    file.symlink_to(target)
    with pytest.raises(TokenStoreError):
        store.get("client")
    store.set("client", "fresh")
    assert not file.is_symlink()
    assert target.read_text() == "stolen"


def test_symlinked_directory_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "auth"
    link.symlink_to(real)
    store = FileStore(link)
    with pytest.raises(TokenStoreError):
        store.get("client")
    with pytest.raises(TokenStoreError):
        store.set("client", "value")
    assert list(real.iterdir()) == []


def test_default_directory_is_under_the_relay_home() -> None:
    assert default_directory() == Path.home() / ".relay" / "auth"


def test_concurrent_refreshes_spend_the_refresh_token_once(idp: FakeIdp, tmp_path: Path) -> None:
    idp.grant_refresh("refresh-1")
    idp.rotate_refresh = True
    store = FileStore(tmp_path / "auth")
    seed(store, left=-10)
    cfg: AuthConfig = config(idp)
    results: list[str] = []
    errors: list[BaseException] = []

    def refresh() -> None:
        try:
            results.append(access_token(cfg, store, datetime.now(UTC)))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=refresh) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(results) == 4
    assert len(idp.token_requests) == 1
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.access_token in results
