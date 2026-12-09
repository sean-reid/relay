"""`prove` and a run read the same lock the same way: the same refusal, in the same words."""

from pathlib import Path

import pytest
from deps_support import PYPROJECT, lock, wheel
from prove_support import prepared
from question_support import Ticking
from slice_support import GOOD, init_repo, submit_local_slice

from bundle_fixture import seam
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps import prepare_for
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_controller.main import main
from relay_controller.prove_main import BAD_LOCK
from relay_controller.scripted import ScriptedWorker
from relay_domain.states import RunState
from relay_store.local import LocalStore

pytestmark = pytest.mark.docker

_, DATA = wheel("pkg")
GOOD_LOCK = lock({"pkg": wheel("pkg")})
HASHED = f"pkg==1.0 --hash=sha256:{'a' * 64}\n"

CASES = {
    "git": ({"uv.lock": GOOD_LOCK.replace(b'{ registry = "https://pypi.org/simple" }', b'{ git = "https://example.com/pkg" }'), "pyproject.toml": PYPROJECT}, "pkg comes from git"),
    "registry": ({"uv.lock": GOOD_LOCK.replace(b"https://pypi.org/simple", b"https://example.com/simple"), "pyproject.toml": PYPROJECT}, "pkg comes from registry"),
    "python": ({"uv.lock": lock({}, requires=">=3.13"), "pyproject.toml": PYPROJECT}, "needs Python >=3.13"),
    "source only": ({"uv.lock": lock({"pkg": ("", DATA)}), "pyproject.toml": PYPROJECT}, "only a source distribution"),
    "no pyproject": ({"uv.lock": GOOD_LOCK}, "without a usable pyproject.toml"),
}  # fmt: skip


@pytest.mark.parametrize("case", sorted(CASES))
def test_prove_and_a_run_refuse_a_lock_in_the_same_words(
    case: str,
    tmp_path: Path,
    docker_image: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    files, says = CASES[case]
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    repo = init_repo(tmp_path / "project")
    for path, data in files.items():
        repo.write(path, data)
    repo.commit("add the lock")

    code = main(["prove", str(prepared(repo))])
    said = capsys.readouterr().err.strip().splitlines()[-1]

    store = LocalStore(tmp_path / "store")
    run_id = submit_local_slice(repo, store)
    sandboxes = Sandboxes(DockerSandbox(docker_image))
    record = carry(
        *seam(store),
        run_id,
        lambda workspace: ScriptedWorker(GOOD, workspace.commit_all),
        Ticking(),
        runner=ContainerRunner(sandboxes),
        dependencies=prepare_for(tmp_path / "cache", sandboxes),
    )

    assert code == BAD_LOCK
    assert says in said
    assert record.state is RunState.FAILED
    assert store.events(run_id)[-1].rationale == said
    assert store.attempts(run_id, "api") == ()


@pytest.mark.parametrize(
    "extra", ["-r other.txt", "--index-url https://example.com/simple", "plain"]
)
def test_a_requirements_file_that_is_not_used_is_said_so_in_one_line_by_prove_and_by_a_run(
    extra: str,
    tmp_path: Path,
    docker_image: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    repo = init_repo(tmp_path / "project")
    repo.write("requirements.txt", HASHED + extra + "\n")
    repo.commit("add requirements")

    code = main(["prove", str(prepared(repo))])
    lines = [x for x in capsys.readouterr().err.splitlines() if "requirements.txt" in x]

    store = LocalStore(tmp_path / "store")
    run_id = submit_local_slice(repo, store)
    sandboxes = Sandboxes(DockerSandbox(docker_image))
    heard: list[str] = []
    record = carry(
        *seam(store),
        run_id,
        lambda workspace: ScriptedWorker(GOOD, workspace.commit_all),
        Ticking(),
        runner=ContainerRunner(sandboxes),
        dependencies=prepare_for(tmp_path / "cache", sandboxes, heard.append),
    )

    assert code != BAD_LOCK
    assert len(lines) == 1
    assert lines[0].startswith(
        "requirements.txt is not used, so its packages are not installed: line 2"
    )
    assert set(heard) == {lines[0]}
    assert record.state is RunState.PUBLISHING
