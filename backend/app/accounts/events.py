"""Immutable account lifecycle event model."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from backend.app.accounts.models import AccountStatus


@dataclass(frozen=True, slots=True)
class AccountLifecycleEvent:
    """Record a committed account lifecycle transition.

    This model represents event data only. It does not authenticate the
    initiating principal, authorize the transition, or persist the event.
    """

    event_id: UUID
    occurred_at: datetime
    account_id: UUID
    identity_id: UUID
    initiating_principal_id: UUID
    previous_status: AccountStatus
    new_status: AccountStatus
    reason: str | None
    account_version: int

    def __post_init__(self) -> None:
        """Validate event structure and normalize its timestamp."""
        for field_name in (
            "event_id",
            "account_id",
            "identity_id",
            "initiating_principal_id",
        ):
            value = getattr(self, field_name)
            if not isinstance(value, UUID):
                raise TypeError(f"{field_name} must be a UUID")

        if not isinstance(self.occurred_at, datetime):
            raise TypeError("occurred_at must be a datetime")

        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")

        object.__setattr__(
            self,
            "occurred_at",
            self.occurred_at.astimezone(UTC),
        )

        if not isinstance(self.previous_status, AccountStatus):
            raise TypeError("previous_status must be an AccountStatus")

        if not isinstance(self.new_status, AccountStatus):
            raise TypeError("new_status must be an AccountStatus")

        if self.previous_status == self.new_status:
            raise ValueError("lifecycle events must represent a state change")

        if self.reason is not None:
            if not isinstance(self.reason, str):
                raise TypeError("reason must be a string or None")

            normalized_reason = self.reason.strip()

            if not normalized_reason:
                raise ValueError("reason must not be empty when provided")

            if len(normalized_reason) > 512:
                raise ValueError("reason must not exceed 512 characters")

            object.__setattr__(self, "reason", normalized_reason)

        if (
            self.new_status
            in {
                AccountStatus.RESTRICTED,
                AccountStatus.SUSPENDED,
                AccountStatus.DEACTIVATED,
            }
            and self.reason is None
        ):
            raise ValueError("restricted, suspended, and deactivated transitions require a reason")

        if (
            isinstance(self.account_version, bool)
            or not isinstance(self.account_version, int)
            or self.account_version < 1
        ):
            raise ValueError("account_version must be a positive integer")
