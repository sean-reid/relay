"""The module holds no provider and no backend, and the root calls it with the same variables and
outputs."""

import re

from relay_cloud.checkout import find


def test_the_module_holds_no_provider_configuration_and_no_backend() -> None:
    for path in (find().root / "infra" / "relay").glob("*.tf"):
        text = path.read_text()
        assert not re.search(r'^provider\s+"', text, re.MULTILINE), path.name
        assert not re.search(r'^\s*backend\s+"', text, re.MULTILINE), path.name


def test_the_root_declares_every_module_variable_and_output_as_the_module_does() -> None:
    def variables(directory: str) -> dict[str, tuple[str | None, str | None]]:
        text = (find().root / "infra" / directory / "variables.tf").read_text()
        found: dict[str, tuple[str | None, str | None]] = {}
        for name, body in re.findall(r'^variable "(\w+)" \{\n(.*?)\n\}\n', text, re.S | re.M):
            default = re.search(r"^  default\s*=\s*(.+)$", body, re.MULTILINE)
            described = re.search(r"^  description\s*=\s*(.+)$", body, re.MULTILINE)
            found[name] = (default and default.group(1), described and described.group(1))
        return found

    def outputs(directory: str) -> dict[str, str]:
        found: dict[str, str] = {}
        for path in (find().root / "infra" / directory).glob("*.tf"):
            for name, body in re.findall(
                r'^output "(\w+)" \{\n(.*?)\n\}\n', path.read_text(), re.S | re.M
            ):
                described = re.search(r"^  description\s*=\s*(.+)$", body, re.MULTILINE)
                assert described, name
                found[name] = described.group(1)
        return found

    module, root = variables("relay"), variables("platform")
    assert set(root) - {"region"} <= set(module)
    for name, same in root.items():
        if name != "region":
            assert module[name] == same, name
    called = (find().root / "infra" / "platform" / "main.tf").read_text()
    wired = re.findall(r"^  (\w+) += var\.\1$", called, re.M)
    assert sorted(set(root) - {"region"}) == sorted(wired)
    assert outputs("platform") == outputs("relay")
