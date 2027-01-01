"""The Lambda functions relay ships, the package each runs, and the order `update` moves them in.

A function that reads a run's manifest has to know its fields before anything can submit one, so
the readers go first and the API, which is the only way a manifest gets in, comes after them. The
token function and the lifecycle function both read manifests, and the notify function shares the
API's package. The dashboard and the worker's release go after every function.
"""

from dataclasses import dataclass

API = "api"
BROKER = "broker"
SCRIPTS = {API: "package-api.sh", BROKER: "package-broker.sh"}


@dataclass(frozen=True)
class Part:
    label: str
    resource: str
    package: str


FUNCTIONS = (
    Part("Token function", "broker", BROKER),
    Part("Lifecycle function", "lifecycle", API),
    Part("Notify function", "notify", API),
    Part("API", "api", API),
)

# The stack output that names each part's function.
STACK_FUNCTIONS = {
    "broker": "github_token_function_name",
    "lifecycle": "lifecycle_function_name",
    "notify": "notify_function_name",
    "api": "api_function_name",
}
