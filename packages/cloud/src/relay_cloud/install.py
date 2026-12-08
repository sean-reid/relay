"""Reading an install: who the profile is, the state bucket, the settings and state in it, and
what the account holds under the names the install uses. Read-only, shared by `status` and
`down`."""

from dataclasses import dataclass

from relay_cloud import bucket, existing, identity, settings
from relay_cloud.aws import Connection
from relay_cloud.bucket import BucketState
from relay_cloud.identity import Identity
from relay_cloud.settings import Settings


@dataclass(frozen=True)
class Install:
    connection: Connection
    identity: Identity
    prefix: str
    bucket: BucketState
    location: str | None
    settings: Settings | None
    state: str | None
    removing: bool
    found: existing.Found

    @property
    def account(self) -> str:
        return self.identity.account

    @property
    def region(self) -> str:
        return self.connection.region


def read(connection: Connection, prefix: str) -> Install:
    who = identity.resolve(connection)
    s3 = connection.client("s3")
    name = bucket.name_for(who.account, connection.region, prefix)
    state = bucket.inspect(s3, name, who.account)
    found = existing.look(connection, prefix)
    if not state.exists:
        return Install(connection, who, prefix, state, None, None, None, False, found)
    return Install(
        connection,
        who,
        prefix,
        state,
        bucket.location(s3, name, who.account),
        settings.read(s3, name, who.account),
        settings.state_text(s3, name, who.account),
        settings.removal_started(s3, name, who.account),
        found,
    )
