"""What a container used, read from a directory laid out as cgroup v2 lays one out."""

import threading
from pathlib import Path

import pytest
from sandbox_fixtures import Run

from relay_controller import container, sandbox_usage
from relay_controller.container import DockerSandbox
from relay_controller.container_start import Finished
from relay_controller.dockerio import SandboxError
from relay_controller.sandbox_cpu import CGROUP_PARENT
from relay_controller.sandbox_usage import Usage, candidates, read, sampling, slice_path

ID = "ab" * 32


def cgroup(
    root: Path, where: str, peak: int, usec: int, anon: int | None = None, file: int | None = None
) -> Path:
    directory = root / where
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "memory.peak").write_text(f"{peak}\n")
    (directory / "cpu.stat").write_text(
        f"usage_usec {usec}\nuser_usec {usec - 5}\nsystem_usec 5\nnr_periods 0\n"
    )
    if anon is not None and file is not None:
        (directory / "memory.stat").write_text(
            f"anon {anon}\nfile {file}\nkernel 4096\nfile_mapped 0\nanon_thp 0\n"
        )
    return directory


def test_the_peak_and_the_cpu_seconds_come_out_of_the_files(tmp_path: Path) -> None:
    directory = cgroup(tmp_path, "c", 734_003_200, 2_500_000)
    assert read(directory) == Usage(734_003_200, 2.5)


def test_the_anonymous_and_file_bytes_come_out_of_memory_stat(tmp_path: Path) -> None:
    directory = cgroup(tmp_path, "c", 8_000, 2_500_000, anon=3_000, file=5_000)
    assert read(directory) == Usage(8_000, 2.5, 3_000, 5_000)


def test_a_cgroup_without_memory_stat_still_gives_the_peak_and_the_cpu(tmp_path: Path) -> None:
    directory = cgroup(tmp_path, "c", 8_000, 2_500_000)
    assert read(directory) == Usage(8_000, 2.5, None, None)


def test_a_memory_stat_without_anon_gives_only_the_file_bytes(tmp_path: Path) -> None:
    directory = cgroup(tmp_path, "c", 8_000, 2_500_000)
    (directory / "memory.stat").write_text("file 5000\nkernel 4096\n")
    assert read(directory) == Usage(8_000, 2.5, None, 5_000)
    (directory / "memory.stat").write_text("anon lots\nfile\n")
    assert read(directory) == Usage(8_000, 2.5, None, None)


@pytest.mark.parametrize("missing", ["memory.peak", "cpu.stat"])
def test_a_cgroup_without_a_file_gives_nothing(tmp_path: Path, missing: str) -> None:
    directory = cgroup(tmp_path, "c", 1, 1)
    (directory / missing).unlink()
    assert read(directory) is None


def test_files_that_are_not_cgroup_v2_give_nothing(tmp_path: Path) -> None:
    directory = cgroup(tmp_path, "c", 1, 1)
    (directory / "memory.peak").write_text("max\n")
    assert read(directory) is None
    (directory / "memory.peak").write_text("5\n")
    (directory / "cpu.stat").write_text("user 4\nsystem 1\n")
    assert read(directory) is None
    assert read(tmp_path / "absent") is None


def test_the_directory_is_under_the_workers_cgroup_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CGROUP_PARENT, "relay-sandboxes.slice")
    assert candidates(ID, tmp_path)[0] == (
        tmp_path / "relay.slice" / "relay-sandboxes.slice" / f"docker-{ID}.scope"
    )
    monkeypatch.delenv(CGROUP_PARENT)
    assert candidates(ID, tmp_path)[0] == tmp_path / "system.slice" / f"docker-{ID}.scope"


def test_a_cgroupfs_parent_with_a_slash_is_used_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CGROUP_PARENT, "/machine/a-b.slice/")
    assert candidates(ID, tmp_path) == [
        tmp_path / "machine/a-b.slice" / f"docker-{ID}.scope",
        tmp_path / "machine/a-b.slice" / ID,
    ]


