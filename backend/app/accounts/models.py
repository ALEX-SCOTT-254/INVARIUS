"""Account domain model for INVARIUS."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4


class AccountStatus(StrEnum):
    """Lifecycle states of a user-facing account."""

    PENDING_VERIFICATION = "pending_verification"
    ACTIVE = "active"
    RESTRICTED = "restricted"
    SUSPENDED = "suspended"
    DEACTIVATED = "deactivated"


def _validate_timestamp(value: object, field_name: str) -> datetime:
    """Validate a timezone-aware timestamp and normalize it to UTC."""
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")

    try:
        return value.astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{field_name} cannot be represented in UTC") from exc


@dataclass(frozen=True, slots=True)
class Account:
    """Immutable account record linked to exactly one owning identity.

    This model validates account data. It does not authenticate an actor,
    grant authority, or independently authorize lifecycle transitions.
    """

    identity_id: UUID
    account_id: UUID = field(default_factory=uuid4)
    status: AccountStatus = AccountStatus.PENDING_VERIFICATION
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime | None = None
    version: int = 1
    provenance: str = "invarius"
    status_reason: str | None = None
    deactivated_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.identity_id, UUID):
            raise TypeError("identity_id must be a UUID")

        if not isinstance(self.account_id, UUID):
            raise TypeError("account_id must be a UUID")

        if not isinstance(self.status, AccountStatus):
            raise TypeError("status must be an AccountStatus")

        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise TypeError("version must be an integer")

        if self.version < 1:
            raise ValueError("version must be positive")

        if not isinstance(self.provenance, str) or not self.provenance.strip():
            raise ValueError("provenance must be a non-empty string")

        if len(self.provenance) > 128:
            raise ValueError("provenance must not exceed 128 characters")

        created_at = _validate_timestamp(self.created_at, "created_at")

        if self.updated_at is None:
            updated_at = created_at
        else:
            updated_at = _validate_timestamp(self.updated_at, "updated_at")

        if updated_at < created_at:
            raise ValueError("updated_at cannot precede created_at")

        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)

        if self.status_reason is not None:
            if not isinstance(self.status_reason, str):
                raise TypeError("status_reason must be a string or None")

            normalized_reason = self.status_reason.strip()

            if not normalized_reason:
                raise ValueError("status_reason must be a non-empty string when provided")

            if len(normalized_reason) > 512:
                raise ValueError("status_reason must not exceed 512 characters")

            object.__setattr__(self, "status_reason", normalized_reason)

        reason_required = {
            AccountStatus.RESTRICTED,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        }

        if self.status in reason_required and self.status_reason is None:
            raise ValueError(f"{self.status.value} accounts require a status_reason")

        if self.status in {
            AccountStatus.PENDING_VERIFICATION,
            AccountStatus.ACTIVE,
        }:
            if self.status_reason is not None:
                raise ValueError(f"{self.status.value} accounts cannot have a status_reason")

        if self.deactivated_at is not None:
            deactivated_at = _validate_timestamp(
                self.deactivated_at,
                "deactivated_at",
            )

            if self.status != AccountStatus.DEACTIVATED:
                raise ValueError("deactivated_at is only valid for deactivated accounts")

            if not created_at <= deactivated_at <= updated_at:
                raise ValueError("deactivated_at must be between created_at and updated_at")

            if deactivated_at != updated_at:
                raise ValueError("deactivated_at must match updated_at for deactivated accounts")

            object.__setattr__(self, "deactivated_at", deactivated_at)

        elif self.status == AccountStatus.DEACTIVATED:
            raise ValueError("deactivated accounts require deactivated_at")
