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
import threading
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
_saved: dict[str, tuple[bytes, list[Any]]] = {}


_ever: dict[str, BackendDict[Any]] = {}
_LOCKS = (type(threading.RLock()), type(threading.Lock()))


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
    """Backend dicts, locks, local functions and keys stay the very objects they are, since they are not
    pickled by name or are never changed."""

    def __init__(self, file: io.BytesIO, held: list[Any]) -> None:
        super().__init__(file, protocol=pickle.HIGHEST_PROTOCOL)
        self._held = held

    def persistent_id(self, obj: Any) -> Any:
        if isinstance(obj, BackendDict):
            return ("backend-dict", obj._id)
        local = isinstance(obj, types.FunctionType) and "<" in obj.__qualname__
        if local or isinstance(obj, _LOCKS) or type(obj).__module__.startswith("cryptography"):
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


def _culprits(known: dict[str, Any]) -> str:
    failed = []
    for backend in known.values():
        try:
            _dump(dict(backend.items()), [])
        except Exception as error:
            failed.append(f"{backend.service_name}: {type(error).__name__}: {error}")
    return "; ".join(failed)


def snapshot(name: str) -> int:
    """Everything goes into one pickle, so an object that two backends or a global share is one
    object again after a restore."""
    with backend_lock:
        known = _backend_dicts()
        held: list[Any] = []
        everything = {
            "backends": {key: dict(value.items()) for key, value in known.items()},
            "globals": _globals(),
        }
        try:
            data = _dump(everything, held)
        except Exception as error:
            raise RuntimeError(f"cannot keep: {_culprits(known) or error}") from None
        _saved[name] = (data, held)
        return len(data)


def restore(name: str) -> None:
    data, held = _saved[name]
    with backend_lock:
        known = _backend_dicts()
        everything = _load(data, known, held)
        for target in known.values():
            target.clear()
        BackendDict._instances.clear()
        reset_model_data()
        for key, accounts in everything["backends"].items():
            known[key].update(accounts)
            BackendDict._instances.append(known[key])
        current = _globals()
        for key, value in everything["globals"].items():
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