def test_a_leading_slash_on_a_slice_parent_is_stripped_before_it_is_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CGROUP_PARENT, "/a-b.slice")
    assert candidates(ID, tmp_path) == [
        tmp_path / "a.slice" / "a-b.slice" / f"docker-{ID}.scope",
        tmp_path / "a-b.slice" / ID,
    ]


def test_a_nested_slice_parent_tries_the_scope_path_then_the_raw_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CGROUP_PARENT, "relay-sandboxes.slice")
    assert candidates(ID, tmp_path) == [
        tmp_path / "relay.slice" / "relay-sandboxes.slice" / f"docker-{ID}.scope",
        tmp_path / "relay-sandboxes.slice" / ID,
    ]


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("relay-sandboxes.slice", "relay.slice/relay-sandboxes.slice"),
        ("a-b-c.slice", "a.slice/a-b.slice/a-b-c.slice"),
        ("system.slice", "system.slice"),
        ("-.slice", ""),
        ("docker", "docker"),
        ("machine/docker", "machine/docker"),
        ("machine/a-b.slice", "machine/a-b.slice"),
        ("-a.slice", "-a.slice"),
        ("a-.slice", "a-.slice"),
        ("a--b.slice", "a--b.slice"),
    ],
)
def test_a_slice_name_is_its_nested_cgroup_path(name: str, path: str) -> None:
    assert slice_path(name) == path


def test_the_sampler_reads_a_container_inside_the_nested_slice_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CGROUP_PARENT, "relay-sandboxes.slice")
    cgroup(tmp_path, f"relay.slice/relay-sandboxes.slice/docker-{ID}.scope", 4096, 1_500_000)
    with sampling(ID, tmp_path) as sampler:
        wait_for(sampler, 4096)
    assert sampler.usage == Usage(4096, 1.5)


def test_the_sampler_keeps_the_last_reading_after_the_cgroup_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CGROUP_PARENT, "relay-sandboxes.slice")
    where = f"relay.slice/relay-sandboxes.slice/docker-{ID}.scope"
    with sampling(ID, tmp_path) as sampler:
        assert sampler.usage is None
        cgroup(tmp_path, where, 100, 1_000_000)
        wait_for(sampler, 100)
        cgroup(tmp_path, where, 900, 3_000_000)
        wait_for(sampler, 900)
        for name in ("memory.peak", "cpu.stat"):
            (tmp_path / where / name).unlink()
    assert sampler.usage == Usage(900, 3.0)


def test_the_sampler_keeps_the_highest_anon_and_file_each_on_its_own(tmp_path: Path) -> None:
    sampler = sandbox_usage.Sampler(ID, tmp_path)
    where = f"system.slice/docker-{ID}.scope"
    for peak, anon, file in [(100, 90, 10), (900, 200, 700), (500, 400, 100)]:
        cgroup(tmp_path, where, peak, 1_000_000, anon=anon, file=file)
        sampler.sample()
    assert sampler.usage == Usage(900, 1.0, 400, 700)
    (tmp_path / where / "memory.stat").unlink()
    sampler.sample()
    assert sampler.usage == Usage(900, 1.0, 400, 700)


def wait_for(sampler: sandbox_usage.Sampler, peak: int) -> None:
    done = threading.Event()
    for _ in range(100):
        if sampler.usage is not None and sampler.usage.peak_memory_bytes == peak:
            return
        done.wait(0.05)
    raise AssertionError(f"the sampler never read {peak}")


def test_a_machine_with_no_cgroup_directory_records_nothing(tmp_path: Path) -> None:
    with sampling(ID, tmp_path) as sampler:
        pass
    assert sampler.usage is None


