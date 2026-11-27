from collections.abc import Iterator

import pytest
from idp_fixture import FakeIdp


@pytest.fixture
def idp() -> Iterator[FakeIdp]:
    with FakeIdp() as server:
        yield server
