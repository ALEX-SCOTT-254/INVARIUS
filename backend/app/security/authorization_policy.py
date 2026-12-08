"""Deterministic RBAC and ABAC authorization policy evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Mapping

from .authorization import (
    AuthorizationDecision,
    AuthorizationEffect,
    AuthorizationReason,
    AuthorizationRequest,
)


@dataclass(frozen=True, slots=True)
class AuthorizationRule:
    """Explicit permissions and contextual requirements for one action."""

    allowed_roles: frozenset[str]
    tenant_scoped: bool = False
    required_attributes: Mapping[str, str | bool | int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.allowed_roles, (set, frozenset)):
            raise TypeError("allowed_roles must be a set or frozenset")

        roles = frozenset(self.allowed_roles)

        if not roles or any(not isinstance(role, str) or not role.strip() for role in roles):
            raise ValueError("allowed_roles must contain non-empty role names")

        if type(self.tenant_scoped) is not bool:
            raise TypeError("tenant_scoped must be a boolean")

        if not isinstance(self.required_attributes, Mapping):
            raise TypeError("required_attributes must be a mapping")

        attributes = dict(self.required_attributes)

        if any(not isinstance(name, str) or not name.strip() for name in attributes):
            raise ValueError("attribute names must be non-empty strings")

        if any(type(value) not in (str, bool, int) for value in attributes.values()):
            raise TypeError("attribute values must be strings, booleans, or integers")

        object.__setattr__(self, "allowed_roles", roles)
        object.__setattr__(
            self,
            "required_attributes",
            MappingProxyType(attributes),
        )


@dataclass(frozen=True, slots=True)
class AuthorizationPolicy:
    """Versioned, immutable collection of explicit action rules."""

    rules: Mapping[str, AuthorizationRule]
    version: str = "1"

    def __post_init__(self) -> None:
        if not isinstance(self.rules, Mapping):
            raise TypeError("rules must be a mapping")

        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("policy version must not be empty")

        rules = dict(self.rules)

        if any(not isinstance(action, str) or not action.strip() for action in rules):
            raise ValueError("policy action names must be non-empty strings")

        if any(not isinstance(rule, AuthorizationRule) for rule in rules.values()):
            raise TypeError("every policy rule must be an AuthorizationRule")

        object.__setattr__(
            self,
            "rules",
            MappingProxyType(rules),
        )


class AuthorizationEvaluator:
    """Evaluate authorization requests using explicit RBAC and ABAC rules."""

    def __init__(self, policy: AuthorizationPolicy) -> None:
        if not isinstance(policy, AuthorizationPolicy):
            raise TypeError("policy must be an AuthorizationPolicy")

        self._policy = policy

    def evaluate(
        self,
        request: AuthorizationRequest,
    ) -> AuthorizationDecision:
        """Return an explicit allow or deny decision."""

        if not isinstance(request, AuthorizationRequest):
            raise TypeError("request must be an AuthorizationRequest")

        context = request.context
        correlation_id = request.correlation_id

        # Authentication is necessary but does not grant permission.
        if not context.authenticated:
            return self._deny(
                AuthorizationReason.UNAUTHENTICATED,
                correlation_id,
            )

        if not context.account_active:
            return self._deny(
                AuthorizationReason.ACCOUNT_INACTIVE,
                correlation_id,
            )

        if not context.session_valid:
            return self._deny(
                AuthorizationReason.SESSION_INVALID,
                correlation_id,
            )

        # No matching rule means the action has not been authorized.
        rule = self._policy.rules.get(request.action)

        if rule is None:
            return self._deny(
                AuthorizationReason.ACTION_NOT_PERMITTED,
                correlation_id,
            )

        # The requested tenant identifies the scope; it does not establish
        # membership or grant authority over that tenant.
        if rule.tenant_scoped:
            if request.tenant_id is None:
                return self._deny(
                    AuthorizationReason.TENANT_CONTEXT_REQUIRED,
                    correlation_id,
                )

            if context.tenant_id is None or context.membership_id is None:
                return self._deny(
                    AuthorizationReason.TENANT_MEMBERSHIP_REQUIRED,
                    correlation_id,
                )

            if request.tenant_id != context.tenant_id:
                return self._deny(
                    AuthorizationReason.TENANT_MISMATCH,
                    correlation_id,
                )

        # RBAC: at least one explicitly permitted role is required.
        if not context.roles.intersection(rule.allowed_roles):
            return self._deny(
                AuthorizationReason.ROLE_NOT_PERMITTED,
                correlation_id,
            )

        # ABAC: every required attribute must be present and match both
        # the expected value and its exact type.
        for name, expected_value in rule.required_attributes.items():
            if name not in context.attributes:
                return self._deny(
                    AuthorizationReason.ATTRIBUTE_MISSING,
                    correlation_id,
                )

            actual_value = context.attributes[name]

            if type(actual_value) is not type(expected_value) or actual_value != expected_value:
                return self._deny(
                    AuthorizationReason.ATTRIBUTE_MISMATCH,
                    correlation_id,
                )

        return AuthorizationDecision(
            effect=AuthorizationEffect.ALLOW,
            reason=AuthorizationReason.ALLOWED,
            policy_version=self._policy.version,
            decided_at=datetime.now(UTC),
            correlation_id=correlation_id,
        )

    def _deny(
        self,
        reason: AuthorizationReason,
        correlation_id,
    ) -> AuthorizationDecision:
        """Create a versioned denial decision."""

        return AuthorizationDecision(
            effect=AuthorizationEffect.DENY,
            reason=reason,
            policy_version=self._policy.version,
            decided_at=datetime.now(UTC),
            correlation_id=correlation_id,
        )
