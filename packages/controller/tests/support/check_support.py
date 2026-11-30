from relay_domain.acceptance import CheckDefinition


def definition(*argv: str, **fields: object) -> CheckDefinition:
    values: dict[str, object] = {
        "id": "unit",
        "adapter": "command",
        "version": 2,
        "environment": "shell@project",
        "argv": argv,
        "timeout_seconds": 10,
    }
    values.update(fields)
    return CheckDefinition.model_validate(values)


def sh(script: str, **fields: object) -> CheckDefinition:
    return definition("sh", "-c", script, **fields)
