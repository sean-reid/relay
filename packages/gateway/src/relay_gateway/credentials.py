"""Short-lived credentials, each good for one attempt. Only hashes are kept."""

import hashlib
import secrets
import threading
from datetime import datetime

from relay_domain.events import require_utc
from relay_gateway.admission import AttemptBinding


def credential_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class CredentialStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bindings: dict[str, tuple[AttemptBinding, datetime]] = {}

    def issue(self, binding: AttemptBinding, expires_at: datetime, *, now: datetime) -> str:
        """Mint a bearer token for one attempt. The token itself is never stored."""
        now = require_utc(now)
        token = "relay-" + secrets.token_urlsafe(32)
        with self._lock:
            self._bindings = {
                digest: entry for digest, entry in self._bindings.items() if entry[1] > now
            } | {credential_hash(token): (binding, require_utc(expires_at))}
        return token

    def resolve(self, token: str, now: datetime) -> AttemptBinding | None:
        if not token.strip():
            return None
        with self._lock:
            found = self._bindings.get(credential_hash(token))
        if found is None or require_utc(now) >= found[1]:
            return None
        return found[0]

    def revoke(self, attempt_scope: str) -> None:
        with self._lock:
            self._bindings = {
                digest: entry
                for digest, entry in self._bindings.items()
                if entry[0].attempt_scope != attempt_scope
            }
