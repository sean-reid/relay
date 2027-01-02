"""A sandbox says where its copy of the tree is while a container has it."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from relay_controller.container import DockerSandbox
from relay_controller.container_start import Finished
from relay_controller.work_copy import told


def test_the_copy_is_told_while_a_container_has_it_and_only_by_that_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[tuple[Path | None, tuple[str, ...]]] = []
    during: list[bytes] = []

    def launch(self: DockerSandbox, *given: Any) -> Finished:
        if said and said[-1][0] is not None:
            during.append((said[-1][0] / "kept.txt").read_bytes())
        return Finished(0)

    monkeypatch.setattr(DockerSandbox, "_launch", launch)
    tree, out = tmp_path / "tree", tmp_path / "out"
    tree.mkdir()
    out.mkdir()
    (tree / "kept.txt").write_text("here\n")
    sandbox = DockerSandbox("image", discard=("**/node_modules/**",))

    def receive(copy: Path | None, discard: Sequence[str]) -> None:
        said.append((copy, tuple(discard)))

    def run(box: DockerSandbox) -> None:
        box.run(
            ["true"],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=5,
            log=tmp_path / "log",
        )

    run(told(sandbox, receive))
    of_the_told = len(said)
    run(sandbox)

    assert during == [b"here\n"]
    assert [entry[1] for entry in said] == [("**/node_modules/**",), ()]
    assert said[0][0] != tree
    assert said[1][0] is None
    assert len(said) == of_the_told