def test_a_threads_containers_add_up_and_are_taken_once() -> None:
    sandbox_usage.discard()
    sandbox_usage.note(Usage(500, 1.5))
    sandbox_usage.note(None)
    sandbox_usage.note(Usage(300, 0.25))
    assert sandbox_usage.take() == Usage(500, 1.75)
    assert sandbox_usage.take() is None


def test_a_later_reading_with_numbers_replaces_a_first_one_without() -> None:
    assert Usage(1, 1.0).raised_to(Usage(1, 1.0, 7, 9)) == Usage(1, 1.0, 7, 9)
    assert Usage(1, 1.0, 7, 9).raised_to(Usage(1, 1.0)) == Usage(1, 1.0, 7, 9)


def test_containers_on_one_thread_keep_the_highest_anon_and_file_each() -> None:
    sandbox_usage.discard()
    sandbox_usage.note(Usage(500, 1.0, 100, 400))
    sandbox_usage.note(Usage(300, 0.5, 250, None))
    sandbox_usage.note(Usage(200, 0.5))
    assert sandbox_usage.take() == Usage(500, 2.0, 250, 400)


@pytest.mark.docker
def test_a_real_container_that_holds_memory_and_spins_is_measured(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
        pytest.skip("this machine does not have cgroup v2")
    monkeypatch.delenv(CGROUP_PARENT, raising=False)
    sandbox_usage.discard()
    script = (
        "head -c 100000000 /dev/zero | tr '\\0' a | sed -n '$p' | wc -c;"
        " i=0; while [ $i -lt 3000000 ]; do i=$((i+1)); done"
    )
    status, _ = run(script)
    used = sandbox_usage.take()
    assert status == 0
    assert used is not None
    assert used.peak_memory_bytes >= 64 << 20
    assert used.cpu_seconds >= 0.2


def launched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, inspected: object, fails: bool = False
) -> tuple[int | None, Usage | None]:
    monkeypatch.setenv(CGROUP_PARENT, "relay-sandboxes.slice")
    monkeypatch.setattr(sandbox_usage, "CGROUP_ROOT", tmp_path / "cgroup")
    where = f"cgroup/relay.slice/relay-sandboxes.slice/docker-{ID}.scope"

    def docker(*args: str, **options: object) -> str:
        if args[0] == "inspect":
            if isinstance(inspected, Exception):
                raise inspected
            return str(inspected)
        return "x"

    sampled = threading.Event()
    sample = sandbox_usage.Sampler.sample

    def noted(self: sandbox_usage.Sampler) -> None:
        sample(self)
        if self.usage is not None:
            sampled.set()

    def start(name: str, *args: object, **options: object) -> Finished:
        cgroup(tmp_path, where, 4096, 1_500_000)
        if inspected == ID:
            assert sampled.wait(10), "the sampler never read the cgroup"
        if fails:
            raise SandboxError("the container did not run to the end")
        return Finished(0)

    monkeypatch.setattr(sandbox_usage.Sampler, "sample", noted)
    monkeypatch.setattr(container, "docker", docker)
    monkeypatch.setattr(container, "start", start)
    monkeypatch.setattr(DockerSandbox, "_create", lambda self, *a, **k: None)
    monkeypatch.setattr(DockerSandbox, "_image_variables", lambda self: ())
    sandbox_usage.discard()
    finished = DockerSandbox("image")._launch(["true"], [], {}, "none", 5, tmp_path / "log")
    assert isinstance(finished, Finished)
    return finished.status, sandbox_usage.take()


def test_a_launch_notes_what_its_container_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert launched(monkeypatch, tmp_path, ID) == (0, Usage(4096, 1.5))


def test_a_launch_whose_container_id_is_unread_runs_and_records_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert launched(monkeypatch, tmp_path, SandboxError("no such container")) == (0, None)


def test_a_start_that_raises_still_notes_what_was_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(SandboxError):
        launched(monkeypatch, tmp_path, ID, fails=True)
    assert sandbox_usage.take() == Usage(4096, 1.5)
