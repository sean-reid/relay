import json
from pathlib import Path
from typing import Any

import pytest
import yaml

HANDOFF = Path(__file__).parents[3] / "fixtures" / "handoffs" / "finite-model-demo"


@pytest.fixture
def run_data() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((HANDOFF / "run.yaml").read_text())
    return data


@pytest.fixture
def acceptance_data() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((HANDOFF / "acceptance.json").read_text())
    return data
