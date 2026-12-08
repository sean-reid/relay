"""Answer collection requests from standard input, one JSON list of pytest arguments per line.

Each answer is one JSON line with the ids pytest kept, or its exit code when it failed. The test
modules are imported once, so every request after the first costs a second or two.
"""

import json
import os
import sys

import pytest


class Recorder:
    def __init__(self) -> None:
        self.ids: list[str] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.ids = [item.nodeid for item in session.items]


def main() -> None:
    answers = sys.stdout
    sys.stdout = open(os.devnull, "w")  # noqa: SIM115
    for line in sys.stdin:
        recorder = Recorder()
        code = pytest.main(
            ["--collect-only", "-q", "-p", "no:cacheprovider", *json.loads(line)],
            plugins=[recorder],
        )
        answers.write(json.dumps({"code": int(code), "ids": recorder.ids}) + "\n")
        answers.flush()


if __name__ == "__main__":
    main()
