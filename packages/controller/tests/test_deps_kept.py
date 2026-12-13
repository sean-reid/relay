"""What a run records of an environment whose lock or committed copy is used as it is, and of an
install whose manifest changed but whose list did not."""

from pathlib import Path

from deps_support import commit_source

from relay_controller.container import DockerSandbox
from relay_controller.deps import Dependencies, install_digest
from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import Installs
from relay_controller.environments import Sandboxes

GO = "go@1.27"
SHELL = "shell@project"
GO_FILES = {"go.mod": "module example.test/m\n", "go.sum": "", "vendor/modules.txt": "# one\n"}


def kept(tmp_path: Path, name: str, files: dict[str, str]) -> Installs:
    (tmp_path / name).mkdir()
    source = commit_source(tmp_path / name, files)
    with Dependencies(tmp_path / f"cache-{name}").prepare(
        Sandboxes(DockerSandbox("unused")), source, {GO, SHELL}
    ) as found:
        return found


def test_a_committed_vendor_directory_is_recorded_by_its_tree(tmp_path: Path) -> None:
    same = kept(tmp_path, "one", GO_FILES), kept(tmp_path, "two", GO_FILES)
    changed = kept(tmp_path, "three", {**GO_FILES, "vendor/modules.txt": "# two\n"})

    assert same[0].kept == same[1].kept
    assert set(same[0].kept) == {GO}
    assert changed.kept[GO] != same[0].kept[GO]
    assert dict(changed) == {}


def test_a_manifest_edit_with_the_vendor_directory_unchanged_records_the_same(
    tmp_path: Path,
) -> None:
    edited = {**GO_FILES, "go.mod": "module example.test/m\n\ngo 1.27\n"}
    assert kept(tmp_path, "one", GO_FILES).kept == kept(tmp_path, "two", edited).kept


def test_a_requirements_file_without_hashes_is_recorded_by_its_content(tmp_path: Path) -> None:
    one = kept(tmp_path, "one", {"requirements.txt": "left-pad==1.0\n"})
    two = kept(tmp_path, "two", {"requirements.txt": "left-pad==1.1\n"})
    assert set(one.kept) == {SHELL}
    assert one.kept[SHELL] != two.kept[SHELL]


def test_an_environment_with_no_lock_and_no_committed_copy_records_nothing(tmp_path: Path) -> None:
    found = kept(
        tmp_path,
        "one",
        {"pyproject.toml": "[project]\nname = 'x'\n", "go.mod": "module example.test/m\n"},
    )
    assert found.kept == {}


def test_a_manifest_edit_that_leaves_the_list_alone_keeps_the_install_digest() -> None:
    lock = {"uv.lock": b"lock", "pyproject.toml": b"[project]\nversion = '1'\n"}
    edited = {"uv.lock": b"lock", "pyproject.toml": b"[project]\nversion = '2'\n"}
    other = {"uv.lock": b"another", "pyproject.toml": b"[project]\nversion = '1'\n"}
    listed = "d" * 64
    assert install_digest(PYTHON, lock, listed) == install_digest(PYTHON, edited, listed)
    assert install_digest(PYTHON, lock, listed) != install_digest(PYTHON, other, listed)
    assert install_digest(PYTHON, lock, listed) != install_digest(PYTHON, lock, "e" * 64)
