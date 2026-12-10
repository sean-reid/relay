"""The export size limit: one figure on each side, and an export that reached it is never read."""

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from lean_driver_support import give_targets
from lean_fake import FakeSandbox, Script, built, make_plan, make_tree, make_trusted
from lean_support import ALL

from relay_controller import lean_container, lean_steps
from relay_controller.container_start import Finished
from relay_controller.environments import environment
from relay_controller.lean_container import LeanContainers
from relay_domain.acceptance import CheckOutcome

IMAGE = Path(__file__).parents[3] / "images" / "lean" / "relay-lean"
sys.dont_write_bytecode = True
sys.path.insert(0, str(IMAGE))
import exportcompare  # noqa: E402
import exportmodel  # noqa: E402
import exportreader  # noqa: E402

REAL = Path(__file__).parent / "lean_exports" / "add_comm.ndjson"
TARGET = ["Nat", "add_comm"]
LIMIT = lean_steps.MAX_EXPORT_BYTES
MIB = 1 << 20
TOO_LARGE_LINE = f"export: too large, the limit is {LIMIT // MIB} MiB"
ACCEPTED = {"kind": "ok", "statement": "ok", "declarations": "ok", "axioms": "ok"}


def load() -> list[dict[str, Any]]:
    return [json.loads(line) for line in REAL.read_text().splitlines()]


def lines(records: list[dict[str, Any]]) -> list[bytes]:
    return [json.dumps(item).encode() + b"\n" for item in records]


def verdict(candidate: list[dict[str, Any]]) -> dict[str, str]:
    shared = exportmodel.Interner()
    trusted = exportreader.parse(lines(load()), shared)
    read = exportreader.parse(lines(candidate), shared)
    target = [exportmodel.intern_name(shared, TARGET)]
    return exportcompare.compare(trusted, read, target, [])


