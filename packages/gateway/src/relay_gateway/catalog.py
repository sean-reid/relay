"""The price catalogs pinned with this release."""

from importlib import resources

from relay_domain.loading import load_json
from relay_gateway.pricing import PriceCatalog

CURRENT = "2026-11-25"


def load_catalog(version: str = CURRENT) -> PriceCatalog:
    """Load a pinned catalog by version. One-hour cache writes are unpriced, so they are refused."""
    text = resources.files("relay_gateway").joinpath("catalogs", f"{version}.json").read_text()
    catalog = PriceCatalog.model_validate(load_json(text))
    if catalog.version != version:
        raise ValueError(f"catalog file {version} declares version {catalog.version}")
    return catalog
