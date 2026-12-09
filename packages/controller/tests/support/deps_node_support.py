"""Lock and tarball builders for the npm tests: what npm writes for a registry package, and the
tarball a registry serves for it."""

import base64
import hashlib
import io
import json
import tarfile
from typing import Any

REGISTRY = "https://registry.npmjs.org"


def integrity(data: bytes = b"x", algorithm: str = "sha512") -> str:
    digest = hashlib.new(algorithm, data).digest()
    return f"{algorithm}-{base64.b64encode(digest).decode()}"


def package(name: str, version: str = "1.0.0", **more: Any) -> dict[str, Any]:
    bare = name.rsplit("/", 1)[-1]
    return {
        "version": version,
        "resolved": f"{REGISTRY}/{name}/-/{bare}-{version}.tgz",
        "integrity": integrity(name.encode()),
        **more,
    }


def lock(packages: dict[str, Any], root: dict[str, Any] | None = None, version: int = 3) -> bytes:
    body = {"name": "app", "lockfileVersion": version, "packages": {"": root or {}, **packages}}
    return json.dumps(body).encode()


def archive(members: list[tuple[str, bytes | None, dict[str, Any]]]) -> bytes:
    """A gzipped tar: (name, content or None for a directory, extra TarInfo fields)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, content, extra in members:
            info = tarfile.TarInfo(name)
            info.mode = extra.pop("mode", 0o644)
            for key, value in extra.items():
                setattr(info, key, value)
            if content is None and "type" not in extra:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif content is None:
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return out.getvalue()


def package_tar(files_: dict[str, bytes], **modes: int) -> bytes:
    return archive([(f"package/{n}", c, {"mode": modes.get(n, 0o644)}) for n, c in files_.items()])


def locked(name: str, version: str, data: bytes, **more: Any) -> dict[str, Any]:
    bare = name.rsplit("/", 1)[-1]
    entry = package(name, version, **more)
    entry["resolved"] = f"{REGISTRY}/{name}/-/{bare}-{version}.tgz"
    entry["integrity"] = integrity(data)
    return entry
