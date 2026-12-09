"""A gateway a sandbox container can reach in the current network mode, for tests that run the
real agent in a container. On Docker Desktop the host's loopback is reachable; on a native
Linux engine the internal network reaches only the address `bind_address` names."""

import os
from collections.abc import Iterator
from typing import Any

import pytest

from relay_controller.sandbox_net import bind_address
from relay_gateway.fake_provider import COUNTED_TOKENS, FakeUpstream
from relay_gateway.serve import Serving, serving


async def _count(body: Any, betas: tuple[str, ...]) -> int:
    return COUNTED_TOKENS


@pytest.fixture
def gateway(
    upstream: tuple[FakeUpstream, str], net_mode: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Serving]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    assert os.environ["RELAY_SANDBOX_NET"] == net_mode
    with serving(host=bind_address(), api_base=upstream[1], count_tokens=_count) as handle:
        yield handle
