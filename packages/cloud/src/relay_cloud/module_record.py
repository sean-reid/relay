"""What `module` settled on, kept so that running it again prints the same block and `finish`
knows where to look. It holds no secret.

It lives in the state bucket as settings/module.json, and in the private directory this command
keeps per account, region and prefix as module.json.
"""

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from relay_cloud import settings
from relay_cloud.errors import CloudError
from relay_cloud.layout import FILE_MODE

KEY = "settings/module.json"
LOCAL = "module.json"


@dataclass(frozen=True)
class Record:
    account: str
    region: str
    name_prefix: str
    owner_email: str
    month_limit_usd: str
    controller_principal_arn: str
    state_bucket: str
    release: str
    zone: str
    api_artifact: dict[str, str]
    broker_artifact: dict[str, str]
    created_by: str = settings.MARKER
    format: int = 1


def read(s3: Any, bucket: str, account: str) -> Record | None:
    found = settings.get_json(s3, bucket, KEY, account)
    if found is None:
        return None
    try:
        return Record(**found)
    except TypeError:
        raise CloudError(
            f"{KEY} in {bucket} is not something I wrote. I changed nothing. "
            "Look at it, and remove it if it is stale."
        ) from None


def write(s3: Any, record: Record, directory: Path) -> None:
    """In the bucket, and as a private file beside the rest of this run's files."""
    document = asdict(record)
    settings.put_json(s3, record.state_bucket, KEY, record.account, document)
    path = directory / LOCAL
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    path.chmod(FILE_MODE)
