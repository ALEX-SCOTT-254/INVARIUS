from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from backend.app.identity.models import Principal, PrincipalType
from backend.app.security.authorization import (
    AUTHORIZATION_POLICY_VERSION,
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationEffect,
    AuthorizationReason,
    AuthorizationRequest,
    allow,
    deny,
)


def make_principal() -> Principal:
    return Principal(
        principal_id=uuid4(),
        principal_type=PrincipalType.HUMAN,
        identity_id=uuid4(),
    )


def make_context(
    *,
    tenant_id=None,
    membership_id=None,
    roles=frozenset(),
    attributes=None,
) -> AuthorizationContext:
    return AuthorizationContext(
        principal=make_principal(),
        authenticated=True,
        account_active=True,
        session_valid=True,
        tenant_id=tenant_id,
        membership_id=membership_id,
        roles=roles,
        attributes=attributes if attributes is not None else {},
    )


def test_allow_creates_explicit_allow_decision() -> None:
    correlation_id = uuid4()

    decision = allow(correlation_id)

    assert decision.effect is AuthorizationEffect.ALLOW
    assert decision.reason is AuthorizationReason.ALLOWED
    assert decision.policy_version == AUTHORIZATION_POLICY_VERSION
    assert decision.allowed is True
    assert decision.correlation_id == correlation_id
    assert decision.decided_at.tzinfo is not None


def test_deny_creates_explicit_deny_decision() -> None:
    correlation_id = uuid4()

    decision = deny(
        AuthorizationReason.UNAUTHENTICATED,
        correlation_id,
    )

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.UNAUTHENTICATED
    assert decision.policy_version == AUTHORIZATION_POLICY_VERSION
    assert decision.allowed is False
    assert decision.correlation_id == correlation_id
    assert decision.decided_at.tzinfo is not None


def test_deny_rejects_allowed_reason() -> None:
    with pytest.raises(ValueError, match="cannot use the ALLOWED reason"):
        deny(AuthorizationReason.ALLOWED)


def test_deny_rejects_invalid_reason_type() -> None:
    with pytest.raises((TypeError, ValueError)):
        deny("UNAUTHENTICATED")  # type: ignore[arg-type]


def test_allow_decision_rejects_non_allowed_reason() -> None:
    with pytest.raises(ValueError, match="require the ALLOWED reason"):
        AuthorizationDecision(
            effect=AuthorizationEffect.ALLOW,
            reason=AuthorizationReason.UNAUTHENTICATED,
            policy_version=AUTHORIZATION_POLICY_VERSION,
            decided_at=datetime.now(UTC),
        )


def test_deny_decision_rejects_allowed_reason() -> None:
    with pytest.raises(ValueError, match="cannot use the ALLOWED reason"):
        AuthorizationDecision(
            effect=AuthorizationEffect.DENY,
            reason=AuthorizationReason.ALLOWED,
            policy_version=AUTHORIZATION_POLICY_VERSION,
            decided_at=datetime.now(UTC),
        )


def test_decision_rejects_invalid_effect_type() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationDecision(
            effect="ALLOW",  # type: ignore[arg-type]
            reason=AuthorizationReason.ALLOWED,
            policy_version=AUTHORIZATION_POLICY_VERSION,
            decided_at=datetime.now(UTC),
        )


def test_decision_rejects_invalid_reason_type() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationDecision(
            effect=AuthorizationEffect.DENY,
            reason="UNAUTHENTICATED",  # type: ignore[arg-type]
            policy_version=AUTHORIZATION_POLICY_VERSION,
            decided_at=datetime.now(UTC),
        )


def test_decision_rejects_empty_policy_version() -> None:
    with pytest.raises(ValueError, match="policy_version must not be empty"):
        AuthorizationDecision(
            effect=AuthorizationEffect.DENY,
            reason=AuthorizationReason.INVALID_CONTEXT,
            policy_version=" ",
            decided_at=datetime.now(UTC),
        )


def test_decision_rejects_non_string_policy_version() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationDecision(
            effect=AuthorizationEffect.DENY,
            reason=AuthorizationReason.INVALID_CONTEXT,
            policy_version=123,  # type: ignore[arg-type]
            decided_at=datetime.now(UTC),
        )


def test_decision_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        AuthorizationDecision(
            effect=AuthorizationEffect.DENY,
            reason=AuthorizationReason.INVALID_CONTEXT,
            policy_version=AUTHORIZATION_POLICY_VERSION,
            decided_at=datetime(2026, 1, 1),
        )


def test_decision_rejects_non_datetime_timestamp() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationDecision(
            effect=AuthorizationEffect.DENY,
            reason=AuthorizationReason.INVALID_CONTEXT,
            policy_version=AUTHORIZATION_POLICY_VERSION,
            decided_at="2026-01-01",  # type: ignore[arg-type]
        )


