"""The pinned source commit of a run, as the dependency install reads it."""

from relay_controller.deps_types import MAX_TRACKED, DependencyError
from relay_controller.workspace import Workspace, WorkspaceError


class CommitSource:
    """Reads files from `commit` in `workspace`. A path that is not a regular file is refused."""

    def __init__(self, workspace: Workspace, commit: str) -> None:
        self._workspace = workspace
        self._commit = commit

    def read(self, path: str) -> bytes | None:
        try:
            return self._workspace.blob(self._commit, path)
        except WorkspaceError as error:
            raise DependencyError(str(error)) from error

    def paths(self) -> tuple[str, ...]:
        found = self._workspace.paths(self._commit)
        if len(found) > MAX_TRACKED:
            raise DependencyError(f"the source commit tracks over {MAX_TRACKED} paths")
        return found

    def committed(self, path: str) -> bool:
        return self._workspace.has_path(self._commit, path)

    def tree(self, path: str) -> str | None:
        try:
            return self._workspace.tree_id(self._commit, path)
        except WorkspaceError as error:
            raise DependencyError(str(error)) from error
