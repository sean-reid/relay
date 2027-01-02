"""What one attempt has changed and last done, read while its session runs."""

from collections.abc import Sequence
from pathlib import Path

from relay_domain.progress import Diffstat, ToolCall
from relay_worker.diffstat import Diffstats
from relay_worker.tool_calls import recent_calls


class Activity:
    """The session says where its files are and `look` reads them, each from its own thread.
    A read that fails keeps the last answer. Without `diffstats` no diffstat is measured."""

    def __init__(self, diffstats: Diffstats | None = None, hidden: Sequence[str] = ()) -> None:
        self._diffstats = diffstats
        self._hidden = tuple(hidden)
        self._out: Path | None = None
        self._copy: tuple[Path, Sequence[str]] | None = None
        self._diff: Diffstat | None = None
        self._calls: tuple[ToolCall, ...] = ()

    def results(self, out: Path | None) -> None:
        self._out = out

    def working_copy(self, copy: Path | None, discard: Sequence[str] = ()) -> None:
        self._copy = None if copy is None else (copy, discard)

    def look(self) -> tuple[Diffstat | None, tuple[ToolCall, ...]]:
        out, copy = self._out, self._copy
        if out is not None:
            calls = recent_calls(out, self._hidden)
            self._calls = self._calls if calls is None else calls
        if copy is not None and self._diffstats is not None:
            diff = self._diffstats.measure(*copy, hidden=self._hidden)
            # A copy that is being removed would read as every file deleted.
            if diff is not None and self._copy == copy:
                self._diff = diff
        return self._diff, self._calls

    def close(self) -> None:
        if self._diffstats is not None:
            self._diffstats.close()
