"""Secure credential models and lifecycle primitives for INVARIUS."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4


class CredentialStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _normalize_timestamp(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Credential:
    """Persistable credential metadata; never contains the raw secret."""

    credential_id: UUID
    principal_id: UUID
    secret_digest: bytes = field(repr=False)
    created_at: datetime = field(default_factory=_utc_now)
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    status: CredentialStatus = CredentialStatus.ACTIVE
    version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.credential_id, UUID):
            raise TypeError("credential_id must be a UUID")
        if not isinstance(self.principal_id, UUID):
            raise TypeError("principal_id must be a UUID")
        if not isinstance(self.secret_digest, bytes) or len(self.secret_digest) != 32:
            raise ValueError("secret_digest must be a SHA-256 digest")

        created_at = _normalize_timestamp(self.created_at, "created_at")
        object.__setattr__(self, "created_at", created_at)

        if self.expires_at is not None:
            expires_at = _normalize_timestamp(self.expires_at, "expires_at")
            if expires_at <= created_at:
                raise ValueError("expires_at must be later than created_at")
            object.__setattr__(self, "expires_at", expires_at)

        if self.revoked_at is not None:
            revoked_at = _normalize_timestamp(self.revoked_at, "revoked_at")
            if revoked_at < created_at:
                raise ValueError("revoked_at cannot precede created_at")
            object.__setattr__(self, "revoked_at", revoked_at)

        if not isinstance(self.status, CredentialStatus):
            raise TypeError("status must be a CredentialStatus")

        if self.status == CredentialStatus.REVOKED and self.revoked_at is None:
            raise ValueError("revoked credentials require revoked_at")
        if self.status == CredentialStatus.ACTIVE and self.revoked_at is not None:
            raise ValueError("active credentials cannot have revoked_at")

        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise TypeError("version must be an integer")
        if self.version < 1:
            raise ValueError("version must be positive")

    def is_valid(self, *, at: datetime | None = None) -> bool:
        """Return whether this credential is active and unexpired."""
        moment = _normalize_timestamp(at or _utc_now(), "at")
        return (
            self.status == CredentialStatus.ACTIVE
            and self.revoked_at is None
            and (self.expires_at is None or moment < self.expires_at)
        )


@dataclass(frozen=True, slots=True)
class IssuedCredential:
    """One-time delivery of a newly generated credential secret."""

    credential: Credential
    secret: str = field(repr=False, compare=False)


class CredentialService:
    """Create, verify and revoke credential records.

    Persistence is deliberately delegated to the repository boundary.
    """

    @staticmethod
    def issue(
        principal_id: UUID,
        *,
        expires_at: datetime | None = None,
        now: datetime | None = None,
    ) -> IssuedCredential:
        if not isinstance(principal_id, UUID):
            raise TypeError("principal_id must be a UUID")

        created_at = _normalize_timestamp(now or _utc_now(), "now")
        normalized_expiry = (
            _normalize_timestamp(expires_at, "expires_at") if expires_at is not None else None
        )
        if normalized_expiry is not None and normalized_expiry <= created_at:
            raise ValueError("expires_at must be later than now")

        secret = secrets.token_urlsafe(32)
        digest = hashlib.sha256(secret.encode("utf-8")).digest()

        credential = Credential(
            credential_id=uuid4(),
            principal_id=principal_id,
            secret_digest=digest,
            created_at=created_at,
            expires_at=normalized_expiry,
        )
        return IssuedCredential(credential=credential, secret=secret)

    @staticmethod
    def verify(
        credential: Credential,
        secret: str,
        *,
        at: datetime | None = None,
    ) -> bool:
        if not isinstance(credential, Credential) or not isinstance(secret, str):
            return False
        if not credential.is_valid(at=at):
            return False

        candidate = hashlib.sha256(secret.encode("utf-8")).digest()
        return hmac.compare_digest(credential.secret_digest, candidate)

    @staticmethod
    def revoke(
        credential: Credential,
        *,
        at: datetime | None = None,
    ) -> Credential:
        if not isinstance(credential, Credential):
            raise TypeError("credential must be a Credential")

        if credential.status == CredentialStatus.REVOKED:
            return credential

        revoked_at = _normalize_timestamp(at or _utc_now(), "at")
        if revoked_at < credential.created_at:
            raise ValueError("revocation time cannot precede credential creation")

        return Credential(
            credential_id=credential.credential_id,
            principal_id=credential.principal_id,
            secret_digest=credential.secret_digest,
            created_at=credential.created_at,
            expires_at=credential.expires_at,
            revoked_at=revoked_at,
            status=CredentialStatus.REVOKED,
            version=credential.version + 1,
        )
