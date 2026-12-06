"""Credential lifecycle event contracts."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID


class CredentialEventType(StrEnum):
    CREATED = "created"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class CredentialLifecycleEvent:
    event_id: UUID
    credential_id: UUID
    principal_id: UUID
    occurred_at: datetime
    event_type: CredentialEventType
    credential_version: int
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("event_id", "credential_id", "principal_id"):
            if not isinstance(getattr(self, name), UUID):
                raise ValueError(f"{name} must be a UUID.")

        if not isinstance(self.occurred_at, datetime):
            raise ValueError("occurred_at must be a datetime.")

        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware.")

        object.__setattr__(
            self,
            "occurred_at",
            self.occurred_at.astimezone(UTC),
        )

        if not isinstance(self.event_type, CredentialEventType):
            raise ValueError("event_type must be a CredentialEventType.")

        if (
            isinstance(self.credential_version, bool)
            or not isinstance(self.credential_version, int)
            or self.credential_version < 1
        ):
            raise ValueError("credential_version must be a positive integer.")

        if self.correlation_id is not None:
            if not isinstance(self.correlation_id, str) or not self.correlation_id.strip():
                raise ValueError("correlation_id must be a non-empty string.")
