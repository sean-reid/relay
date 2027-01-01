"""A sandbox says where its copy of the tree is while a container has it."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from relay_controller.container import DockerSandbox
from relay_controller.container_start import Finished
from relay_controller.work_copy import telling


def test_the_copy_is_told_while_it_is_there_and_taken_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[tuple[Path | None, tuple[str, ...]]] = []
    during: list[bytes] = []

    def launch(self: DockerSandbox, *given: Any) -> Finished:
        copy = told[-1][0]
        assert copy is not None
        during.append((copy / "kept.txt").read_bytes())
        return Finished(0)

    monkeypatch.setattr(DockerSandbox, "_launch", launch)
    tree, out = tmp_path / "tree", tmp_path / "out"
    tree.mkdir()
    out.mkdir()
    (tree / "kept.txt").write_text("here\n")
    sandbox = DockerSandbox("image", discard=("**/node_modules/**",))

    def receive(copy: Path | None, discard: Sequence[str]) -> None:
        told.append((copy, tuple(discard)))

    def run() -> None:
        sandbox.run(
            ["true"],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=5,
            log=tmp_path / "log",
        )

    with telling(receive):
        run()
    run_outside = len(told)

    assert during == [b"here\n"]
    assert [entry[1] for entry in told] == [("**/node_modules/**",), ()]
    assert told[0][0] != tree
    assert told[1][0] is None
    monkeypatch.setattr(DockerSandbox, "_launch", lambda self, *given: Finished(0))
    run()
    assert len(told) == run_outside
