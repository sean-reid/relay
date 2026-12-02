"""Warnings for manifest fields whose values promise something relay does not do."""

from relay_domain.manifest import Publication, RunManifest

KNOWN_PROJECT_PROFILES = frozenset({"personal-standard@1"})


def unenforced_warnings(manifest: RunManifest) -> list[str]:
    policy = manifest.policy
    warnings: list[str] = []
    if manifest.execution.max_parallel_tasks > 1:
        warnings.append(
            f"execution.max_parallel_tasks is {manifest.execution.max_parallel_tasks}, "
            "but tasks run one at a time"
        )
    for name in ("require_all_tasks", "require_integrated_candidate_checks"):
        if not getattr(manifest.acceptance, name):
            warnings.append(f"acceptance.{name} is false, but the requirement applies anyway")
    if policy.publication is Publication.AUTO_MERGE_AFTER_CHECKS:
        warnings.append(
            "policy.publication is auto_merge_after_checks, but nothing merges; "
            "it behaves as pull_request_only"
        )
    if policy.project_profile not in KNOWN_PROJECT_PROFILES:
        warnings.append(
            f"policy.project_profile is {policy.project_profile}, "
            "but the name selects nothing and changes no behaviour"
        )
    if policy.sandbox_deployment_profile is not None:
        warnings.append(
            f"policy.sandbox_deployment_profile is {policy.sandbox_deployment_profile}, "
            "but the name selects nothing and changes no behaviour"
        )
    return warnings
