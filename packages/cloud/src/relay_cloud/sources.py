"""Which source this relay deploys from."""

from pathlib import Path

from relay_cloud import checkout, installed_source
from relay_cloud.layout import home_directory
from relay_cloud.source import Source


def find(base: Path | None = None) -> Source:
    """The installed wheel's deploy files when relay runs from one, else the checkout around
    this file. Nothing is written until the source is made ready."""
    packed = installed_source.packed_data()
    if packed is not None:
        return installed_source.Installed(packed, base or home_directory())
    return checkout.find()
