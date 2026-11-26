import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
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


def test_directory_is_0700_even_when_the_umask_would_narrow_it(tmp_path: Path) -> None:
    previous = os.umask(0o277)
    try:
        FileStore(tmp_path / "auth").set("client", "value")
    finally:
        os.umask(previous)
    assert mode(tmp_path / "auth") == 0o700
    assert FileStore(tmp_path / "auth").get("client") == "value"


def enter(store: FileStore) -> None:
    with store.exclusive():
        pass


def test_a_symlinked_parent_is_refused_everywhere(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    store = FileStore(tmp_path / "link" / "auth")
    actions: list[Callable[[], object]] = [
        lambda: store.get("client"),
        lambda: store.set("client", "value"),
        lambda: store.delete("client"),
        lambda: enter(store),
    ]
    for action in actions:
        with pytest.raises(TokenStoreError, match="parent"):
            action()
    assert list(real.iterdir()) == []


def test_a_parent_others_can_write_to_is_refused(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    parent.mkdir()
    for bits in (0o770, 0o707, 0o777):
        parent.chmod(bits)
        with pytest.raises(TokenStoreError, match="writable by others"):
            FileStore(parent / "auth").set("client", "value")
        with pytest.raises(TokenStoreError, match="writable by others"):
            FileStore(parent / "auth").get("client")


def test_a_sticky_world_writable_parent_is_accepted(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    parent.mkdir()
    parent.chmod(0o1777)
    store = FileStore(parent / "auth")
    store.set("client", "value")
    assert store.get("client") == "value"


def test_a_parent_created_for_the_store_is_private(tmp_path: Path) -> None:
    FileStore(tmp_path / "new" / "auth").set("client", "value")
    assert mode(tmp_path / "new") == 0o700


def test_delete_goes_through_the_checked_directory(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "auth")
    store.set("client", "value")
    (tmp_path / "auth").rename(tmp_path / "moved")
    (tmp_path / "auth").symlink_to(tmp_path / "moved")
    with pytest.raises(TokenStoreError):
        store.delete("client")
    assert len(list((tmp_path / "moved").glob("*.json"))) == 1


def test_delete_works_in_a_directory_with_loose_mode_bits(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "auth")
    store.set("client", "value")
    (tmp_path / "auth").chmod(0o755)
    store.delete("client")
    assert list((tmp_path / "auth").glob("*.json")) == []


def test_delete_of_a_symlinked_entry_removes_the_link_only(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "auth")
    store.set("client", "value")
    (file,) = (tmp_path / "auth").glob("*.json")
    target = tmp_path / "target"
    target.write_text("keep")
    file.unlink()
    file.symlink_to(target)
    store.delete("client")
    assert not file.is_symlink()
    assert target.read_text() == "keep"


REFRESHER = """
import sys, time
from datetime import UTC, datetime
from pathlib import Path
from relay_cli.auth import AuthConfig, access_token
from relay_cli.tokenstore import FileStore

url, issuer, client, directory, gate = sys.argv[1:]
while not Path(gate).exists():
    time.sleep(0.005)
config = AuthConfig.create(url, client, None, issuer)
print(access_token(config, FileStore(Path(directory)), datetime.now(UTC)))
"""


def test_two_processes_refreshing_at_once_spend_one_refresh_token(
    idp: FakeIdp, tmp_path: Path
) -> None:
    idp.grant_refresh("refresh-1")
    idp.rotate_refresh = True
    directory = tmp_path / "auth"
    seed(FileStore(directory), left=-10)
    gate = tmp_path / "go"
    command = [sys.executable, "-I", "-c", REFRESHER, idp.url, idp.issuer, CLIENT_ID]
    command += [str(directory), str(gate)]
    children = [
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(3)
    ]
    gate.write_text("go")
    outputs = [child.communicate(timeout=60) for child in children]
    assert [child.returncode for child in children] == [0, 0, 0], outputs
    tokens = {out.strip() for out, _ in outputs}
    assert len(tokens) == 1
    assert len(idp.token_requests) == 1
    stored = Tokens.load(FileStore(directory).get(CLIENT_ID))
    assert stored is not None
    assert stored.access_token in tokens


def test_every_level_the_store_creates_is_0700(tmp_path: Path) -> None:
    previous = os.umask(0o022)
    try:
        FileStore(tmp_path / "a" / "b" / "c" / "auth").set("client", "value")
    finally:
        os.umask(previous)
    for name in ("a", "a/b", "a/b/c", "a/b/c/auth"):
        assert mode(tmp_path / name) == 0o700, name


def test_every_level_is_0700_even_under_a_narrowing_umask(tmp_path: Path) -> None:
    previous = os.umask(0o277)
    try:
        FileStore(tmp_path / "a" / "b" / "auth").set("client", "value")
    finally:
        os.umask(previous)
    for name in ("a", "a/b", "a/b/auth"):
        assert mode(tmp_path / name) == 0o700, name


@pytest.mark.skipif(os.geteuid() == 0, reason="root owns everything it can open")
def test_a_parent_owned_by_another_user_is_refused() -> None:
    with pytest.raises(TokenStoreError, match=r"owned by uid 0; use a directory you own"):
        FileStore(Path("/usr") / "relay-auth-test").get("client")


def test_a_root_owned_sticky_parent_is_accepted() -> None:
    shared = Path("/tmp").resolve()
    info = shared.stat()
    if info.st_uid != 0 or not info.st_mode & stat.S_ISVTX:
        pytest.skip("no root-owned sticky temp directory here")
    directory = shared / f"relay-auth-test-{os.getpid()}"
    try:
        store = FileStore(directory)
        store.set("client", "value")
        assert store.get("client") == "value"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_the_parent_errors_name_the_path_and_the_fix(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(TokenStoreError) as symlinked:
        FileStore(tmp_path / "link" / "auth").get("client")
    assert str(tmp_path / "link") in str(symlinked.value)
    assert "symlink" in str(symlinked.value)
    assert "RELAY_AUTH_DIR" in str(symlinked.value)

    wide = tmp_path / "wide"
    wide.mkdir()
    wide.chmod(0o775)
    with pytest.raises(TokenStoreError) as loose:
        FileStore(wide / "auth").get("client")
    assert str(wide) in str(loose.value)
    assert "0775" in str(loose.value)
    assert f"chmod go-w {wide}" in str(loose.value)


def test_a_second_command_gives_up_on_the_lock_with_a_message(tmp_path: Path) -> None:
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with FileStore(tmp_path / "auth").exclusive():
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        with (
            pytest.raises(TokenStoreError, match=r"held the login lock for over 0\.3s"),
            FileStore(tmp_path / "auth", lock_timeout=0.3).exclusive(),
        ):
            pass
        assert time.monotonic() - started < 3
    finally:
        release.set()
        thread.join()


def test_the_lock_is_free_again_once_the_holder_leaves(tmp_path: Path) -> None:
    with FileStore(tmp_path / "auth").exclusive():
        pass
    with FileStore(tmp_path / "auth", lock_timeout=0.3).exclusive():
        pass
