import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from relay_domain.schema import PUBLISHED, export, main, stale

ROOT = Path(__file__).parents[3]
HANDOFF = ROOT / "fixtures" / "handoffs" / "finite-model-demo"


def test_published_schemas_match_the_contracts() -> None:
    assert stale(ROOT / "schemas") == []


def test_export_writes_one_file_per_contract(tmp_path: Path) -> None:
    written = export(tmp_path)
    assert {path.name for path in written} == {f"{name}.schema.json" for name in PUBLISHED}
    schema = json.loads((tmp_path / "run-manifest.schema.json").read_text())
    assert schema["additionalProperties"] is False
    assert schema["$defs"]["Budget"]["properties"]["total_usd"]["type"] == "string"


def test_check_mode_flags_a_drifted_file(tmp_path: Path) -> None:
    export(tmp_path)
    assert main(["export", "--check", str(tmp_path)]) == 0
    (tmp_path / "event.schema.json").write_text("{}\n")
    assert main(["export", "--check", str(tmp_path)]) == 1


def test_validate_accepts_the_reference_handoff(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["validate", str(HANDOFF / "run.yaml")]) == 0
    assert capsys.readouterr().out.startswith("valid  manifest sha256 ")


def test_validate_reports_an_undefined_check(
    tmp_path: Path, run_data: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    run_data["tasks"][0]["acceptance_checks"] = ["rust-tests", "rust-clippy"]
    (tmp_path / "run.yaml").write_text(yaml.safe_dump(run_data))
    (tmp_path / "acceptance.json").write_text((HANDOFF / "acceptance.json").read_text())
    assert main(["validate", str(tmp_path / "run.yaml")]) == 1
    assert "rust-implementation requires undefined checks: rust-clippy" in capsys.readouterr().err


@pytest.mark.parametrize("content", [b"", b"tasks: [", b"\xff\xfe\x00", b"- just a list\n"])
def test_validate_reports_unreadable_input_without_a_traceback(
    tmp_path: Path, content: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "run.yaml").write_bytes(content)
    assert main(["validate", str(tmp_path / "run.yaml")]) == 1
    assert "run.yaml" in capsys.readouterr().err


def test_validate_reports_a_missing_acceptance_manifest(
    tmp_path: Path, run_data: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "run.yaml").write_text(yaml.safe_dump(run_data))
    assert main(["validate", str(tmp_path / "run.yaml")]) == 1
    assert "acceptance.json" in capsys.readouterr().err


def test_validate_refuses_an_acceptance_file_with_a_repeated_key(
    tmp_path: Path, run_data: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "run.yaml").write_text(yaml.safe_dump(run_data))
    text = (
        (HANDOFF / "acceptance.json")
        .read_text()
        .replace(
            '"adapter": "lean_challenge",', '"adapter": "lean_challenge", "adapter": "command",'
        )
    )
    (tmp_path / "acceptance.json").write_text(text)
    assert main(["validate", str(tmp_path / "run.yaml")]) == 1
    assert "duplicate key 'adapter'" in capsys.readouterr().err


@pytest.mark.parametrize("adapter", ["document_build", "claim_map"])
def test_validate_refuses_a_check_no_adapter_can_run(
    tmp_path: Path, adapter: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "run.yaml").write_text((HANDOFF / "run.yaml").read_text())
    checks = json.loads((HANDOFF / "acceptance.json").read_text())
    next(item for item in checks["checks"] if item["id"] == "docs-build")["adapter"] = adapter
    (tmp_path / "acceptance.json").write_text(json.dumps(checks))
    assert main(["validate", str(tmp_path / "run.yaml")]) == 1
    assert f"check docs-build uses the {adapter} adapter, which nothing can run" in (
        capsys.readouterr().err
    )
