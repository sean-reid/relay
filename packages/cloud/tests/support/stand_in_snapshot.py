# mypy: disable-error-code="attr-defined,assignment,method-assign,misc"
"""Saving and restoring everything the stand-in server holds.

Importing this module adds two calls to the server, answered before moto sees them:

    POST /relay-stand-in/snapshot?name=N   keeps the server's whole state under N
    POST /relay-stand-in/restore?name=N    puts the server back to exactly that state

The state is moto's own backends plus every module-level dict, list and set of the server script,
so a patch that keeps something in a global is covered without being named here. Call it only
while no command is talking to the server.
"""

import collections
import io
import pickle
import sys
import traceback
import types
import weakref
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qs

from moto.core.base_backend import BackendDict, backend_lock
from moto.core.model_instances import reset_model_data
from moto.server import DomainDispatcherApplication

PREFIX = "/relay-stand-in/"
_saved: dict[str, tuple[Any, Any, Any]] = {}


_ever: dict[str, BackendDict[Any]] = {}


def _backend_dicts() -> dict[str, BackendDict[Any]]:
    """Every backend dict moto has used since the server started, a reset or not."""
    _ever.update({d._id: d for d in BackendDict._instances})
    return _ever


def _globals() -> dict[str, Any]:
    server = sys.modules["__main__"]
    return {
        name: value
        for name, value in vars(server).items()
        if type(value) in (dict, list, set) and not name.startswith("__")
    }


def _blank(cls: Any) -> Any:
    return cls.__new__(cls)


def _fill(obj: Any, state: tuple[dict[str, Any], dict[Any, Any], Any]) -> None:
    """Sets a dict subclass's contents as the dict holds them, whatever its own methods do: a
    constructor that wants arguments, or an `items` that shows only the newest of many versions."""
    attributes, items, factory = state
    obj.__dict__.update(attributes)
    dict.update(obj, items)
    if isinstance(obj, defaultdict):
        obj.default_factory = factory


class _Pickler(pickle.Pickler):
    """Backend dicts, local functions and keys stay the very objects they are, since they are not
    pickled by name or are never changed."""

    def __init__(self, file: io.BytesIO, held: list[Any]) -> None:
        super().__init__(file, protocol=pickle.HIGHEST_PROTOCOL)
        self._held = held

    def persistent_id(self, obj: Any) -> Any:
        if isinstance(obj, BackendDict):
            return ("backend-dict", obj._id)
        local = isinstance(obj, types.FunctionType) and "<" in obj.__qualname__
        if local or type(obj).__module__.startswith("cryptography"):
            self._held.append(obj)
            return ("held", len(self._held) - 1)
        return None

    def reducer_override(self, obj: Any) -> Any:
        if isinstance(obj, weakref.WeakValueDictionary):
            return (weakref.WeakValueDictionary, (), None, None, iter(list(obj.items())))
        if (
            isinstance(obj, dict)
            and type(obj) not in (dict, defaultdict)
            and not isinstance(obj, collections.OrderedDict)
        ):
            factory = getattr(obj, "default_factory", None)
            state = (dict(obj.__dict__), dict(dict.items(obj)), factory)
            return (_blank, (type(obj),), state, None, None, _fill)
        return NotImplemented


class _Unpickler(pickle.Unpickler):
    def __init__(self, data: io.BytesIO, known: dict[str, Any], held: list[Any]) -> None:
        super().__init__(data)
        self._known, self._held = known, held

    def persistent_load(self, pid: Any) -> Any:
        return self._known[pid[1]] if pid[0] == "backend-dict" else self._held[pid[1]]


def _dump(value: Any, held: list[Any]) -> bytes:
    buffer = io.BytesIO()
    _Pickler(buffer, held).dump(value)
    return buffer.getvalue()


def _load(data: bytes, known: dict[str, Any], held: list[Any]) -> Any:
    return _Unpickler(io.BytesIO(data), known, held).load()


def snapshot(name: str) -> int:
    with backend_lock:
        known = _backend_dicts()
        held: list[Any] = []
        failed = []
        parts: dict[str, bytes] = {}
        for key, backend in known.items():
            try:
                parts[key] = _dump(dict(backend.items()), held)
            except Exception as error:
                failed.append(f"{backend.service_name}: {type(error).__name__}: {error}")
        if failed:
            raise RuntimeError("cannot keep: " + "; ".join(failed))
        _saved[name] = (parts, _dump(_globals(), held), held)
        return sum(len(part) for part in parts.values())


def restore(name: str) -> None:
    parts, kept, held = _saved[name]
    with backend_lock:
        known = _backend_dicts()
        for target in known.values():
            target.clear()
        BackendDict._instances.clear()
        reset_model_data()
        for key, part in parts.items():
            known[key].update(_load(part, known, held))
            BackendDict._instances.append(known[key])
        current = _globals()
        for key, value in _load(kept, known, held).items():
            if isinstance(value, list):
                current[key][:] = value
            else:
                current[key].clear()
                current[key].update(value)


_dispatch = DomainDispatcherApplication.__call__


def _answer(self: DomainDispatcherApplication, environ: dict[str, Any], respond: Any) -> Any:
    path = environ.get("PATH_INFO", "")
    if not path.startswith(PREFIX):
        return _dispatch(self, environ, respond)
    name = parse_qs(environ.get("QUERY_STRING", "")).get("name", [""])[0]
    action = path[len(PREFIX) :]
    try:
        if action == "snapshot":
            body = str(snapshot(name))
        elif action == "restore":
            restore(name)
            body = "restored"
        else:
            raise KeyError(action)
    except Exception:
        payload = traceback.format_exc().encode()
        respond("500 Internal Server Error", [("Content-Length", str(len(payload)))])
        return [payload]
    payload = body.encode()
    respond("200 OK", [("Content-Length", str(len(payload)))])
    return [payload]


DomainDispatcherApplication.__call__ = _answer
