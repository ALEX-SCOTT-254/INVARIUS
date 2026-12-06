"""Credential persistence boundary."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from backend.app.security.credential_events import CredentialLifecycleEvent
from backend.app.security.credentials import Credential


class CredentialRepository(Protocol):
    """Persistence contract for credential records and lifecycle events."""

    def create(
        self,
        credential: Credential,
        *,
        correlation_id: str | None = None,
    ) -> Credential:
        """Persist a credential and its creation event atomically."""
        ...

    def get(self, credential_id: UUID) -> Credential | None:
        """Return the persisted credential, if present."""
        ...

    def revoke(
        self,
        credential_id: UUID,
        *,
        expected_version: int,
        at: datetime | None = None,
        correlation_id: str | None = None,
    ) -> Credential:
        """Atomically revoke a credential using optimistic concurrency."""
        ...

    def get_lifecycle_events(
        self,
        credential_id: UUID,
    ) -> tuple[CredentialLifecycleEvent, ...]:
        """Return lifecycle events in version order."""
        ...
