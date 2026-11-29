"""Authentication foundation for INVARIUS.

Authentication verifies an actor's identity. It does not grant permissions,
authorize resource access, or create/manage sessions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from backend.app.identity.models import (
    Identity,
    IdentityType,
    Principal,
    PrincipalType,
)
from backend.app.identity.repository import IdentityRepository


class AuthenticationStatus(StrEnum):
    AUTHENTICATED = "authenticated"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"
    INVALID_ASSERTION = "invalid_assertion"


class AuthenticationFailureCode(StrEnum):
    INVALID_CREDENTIALS = "invalid_credentials"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    IDENTITY_NOT_FOUND = "identity_not_found"
    IDENTITY_STORE_UNAVAILABLE = "identity_store_unavailable"
    IDENTITY_TYPE_MISMATCH = "identity_type_mismatch"
    INVALID_PROVIDER_ASSERTION = "invalid_provider_assertion"


class _IdentityStoreUnavailable(Exception):
    """Internal signal that the identity repository could not be queried."""


@dataclass(frozen=True, slots=True)
class AuthenticationRequest:
    """Provider-directed proof material.

    The proof is excluded from repr to reduce accidental disclosure.
    Concrete credential formats and lifecycle belong to M3.1.4.
    """

    provider: str
    proof: object = field(repr=False, compare=False)
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ValueError("provider must be a non-empty string")
        if len(self.provider) > 128:
            raise ValueError("provider must not exceed 128 characters")
        if self.correlation_id is not None:
            if not isinstance(self.correlation_id, str) or not self.correlation_id.strip():
                raise ValueError("correlation_id must be a non-empty string")
            if len(self.correlation_id) > 128:
                raise ValueError("correlation_id must not exceed 128 characters")


@dataclass(frozen=True, slots=True)
class AuthenticationAssertion:
    """Validated identity assertion returned by a trusted provider adapter."""

    principal_type: PrincipalType
    identity_id: UUID | None = None
    issuer: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.principal_type, PrincipalType):
            raise TypeError("principal_type must be a PrincipalType")
        if self.identity_id is not None and not isinstance(self.identity_id, UUID):
            raise TypeError("identity_id must be a UUID or None")
        if self.issuer is not None:
            if not isinstance(self.issuer, str) or not self.issuer.strip():
                raise ValueError("issuer must be a non-empty string")
            if len(self.issuer) > 256:
                raise ValueError("issuer must not exceed 256 characters")

        if (
            self.principal_type
            in {
                PrincipalType.HUMAN,
                PrincipalType.SERVICE,
                PrincipalType.API_CLIENT,
            }
            and self.identity_id is None
        ):
            raise ValueError("local principals require an identity_id")

        if self.principal_type == PrincipalType.FEDERATED:
            if self.issuer is None:
                raise ValueError("federated principals require an issuer")
            if self.identity_id is not None:
                raise ValueError("federated principals cannot reference a local identity")
        elif self.issuer is not None:
            raise ValueError("local principals cannot specify a federated issuer")

        if self.principal_type == PrincipalType.AGENT:
            raise ValueError("agent authentication is not supported by this boundary yet")


@dataclass(frozen=True, slots=True)
class AuthenticationResult:
    """Explicit, immutable outcome of an authentication attempt."""

    status: AuthenticationStatus
    principal: Principal | None = None
    failure_code: AuthenticationFailureCode | None = None
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, AuthenticationStatus):
            raise TypeError("status must be an AuthenticationStatus")

        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")
        object.__setattr__(self, "occurred_at", self.occurred_at.astimezone(UTC))

        if self.status == AuthenticationStatus.AUTHENTICATED:
            if not isinstance(self.principal, Principal) or self.failure_code is not None:
                raise ValueError("authenticated results require a principal and no failure code")
        elif self.principal is not None or not isinstance(
            self.failure_code, AuthenticationFailureCode
        ):
            raise ValueError("failed results require a failure code and no principal")

        if self.correlation_id is not None:
            if not isinstance(self.correlation_id, str) or not self.correlation_id.strip():
                raise ValueError("correlation_id must be a non-empty string")
            if len(self.correlation_id) > 128:
                raise ValueError("correlation_id must not exceed 128 characters")

    @property
    def authenticated(self) -> bool:
        return self.status == AuthenticationStatus.AUTHENTICATED


class AuthenticationProvider(Protocol):
    """Backend-controlled adapter for an authentication provider."""

    def authenticate(self, request: AuthenticationRequest) -> AuthenticationAssertion | None:
        """Return a validated assertion, or None for rejected proof."""
        ...


class AuthenticationService:
    """Fail-closed authentication coordinator.

    Provider adapters must validate provider-specific proof before returning
    an assertion. This service verifies local identity references and creates
    the Principal. It never makes authorization decisions.
    """

    def __init__(
        self,
        *,
        providers: dict[str, AuthenticationProvider],
        identities: IdentityRepository,
    ) -> None:
        if not isinstance(providers, dict) or not providers:
            raise ValueError("at least one authentication provider is required")

        for name, provider in providers.items():
            if not isinstance(name, str) or not name.strip() or len(name) > 128:
                raise ValueError(
                    "provider names must be non-empty strings of at most 128 characters"
                )
            if not callable(getattr(provider, "authenticate", None)):
                raise TypeError("each provider must implement callable authenticate(request)")

        if not callable(getattr(identities, "get", None)):
            raise TypeError("identities must provide callable get(identity_id)")

        self._providers = dict(providers)
        self._identities = identities

    def authenticate(self, request: AuthenticationRequest) -> AuthenticationResult:
        if not isinstance(request, AuthenticationRequest):
            raise TypeError("request must be an AuthenticationRequest")

        provider = self._providers.get(request.provider)
        if provider is None:
            return self._failure(
                AuthenticationStatus.REJECTED,
                AuthenticationFailureCode.INVALID_CREDENTIALS,
                request,
            )

        try:
            assertion = provider.authenticate(request)
        except Exception:
            return self._failure(
                AuthenticationStatus.UNAVAILABLE,
                AuthenticationFailureCode.PROVIDER_UNAVAILABLE,
                request,
            )

        if assertion is None:
            return self._failure(
                AuthenticationStatus.REJECTED,
                AuthenticationFailureCode.INVALID_CREDENTIALS,
                request,
            )

        if not isinstance(assertion, AuthenticationAssertion):
            return self._failure(
                AuthenticationStatus.INVALID_ASSERTION,
                AuthenticationFailureCode.INVALID_PROVIDER_ASSERTION,
                request,
            )

        if assertion.principal_type in {
            PrincipalType.HUMAN,
            PrincipalType.SERVICE,
            PrincipalType.API_CLIENT,
        }:
            try:
                identity = self._get_identity(assertion.identity_id)
            except _IdentityStoreUnavailable:
                return self._failure(
                    AuthenticationStatus.UNAVAILABLE,
                    AuthenticationFailureCode.IDENTITY_STORE_UNAVAILABLE,
                    request,
                )

            if identity is None:
                return self._failure(
                    AuthenticationStatus.REJECTED,
                    AuthenticationFailureCode.IDENTITY_NOT_FOUND,
                    request,
                )
            if not self._identity_type_matches(identity, assertion.principal_type):
                return self._failure(
                    AuthenticationStatus.REJECTED,
                    AuthenticationFailureCode.IDENTITY_TYPE_MISMATCH,
                    request,
                )

        principal = Principal(
            principal_id=uuid4(),
            principal_type=assertion.principal_type,
            identity_id=assertion.identity_id,
            issuer=assertion.issuer,
        )
        return AuthenticationResult(
            status=AuthenticationStatus.AUTHENTICATED,
            principal=principal,
            occurred_at=datetime.now(UTC),
            correlation_id=request.correlation_id,
        )

    def _get_identity(self, identity_id: UUID | None) -> Identity | None:
        if identity_id is None:
            return None
        try:
            identity = self._identities.get(identity_id)
            if identity is not None and (
                not isinstance(identity, Identity) or identity.identity_id != identity_id
            ):
                raise _IdentityStoreUnavailable
            return identity
        except Exception:
            # Preserve the distinction between absence and repository failure.
            raise _IdentityStoreUnavailable from None

    @staticmethod
    def _identity_type_matches(identity: Identity, principal_type: PrincipalType) -> bool:
        expected = {
            PrincipalType.HUMAN: IdentityType.HUMAN,
            PrincipalType.SERVICE: IdentityType.SERVICE,
            PrincipalType.API_CLIENT: IdentityType.API_CLIENT,
        }
        return identity.identity_type == expected[principal_type]

    @staticmethod
    def _failure(
        status: AuthenticationStatus,
        code: AuthenticationFailureCode,
        request: AuthenticationRequest,
    ) -> AuthenticationResult:
        return AuthenticationResult(
            status=status,
            failure_code=code,
            occurred_at=datetime.now(UTC),
            correlation_id=request.correlation_id,
        )
