"""Makes the stand-in answer faster without changing any answer.

moto reads its own package directory, and checks about two hundred folders in it, to find out
whether a request's host names a service, and it does that twice for every request. The folders
never change while the server runs, so they are listed once.
"""

from collections.abc import Iterator

from moto import backends

_FOLDERS = tuple(backends.list_of_moto_modules())


def _list_of_moto_modules() -> Iterator[str]:
    return iter(_FOLDERS)


backends.list_of_moto_modules = _list_of_moto_modules
