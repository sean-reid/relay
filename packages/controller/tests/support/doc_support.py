"""Run `relay-doc` in a scratch tree, in process, and read what it printed."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import relay_doc

Run = Callable[..., tuple[int, str]]

PROGRAM = Path(relay_doc.__file__).resolve()


@pytest.fixture
def doc_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "tree"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def doc(capsys: pytest.CaptureFixture[str], doc_tree: Path) -> Run:
    """Run relay-doc with the given arguments in the scratch tree; returns (status, stdout)."""

    def go(*args: str) -> tuple[int, str]:
        status = relay_doc.main(list(args))
        return status, capsys.readouterr().out

    return go


def write(root: Path, name: str, text: str | bytes) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def claim_map(passage: str, quote: str, source: str, **extra: Any) -> str:
    return json.dumps({"claims": [{"passage": passage, "quote": quote, "source": source}], **extra})