def test_decision_rejects_invalid_correlation_id() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationDecision(
            effect=AuthorizationEffect.DENY,
            reason=AuthorizationReason.INVALID_CONTEXT,
            policy_version=AUTHORIZATION_POLICY_VERSION,
            decided_at=datetime.now(UTC),
            correlation_id="not-a-uuid",  # type: ignore[arg-type]
        )


def test_decision_is_immutable() -> None:
    decision = allow()

    with pytest.raises(FrozenInstanceError):
        decision.effect = AuthorizationEffect.DENY  # type: ignore[misc]


def test_context_copies_roles_and_attributes() -> None:
    original_roles = {"developer", "reviewer"}
    original_attributes = {"verified": True, "risk_level": 2}

    context = make_context(
        roles=original_roles,
        attributes=original_attributes,
    )

    original_roles.add("platform_admin")
    original_attributes["verified"] = False

    assert context.roles == frozenset({"developer", "reviewer"})
    assert context.attributes["verified"] is True
    assert context.attributes["risk_level"] == 2


def test_context_attributes_are_read_only() -> None:
    context = make_context(attributes={"verified": True})

    with pytest.raises(TypeError):
        context.attributes["verified"] = False  # type: ignore[index]


def test_context_is_immutable() -> None:
    context = make_context()

    with pytest.raises(FrozenInstanceError):
        context.authenticated = False  # type: ignore[misc]


def test_context_rejects_invalid_principal() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationContext(
            principal="not-a-principal",  # type: ignore[arg-type]
            authenticated=True,
            account_active=True,
            session_valid=True,
        )


@pytest.mark.parametrize(
    "field",
    ["authenticated", "account_active", "session_valid"],
)
@pytest.mark.parametrize("value", [1, "true", None])
def test_context_rejects_non_boolean_security_flags(
    field: str,
    value: object,
) -> None:
    values = {
        "principal": make_principal(),
        "authenticated": True,
        "account_active": True,
        "session_valid": True,
    }
    values[field] = value

    with pytest.raises((TypeError, ValueError)):
        AuthorizationContext(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("field", ["tenant_id", "membership_id"])
def test_context_rejects_invalid_optional_uuid_fields(field: str) -> None:
    values = {
        "principal": make_principal(),
        "authenticated": True,
        "account_active": True,
        "session_valid": True,
        field: "not-a-uuid",
    }

    with pytest.raises((TypeError, ValueError)):
        AuthorizationContext(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("roles", ["developer", ["developer"], {" "}, {1}])
def test_context_rejects_malformed_roles(roles: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        make_context(roles=roles)


@pytest.mark.parametrize(
    "attributes",
    [
        [],
        {"": "value"},
        {1: "value"},
        {"verified": None},
        {"verified": []},
    ],
)
def test_context_rejects_malformed_attributes(attributes: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        make_context(attributes=attributes)


def test_context_rejects_boolean_integer_attribute_confusion() -> None:
    context = make_context(attributes={"assurance_level": True})

    assert context.attributes["assurance_level"] is True
    assert type(context.attributes["assurance_level"]) is bool


def test_authorization_request_accepts_valid_values() -> None:
    tenant_id = uuid4()
    correlation_id = uuid4()
    context = make_context(tenant_id=tenant_id)

    request = AuthorizationRequest(
        context=context,
        action="project.read",
        resource_type="project",
        resource_id="project-123",
        tenant_id=tenant_id,
        correlation_id=correlation_id,
    )

    assert request.context is context
    assert request.action == "project.read"
    assert request.resource_type == "project"
    assert request.resource_id == "project-123"
    assert request.tenant_id == tenant_id
    assert request.correlation_id == correlation_id


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("action", ""),
        ("action", " "),
        ("resource_type", ""),
        ("resource_type", " "),
        ("resource_id", ""),
        ("resource_id", " "),
    ],
)
def test_authorization_request_rejects_empty_required_values(
    field: str,
    value: str,
) -> None:
    context = make_context()
    values = {
        "context": context,
        "action": "project.read",
        "resource_type": "project",
        "resource_id": "project-123",
    }
    values[field] = value

    with pytest.raises(ValueError, match=f"{field} must not be empty"):
        AuthorizationRequest(**values)  # type: ignore[arg-type]


def test_authorization_request_rejects_invalid_context() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationRequest(
            context="not-a-context",  # type: ignore[arg-type]
            action="project.read",
            resource_type="project",
            resource_id="project-123",
        )


@pytest.mark.parametrize("field", ["tenant_id", "correlation_id"])
def test_authorization_request_rejects_invalid_uuid_fields(field: str) -> None:
    values = {
        "context": make_context(),
        "action": "project.read",
        "resource_type": "project",
        "resource_id": "project-123",
        field: "not-a-uuid",
    }

    with pytest.raises((TypeError, ValueError)):
        AuthorizationRequest(**values)  # type: ignore[arg-type]
