"""An execution environment serves many invocations, and each client is costly to build."""

from typing import Any

import pytest

import relay_lifecycle.handler as handler
from relay_lifecycle.aws import Aws
from relay_lifecycle.connection import StoreClients


def test_the_clients_are_built_once_for_every_invocation_of_an_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[str] = []
    edge = Aws(object(), object(), object())
    held = StoreClients(object(), object())

    def clients() -> Aws:
        built.append("edge")
        return edge

    def store_clients(environ: Any) -> StoreClients:
        built.append("store")
        return held

    seen: list[StoreClients] = []

    def open_store(environ: Any, clients: StoreClients) -> str:
        seen.append(clients)
        return "store"

    def tick(environ: Any, given: Aws, store: Any, now: Any, source: str) -> dict[str, Any]:
        assert given is edge
        assert store == "store"
        return {"source": source}

    monkeypatch.setattr(handler, "clients", clients)
    monkeypatch.setattr(handler, "store_clients", store_clients)
    monkeypatch.setattr(handler, "open_store", open_store)
    monkeypatch.setattr(handler, "tick", tick)
    for _ in range(5):
        assert handler.handle({"source": "schedule"}, None) == {"source": "schedule"}
    assert built == ["edge", "store"]
    assert seen == [held] * 5
