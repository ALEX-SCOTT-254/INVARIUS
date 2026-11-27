"""Persistence contract for INVARIUS identities."""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from backend.app.identity.models import Identity


class IdentityRepository(Protocol):
    """Replaceable persistence boundary for identity records.

    Implementations must preserve identity immutability and enforce
    create-only semantics for identity creation.

    Persistence failures and duplicate identity creation must be
    reported explicitly. A successful create must mean the identity
    has been durably persisted according to the adapter's guarantees.
    """

    def create(self, identity: Identity) -> Identity:
        """Persist a new identity.

        Existing identities must never be silently overwritten.
        """
        ...

    def get(self, identity_id: UUID) -> Identity | None:
        """Retrieve an identity by its stable identifier.

        Return None only when the identity does not exist.
        """
        ...
