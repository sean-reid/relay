"""Putting the handoff skill where an agent looks for it."""

from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from relay_cli import skill
from relay_cli.main import app
from relay_domain.installed import version_of

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "skills" / "handoff"
PAGES = sorted(path.name for path in SOURCE.iterdir())


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path / "work")
    return tmp_path / "home"


def run(*args: str) -> Result:
    return CliRunner().invoke(skill.app, list(args), env={"COLUMNS": "200"})


def pages(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir() if path.name != skill.MARKER)


def test_path_is_the_checkouts_skill() -> None:
    assert run("path").output.strip() == str(SOURCE)


def test_install_copies_the_skill_with_its_version(home: Path) -> None:
    result = run("install")
    assert result.exit_code == 0, result.output
    target = home / ".claude" / "skills" / "handoff"
    assert not target.is_symlink()
    assert pages(target) == PAGES
    assert (target / "SKILL.md").read_bytes() == (SOURCE / "SKILL.md").read_bytes()
    assert (target / skill.MARKER).read_text().strip() == version_of("relay-cli")
    assert [path.name for path in target.parent.iterdir()] == ["handoff"]


def test_install_into_a_project_uses_the_repository_top(home: Path) -> None:
    (Path.cwd() / ".git").mkdir()
    below = Path.cwd() / "src" / "deep"
    below.mkdir(parents=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(below)
        assert run("install", "--project").exit_code == 0
    assert pages(Path.cwd() / ".claude" / "skills" / "handoff") == PAGES
    assert not (home / ".claude").exists()


def test_install_takes_a_skills_folder(home: Path, tmp_path: Path) -> None:
    assert run("install", "--dir", str(tmp_path / "elsewhere")).exit_code == 0
    assert pages(tmp_path / "elsewhere" / "handoff") == PAGES


def test_project_and_dir_together_are_refused(home: Path, tmp_path: Path) -> None:
    assert run("install", "--project", "--dir", str(tmp_path)).exit_code == 2


def test_a_copy_it_wrote_is_replaced(home: Path, tmp_path: Path) -> None:
    target = tmp_path / "handoff"
    skill.install(tmp_path)
    (target / "gone.md").write_text("x")
    skill.install(tmp_path)
    assert pages(target) == PAGES


@pytest.mark.parametrize("link", [False, True])
def test_a_folder_it_did_not_write_needs_force(home: Path, tmp_path: Path, link: bool) -> None:
    target = tmp_path / "handoff"
    target.mkdir()
    (target / "mine.md").write_text("keep")
    args = ["install", "--dir", str(tmp_path), *(["--link"] if link else [])]
    refused = run(*args)
    assert refused.exit_code == 1
    assert "--force" in refused.stderr
    assert (target / "mine.md").read_text() == "keep"
    assert run(*args, "--force").exit_code == 0
    assert target.is_symlink() is link
    assert not (target / "mine.md").exists()


def test_a_file_it_did_not_write_needs_force(home: Path, tmp_path: Path) -> None:
    (tmp_path / "handoff").write_text("keep")
    with pytest.raises(skill.InstallError):
        skill.install(tmp_path)
    assert pages(skill.install(tmp_path, force=True)) == PAGES


@pytest.mark.parametrize("dangling", [False, True])
def test_a_link_it_did_not_write_needs_force_and_its_target_stays(
    home: Path, tmp_path: Path, dangling: bool
) -> None:
    other = tmp_path / "other"
    if not dangling:
        other.mkdir()
        (other / "mine.md").write_text("keep")
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "handoff").symlink_to(other)
    for link in (False, True):
        with pytest.raises(skill.InstallError):
            skill.install(tmp_path / "skills", link=link)
    target = skill.install(tmp_path / "skills", force=True)
    assert not target.is_symlink()
    assert dangling or (other / "mine.md").read_text() == "keep"


def test_link_points_at_the_skill_and_can_be_run_again(home: Path, tmp_path: Path) -> None:
    for _ in range(2):
        assert run("install", "--dir", str(tmp_path), "--link").exit_code == 0
    assert (tmp_path / "handoff").resolve() == SOURCE


def test_link_replaces_a_copy_it_wrote(home: Path, tmp_path: Path) -> None:
    skill.install(tmp_path)
    assert skill.install(tmp_path, link=True).is_symlink()


@pytest.mark.parametrize("link", [False, True])
def test_the_source_itself_is_never_replaced(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: bool
) -> None:
    own = tmp_path / "own" / "handoff"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("x")
    monkeypatch.setattr(skill, "skill_dir", lambda: own)
    with pytest.raises(skill.InstallError):
        skill.install(tmp_path / "own", link=link, force=True)
    assert (own / "SKILL.md").read_text() == "x"


def mark(root: Path, release: str) -> None:
    folder = root / ".claude" / "skills" / "handoff"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / skill.MARKER).write_text(f"{release}\n")


@pytest.mark.parametrize(
    ("release", "warns"), [("0.0.9", True), (version_of("relay-cli"), False), ("999.0.0", False)]
)
def test_an_older_copy_is_named_on_stderr(home: Path, release: str, warns: bool) -> None:
    mark(home, release)
    result = CliRunner().invoke(app, ["runs", "--store", str(home / "store")])
    assert ("run `relay skill install` to update it" in result.stderr) is warns
    assert "skill" not in result.stdout


def test_an_older_copy_in_the_project_is_named(home: Path) -> None:
    mark(Path.cwd(), "0.0.9")
    (warning,) = skill.stale(Path.cwd(), home)
    assert "relay skill install --project" in warning


def test_no_copy_and_an_unreadable_version_say_nothing(home: Path) -> None:
    assert skill.stale(Path.cwd(), home) == []
    mark(home, "soon")
    assert skill.stale(Path.cwd(), home) == []


def test_a_folder_it_may_not_search_does_not_stop_a_command(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(self: Path) -> bool:
        raise PermissionError(self)

    monkeypatch.setattr(Path, "is_file", refused)
    assert skill.stale(Path.cwd(), home) == []
