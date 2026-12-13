"""The replay settings of a check, which its process reads from the environment."""

import json

from relay_domain.acceptance import CheckDefinition

NORMALIZE = "RELAY_NORMALIZE"
KNOWN_DIFFS = "RELAY_KNOWN_DIFFS"


def replay_variables(definition: CheckDefinition) -> dict[str, str]:
    """The JSON lists of the check's `normalize` and `known_diffs`, for the ones it has."""
    found = {NORMALIZE: definition.normalize, KNOWN_DIFFS: definition.known_diffs}
    return {name: json.dumps(list(patterns)) for name, patterns in found.items() if patterns}
