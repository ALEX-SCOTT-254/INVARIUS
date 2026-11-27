"""Persistence contract for INVARIUS accounts."""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from backend.app.accounts.events import AccountLifecycleEvent
from backend.app.accounts.models import Account


class AccountRepository(Protocol):
    """Transactional persistence boundary for account records.

    Implementations must enforce identity ownership uniqueness,
    referential integrity, optimistic concurrency, and atomic
    lifecycle-event persistence.

    These guarantees belong to the persistence implementation.
    This interface does not authenticate principals or authorize
    account operations.
    """

    def create(self, account: Account) -> Account:
        """Persist a new account atomically.

        The implementation must verify that the owning identity is
        eligible and that no account already exists for that identity.

        Account creation must not silently overwrite existing records.
        """
        ...

    def get(self, account_id: UUID) -> Account | None:
        """Retrieve an account by its stable identifier."""
        ...

    def get_by_identity(self, identity_id: UUID) -> Account | None:
        """Retrieve the account owned by an identity, if one exists."""
        ...

    def transition(
        self,
        account: Account,
        event: AccountLifecycleEvent,
        *,
        expected_version: int,
    ) -> Account:
        """Persist an account transition and its event atomically.

        The implementation must:

        - Verify that the stored account matches the expected version.
        - Reject stale or conflicting updates.
        - Verify event/account consistency.
        - Commit the account mutation and lifecycle event together.
        - Ensure a failed event write cannot leave the account changed.

        A successful return means both records were durably committed
        according to the implementation's transaction guarantees.
        """
        ...

    def get_lifecycle_events(
        self,
        account_id: UUID,
    ) -> tuple[AccountLifecycleEvent, ...]:
        """Retrieve lifecycle events for an account in stable order."""
        ...