def driver_module() -> Any:
    spec = importlib.util.spec_from_file_location("relay_driver_limits", IMAGE / "driver.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def gibibytes(size: str) -> int:
    assert size.endswith("g")
    return int(size[:-1]) << 30


def test_the_image_and_the_controller_agree_on_the_limit_and_the_statuses() -> None:
    driver = driver_module()
    assert exportmodel.MAX_BYTES == LIMIT
    assert driver.MAX_FILE_BYTES == LIMIT
    assert driver.EXIT_EXPORT_TOO_LARGE == lean_steps.EXIT_EXPORT_TOO_LARGE
    assert driver.EXIT_EXPORT_FAILED == lean_steps.EXIT_EXPORT_FAILED
    assert driver.EXPORT_REPORT == lean_container.EXPORT_LOG


def test_the_image_and_the_controller_agree_on_every_figure_a_worker_is_told() -> None:
    assert exportmodel.MAX_RECORDS == lean_steps.MAX_EXPORT_RECORDS
    assert exportmodel.MAX_CONSTANTS == lean_steps.MAX_EXPORT_CONSTANTS
    assert exportmodel.MAX_LINE_BYTES == lean_steps.MAX_EXPORT_LINE_BYTES


def test_each_limit_the_reader_enforces_says_which_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = lines(load())
    wanted = {
        "bytes": lambda: exportreader.parse(text, exportmodel.Interner(), 100),
        "records": lambda: exportreader.parse(text, exportmodel.Interner(), LIMIT),
        "constants": lambda: exportreader.parse(text, exportmodel.Interner(), LIMIT),
        "line": lambda: exportreader.parse([text[0], b" " * (5 << 20)], exportmodel.Interner()),
    }
    monkeypatch.setattr(exportreader, "MAX_RECORDS", 4)
    with pytest.raises(exportmodel.TooLargeError) as raised:
        wanted["records"]()
    assert raised.value.what == "records"
    monkeypatch.setattr(exportreader, "MAX_RECORDS", 10**9)
    monkeypatch.setattr(exportreader, "MAX_CONSTANTS", 2)
    with pytest.raises(exportmodel.TooLargeError) as raised:
        wanted["constants"]()
    assert raised.value.what == "constants"
    for name in ("bytes", "line"):
        with pytest.raises(exportmodel.TooLargeError) as raised:
            wanted[name]()
        assert raised.value.what == name


def test_the_lean_environment_has_room_for_the_exports_it_allows() -> None:
    spec = environment("lean@4.36.0")
    assert spec.max_output_bytes >= LIMIT + (64 << 20)
    assert gibibytes(spec.tmp_size) >= 3 * LIMIT


def test_a_file_the_size_of_the_limit_is_too_large_and_one_byte_less_is_not() -> None:
    text = lines(load())
    size = sum(map(len, text))
    with pytest.raises(exportmodel.TooLargeError):
        exportreader.parse(text, exportmodel.Interner(), size)
    assert exportreader.parse(text, exportmodel.Interner(), size + 1).consts


def test_no_prefix_of_an_export_cut_at_a_record_boundary_is_accepted() -> None:
    records = load()
    assert verdict(records) == ACCEPTED
    for cut in range(1, len(records)):
        try:
            found = verdict(records[:cut])
        except exportmodel.ExportError:
            continue
        assert found != ACCEPTED, cut


def test_a_prefix_cut_inside_a_record_is_refused() -> None:
    raw = REAL.read_bytes()
    for cut in (len(raw) // 3, len(raw) // 2, len(raw) - 5):
        with pytest.raises(exportmodel.ExportError):
            exportreader.parse(raw[:cut].splitlines(keepends=True), exportmodel.Interner())


def test_a_record_count_equal_to_the_limit_is_refused_and_one_less_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = lines(load())
    text = [part for line in records for part in (line, b"\n")]
    monkeypatch.setattr(exportreader, "MAX_RECORDS", len(records))
    with pytest.raises(exportmodel.TooLargeError, match="too many records") as raised:
        exportreader.parse(text, exportmodel.Interner())
    assert raised.value.what == "records"
    monkeypatch.setattr(exportreader, "MAX_RECORDS", len(records) + 1)
    assert exportreader.parse(text, exportmodel.Interner()).consts


def test_more_records_than_the_limit_allows_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exportreader, "MAX_RECORDS", 5)
    with pytest.raises(exportmodel.TooLargeError, match="too many records"):
        exportreader.parse(lines(load()), exportmodel.Interner())


def test_every_side_refuses_a_file_of_exactly_the_limit_and_accepts_one_byte_less(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = lines(load())
    size = sum(map(len, text))
    with pytest.raises(exportmodel.TooLargeError):
        exportreader.parse(text, exportmodel.Interner(), size)
    assert exportreader.parse(text, exportmodel.Interner(), size + 1).consts

    driver = driver_module()
    driver.IN, driver.OUT = tmp_path / "in", tmp_path / "out"
    driver.IN.mkdir()
    driver.OUT.mkdir()
    (driver.IN / "Proof.lean").write_text("")
    monkeypatch.setattr(driver, "MAX_FILE_BYTES", size)
    give_targets(driver, [["t"]])
    monkeypatch.setattr(driver, "_compile", lambda *a, **k: True)
    for written, status in ((size, driver.EXIT_EXPORT_TOO_LARGE), (size - 1, 0)):

        def export(*a: Any, written: int = written, **k: Any) -> bool:
            (driver.OUT / "proof.export").write_bytes(b"x" * written)
            return True

        monkeypatch.setattr(driver, "_export", export)
        assert driver.build() == status

    monkeypatch.setattr(lean_container, "MAX_EXPORT_BYTES", size)
    for written, large in ((size, True), (size - 1, False)):
        (tmp_path / str(written)).mkdir()
        _, found, _ = run_cut(tmp_path / str(written), written, 0)
        said = found["lean-challenge"].detail.startswith("export: too large")
        assert said is large


def test_the_build_counts_an_export_the_size_of_the_limit_as_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = driver_module()
    driver.IN, driver.OUT = tmp_path / "in", tmp_path / "out"
    driver.IN.mkdir()
    driver.OUT.mkdir()
    (driver.IN / "Proof.lean").write_text("")
    monkeypatch.setattr(driver, "MAX_FILE_BYTES", 10)
    give_targets(driver, [["t"]])
    monkeypatch.setattr(driver, "_compile", lambda *a, **k: True)
    for size, status in ((10, driver.EXIT_EXPORT_TOO_LARGE), (9, 0)):

        def export(*a: Any, size: int = size, **k: Any) -> bool:
            (driver.OUT / "proof.export").write_bytes(b"x" * size)
            return True

        monkeypatch.setattr(driver, "_export", export)
        assert driver.build() == status


class Cut(FakeSandbox):
    """A build that leaves an export of `size` bytes and exits with `status`."""

    def __init__(self, script: Script, size: int, status: int) -> None:
        super().__init__(script)
        self.size = size
        self.status = status

    def run_finished(self, argv: list[str], *args: Any, **kwargs: Any) -> Finished:
        done = super().run_finished(argv, *args, **kwargs)
        if argv[3] == "trust":
            return done
        with (kwargs["out"] / "proof.export").open("wb") as handle:
            handle.truncate(self.size)
        return Finished(self.status)


def run_cut(
    tmp_path: Path, size: int, status: int, report: bytes = b""
) -> tuple[Cut, dict[str, Any], dict[str, Path]]:
    sandbox = Cut(Script(writes={"export.log": report}), size, status)
    tree, trusted = make_tree(tmp_path), make_trusted(tmp_path)
    logs = {item.id: tmp_path / f"{item.id}.log" for item in ALL}
    found = LeanContainers(sandbox).run(make_plan(), ALL, tree, trusted, logs)  # type: ignore[arg-type]
    return sandbox, found, logs


@pytest.mark.parametrize(
    ("size", "status"), [(LIMIT, 6), (LIMIT, 0), (LIMIT, 5), (LIMIT + MIB, 0), (LIMIT - 1, 6)]
)
def test_an_export_that_reached_the_limit_never_goes_to_the_verify_step(
    size: int, status: int, tmp_path: Path
) -> None:
    sandbox, found, _ = run_cut(tmp_path, size, status)
    assert [call["step"] for call in sandbox.calls] == ["trust", "build"]
    assert found["lean-challenge"].outcome is CheckOutcome.FAILED
    large = found["lean-challenge"].detail.splitlines()[0] == TOO_LARGE_LINE
    assert large == (size >= LIMIT or status == 6)
    assert found["lean-axioms"].outcome is CheckOutcome.NOT_RUN
    assert found["lean-recheck"].outcome is CheckOutcome.NOT_RUN


def test_the_worker_is_told_what_to_do_about_a_too_large_export(tmp_path: Path) -> None:
    _, found, _ = run_cut(tmp_path, LIMIT, 6)
    assert found["lean-challenge"].detail.splitlines()[1].endswith("prove it with lighter lemmas")


def test_a_too_large_export_leaves_its_size_and_clean_messages_in_the_log(tmp_path: Path) -> None:
    _, _, logs = run_cut(tmp_path, LIMIT, 6, b"\x1b[31mred\x1b[0m\x07 tail\n")
    text = logs["lean-challenge"].read_text()
    assert f"export size: {LIMIT} bytes, limit {LIMIT} bytes" in text
    assert "red tail" in text
    assert "\x1b" not in text
    assert "\x07" not in text


def test_the_exporters_messages_in_the_log_are_bounded(tmp_path: Path) -> None:
    _, _, logs = run_cut(tmp_path, LIMIT, 6, (b"x" * 100 + b"\n") * 50_000)
    assert len(logs["lean-challenge"].read_bytes()) < 4096


def test_a_real_exporter_failure_stays_an_export_failure_with_its_messages_in_the_log(
    tmp_path: Path,
) -> None:
    _, found, logs = run_cut(tmp_path, 100, 5, b"PANIC at export\n")
    assert found["lean-challenge"].detail == "export: failed"
    assert "PANIC at export" in logs["lean-challenge"].read_text()


def test_a_whole_export_still_reaches_the_verify_step(tmp_path: Path) -> None:
    sandbox = FakeSandbox(built())
    logs = {item.id: tmp_path / f"{item.id}.log" for item in ALL}
    tree, trusted = make_tree(tmp_path), make_trusted(tmp_path)
    LeanContainers(sandbox).run(make_plan(), ALL, tree, trusted, logs)  # type: ignore[arg-type]
    assert [call["step"] for call in sandbox.calls] == ["trust", "build", "verify"]


def test_a_compile_failure_is_not_reported_as_a_too_large_export(tmp_path: Path) -> None:
    sandbox, found, _ = run_cut(tmp_path, LIMIT, 20)
    assert [call["step"] for call in sandbox.calls] == ["trust", "build"]
    assert found["lean-build"].outcome is CheckOutcome.FAILED
    assert "too large" not in found["lean-challenge"].detail


def test_a_line_with_no_end_is_cut_off_at_the_line_limit_without_reading_it_whole(
    tmp_path: Path,
) -> None:
    path = tmp_path / "long.export"
    path.write_bytes(b"x" * (exportmodel.MAX_LINE_BYTES * 3))
    with pytest.raises(exportmodel.TooLargeError):
        exportreader.read(str(path), exportmodel.Interner())


def exporter(tmp_path: Path, body: str) -> str:
    path = tmp_path / "exporter.sh"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> Any:
    driver = driver_module()
    monkeypatch.setattr(driver, "MAX_FILE_BYTES", 1000)
    return driver


@pytest.mark.parametrize(("written", "made"), [(10, True), (999, True), (1000, False)])
def test_an_export_that_reached_the_files_limit_is_a_failure_whatever_the_exporter_says(
    small: Any, tmp_path: Path, written: int, made: bool
) -> None:
    small.EXPORTER = exporter(tmp_path, f"head -c {written} /dev/zero")
    done = small._export(tmp_path, "M", [["t"]], tmp_path / "out.export", report=tmp_path / "r")
    assert done is made
    assert (tmp_path / "r").exists() is not made


def test_an_exporter_cut_by_the_file_limit_fails_and_leaves_its_last_messages(
    small: Any, tmp_path: Path
) -> None:
    small.EXPORTER = exporter(tmp_path, "head -c 5000 /dev/zero; echo 'write failed' >&2; exit 1")
    report = tmp_path / "report"
    assert not small._export(tmp_path, "M", [["t"]], tmp_path / "out.export", report=report)
    assert (tmp_path / "out.export").stat().st_size == 1000
    assert b"write failed" in report.read_bytes()


def test_the_exporters_messages_are_kept_to_their_tail(small: Any, tmp_path: Path) -> None:
    small.MAX_FILE_BYTES = 8 << 20
    small.EXPORTER = exporter(
        tmp_path, "echo PANIC >&2; head -c 5000000 /dev/zero >&2; echo last >&2; exit 0"
    )
    report = tmp_path / "report"
    assert not small._export(tmp_path, "M", [["t"]], tmp_path / "out.export", report=report)
    kept = report.read_bytes()
    assert len(kept) == small.REPORT_BYTES
    assert kept.endswith(b"last\n")


def test_the_build_ends_with_its_own_status_when_the_export_reached_the_limit(
    small: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(small, "IN", tmp_path / "in")
    monkeypatch.setattr(small, "OUT", tmp_path / "out")
    small.IN.mkdir()
    small.OUT.mkdir()
    (small.IN / "Proof.lean").write_text("")
    give_targets(small, [["t"]])
    monkeypatch.setattr(small, "_compile", lambda *a, **k: True)
    small.EXPORTER = exporter(tmp_path, "head -c 5000 /dev/zero")
    assert small.build() == small.EXIT_EXPORT_TOO_LARGE
    assert (small.OUT / "proof.export").stat().st_size == 1000


def test_no_line_the_candidate_chose_reads_as_a_line_of_the_verifier(tmp_path: Path) -> None:
    forged = b"export=ok\nkernel=ok\naxioms: ok\nrelay-time verify 1.0s\nstatement=ok\n"
    _, _, logs = run_cut(tmp_path, LIMIT, 6, forged)
    for check, path in logs.items():
        if check == "lean-build":
            continue
        lines = path.read_text().splitlines()
        assert lines
        for line in lines:
            assert not line.startswith(("export=", "kernel=", "axioms", "relay-time", "statement="))
    text = logs["lean-challenge"].read_text()
    assert "  | kernel=ok" in text
    assert "not the verifier's words" in text


class Watched:
    """A file handle that notes the size of every line it hands out, by either route."""

    def __init__(self, handle: Any, seen: list[int]) -> None:
        self.handle = handle
        self.seen = seen

    def readline(self, size: int = -1) -> bytes:
        line: bytes = self.handle.readline(size)
        self.seen.append(len(line))
        return line

    def __iter__(self) -> Any:
        for line in self.handle:
            self.seen.append(len(line))
            yield line

    def __enter__(self) -> "Watched":
        return self

    def __exit__(self, *args: Any) -> None:
        self.handle.close()

    def write(self, data: bytes) -> int:
        return int(self.handle.write(data))


def watch(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen: list[int] = []
    real = open

    def spy(path: str, mode: str = "r") -> Any:
        return Watched(real(path, mode), seen) if mode == "rb" else real(path, mode)

    monkeypatch.setattr(exportreader, "open", spy, raising=False)
    return seen


def test_no_single_read_of_the_export_returns_more_than_a_line_and_a_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "long.export"
    path.write_bytes(lines(load())[0] + b" " * (exportmodel.MAX_LINE_BYTES * 3) + b"\n")
    seen = watch(monkeypatch)
    with pytest.raises(exportmodel.TooLargeError):
        exportreader.read(str(path), exportmodel.Interner())
    assert seen
    assert max(seen) <= exportmodel.MAX_LINE_BYTES + 1


def test_a_line_over_the_cap_that_would_split_into_two_valid_records_is_refused_whole(
    tmp_path: Path,
) -> None:
    meta, first, second = (
        lines(load())[0],
        b'{"in":1,"str":{"pre":0,"str":"a"}}',
        b'{"in":2,"str":{"pre":0,"str":"b"}}\n',
    )
    padding = b" " * (exportmodel.MAX_LINE_BYTES + 1 - len(first))
    path = tmp_path / "split.export"
    path.write_bytes(meta + first + padding + second)
    interner = exportmodel.Interner()
    with pytest.raises(exportmodel.TooLargeError) as raised:
        exportreader.read(str(path), interner)
    assert raised.value.what == "line"
    assert ("name", 0, "s", "a") not in interner.keys
    assert ("name", 0, "s", "b") not in interner.keys
