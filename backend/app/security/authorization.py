"""Central authorization contracts for INVARIUS.

Authorization is separate from authentication. A Principal identifies an actor;
it does not, by itself, establish permission to perform an action.

AuthorizationContext must be assembled by trusted backend code from verified
authentication, account, session, and membership state. Never construct it
from client-supplied roles, permissions, tenant IDs, or security attributes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Mapping
from uuid import UUID

from ..identity.models import Principal

AUTHORIZATION_POLICY_VERSION = "1"


class AuthorizationEffect(StrEnum):
    """Final effect of an authorization evaluation."""

    ALLOW = "allow"
    DENY = "deny"


class AuthorizationReason(StrEnum):
    """Stable machine-readable authorization outcomes."""

    ALLOWED = "allowed"
    UNAUTHENTICATED = "unauthenticated"
    INVALID_CONTEXT = "invalid_context"
    ACCOUNT_INACTIVE = "account_inactive"
    SESSION_INVALID = "session_invalid"
    TENANT_CONTEXT_REQUIRED = "tenant_context_required"
    TENANT_MEMBERSHIP_REQUIRED = "tenant_membership_required"
    TENANT_MISMATCH = "tenant_mismatch"
    ROLE_NOT_PERMITTED = "role_not_permitted"
    ATTRIBUTE_MISSING = "attribute_missing"
    ATTRIBUTE_MISMATCH = "attribute_mismatch"
    ACTION_NOT_PERMITTED = "action_not_permitted"
    POLICY_UNAVAILABLE = "policy_unavailable"


def _validate_optional_uuid(name: str, value: UUID | None) -> None:
    """Validate an optional UUID contract field."""

    if value is not None and not isinstance(value, UUID):
        raise TypeError(f"{name} must be a UUID or None")


@dataclass(frozen=True, slots=True)
class AuthorizationContext:
    """Trusted backend security state for one authorization evaluation.

    This is an internal application contract, not a client request model.
    Its values must come from trusted authentication, session, account, and
    membership services. A Principal alone is not proof of authentication.
    """

    principal: Principal
    authenticated: bool
    account_active: bool
    session_valid: bool
    tenant_id: UUID | None = None
    membership_id: UUID | None = None
    roles: frozenset[str] = field(default_factory=frozenset)
    attributes: Mapping[str, str | bool | int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.principal, Principal):
            raise TypeError("principal must be a Principal")

        for name, value in (
            ("authenticated", self.authenticated),
            ("account_active", self.account_active),
            ("session_valid", self.session_valid),
        ):
            if type(value) is not bool:
                raise TypeError(f"{name} must be a boolean")

        _validate_optional_uuid("tenant_id", self.tenant_id)
        _validate_optional_uuid("membership_id", self.membership_id)

        if not isinstance(self.roles, (set, frozenset)):
            raise TypeError("roles must be a set or frozenset of role names")

        roles = frozenset(self.roles)

        if any(not isinstance(role, str) or not role.strip() for role in roles):
            raise ValueError("roles must contain non-empty strings")

        if not isinstance(self.attributes, Mapping):
            raise TypeError("attributes must be a mapping")

        attributes = dict(self.attributes)

        if any(not isinstance(name, str) or not name.strip() for name in attributes):
            raise ValueError("attribute names must be non-empty strings")

        if any(type(value) not in (str, bool, int) for value in attributes.values()):
            raise TypeError("attribute values must be strings, booleans, or integers")

        object.__setattr__(self, "roles", roles)
        object.__setattr__(
            self,
            "attributes",
            MappingProxyType(attributes),
        )


@dataclass(frozen=True, slots=True)
class AuthorizationRequest:
    """An action against a specific resource under trusted security context."""

    context: AuthorizationContext
    action: str
    resource_type: str
    resource_id: str
    tenant_id: UUID | None = None
    correlation_id: UUID | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.context, AuthorizationContext):
            raise TypeError("context must be an AuthorizationContext")

        for name, value in (
            ("action", self.action),
            ("resource_type", self.resource_type),
            ("resource_id", self.resource_id),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")

            if not value.strip():
                raise ValueError(f"{name} must not be empty")

        _validate_optional_uuid("tenant_id", self.tenant_id)
        _validate_optional_uuid("correlation_id", self.correlation_id)


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    """Immutable, explainable result of an authorization evaluation."""

    effect: AuthorizationEffect
    reason: AuthorizationReason
    policy_version: str
    decided_at: datetime
    correlation_id: UUID | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.effect, AuthorizationEffect):
            raise TypeError("effect must be an AuthorizationEffect")

        if not isinstance(self.reason, AuthorizationReason):
            raise TypeError("reason must be an AuthorizationReason")

        if not isinstance(self.policy_version, str):
            raise TypeError("policy_version must be a string")

        if not self.policy_version.strip():
            raise ValueError("policy_version must not be empty")

        if not isinstance(self.decided_at, datetime):
            raise TypeError("decided_at must be a datetime")

        if self.decided_at.tzinfo is None or self.decided_at.utcoffset() is None:
            raise ValueError("decided_at must be timezone-aware")

        _validate_optional_uuid("correlation_id", self.correlation_id)

        if self.effect is AuthorizationEffect.ALLOW:
            if self.reason is not AuthorizationReason.ALLOWED:
                raise ValueError("ALLOW decisions require the ALLOWED reason")
        elif self.reason is AuthorizationReason.ALLOWED:
            raise ValueError("DENY decisions cannot use the ALLOWED reason")

    @property
    def allowed(self) -> bool:
        """Whether the requested action was authorized."""

        return self.effect is AuthorizationEffect.ALLOW


def allow(
    correlation_id: UUID | None = None,
) -> AuthorizationDecision:
    """Create an explicit allow decision."""

    return AuthorizationDecision(
        effect=AuthorizationEffect.ALLOW,
        reason=AuthorizationReason.ALLOWED,
        policy_version=AUTHORIZATION_POLICY_VERSION,
        decided_at=datetime.now(UTC),
        correlation_id=correlation_id,
    )


def deny(
    reason: AuthorizationReason,
    correlation_id: UUID | None = None,
) -> AuthorizationDecision:
    """Create an explicit deny decision."""

    if not isinstance(reason, AuthorizationReason):
        raise TypeError("reason must be an AuthorizationReason")

    if reason is AuthorizationReason.ALLOWED:
        raise ValueError("A denial cannot use the ALLOWED reason")

    return AuthorizationDecision(
        effect=AuthorizationEffect.DENY,
        reason=reason,
        policy_version=AUTHORIZATION_POLICY_VERSION,
        decided_at=datetime.now(UTC),
        correlation_id=correlation_id,
    )
