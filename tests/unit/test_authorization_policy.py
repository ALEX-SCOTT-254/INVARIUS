from __future__ import annotations

from uuid import uuid4

import pytest

from backend.app.identity.models import Principal, PrincipalType
from backend.app.security.authorization import (
    AuthorizationContext,
    AuthorizationEffect,
    AuthorizationReason,
    AuthorizationRequest,
)
from backend.app.security.authorization_policy import (
    AuthorizationEvaluator,
    AuthorizationPolicy,
    AuthorizationRule,
)


def make_context(
    *,
    authenticated: bool = True,
    account_active: bool = True,
    session_valid: bool = True,
    tenant_id=None,
    membership_id=None,
    roles: frozenset[str] = frozenset({"developer"}),
    attributes: dict | None = None,
) -> AuthorizationContext:
    principal = Principal(
        principal_id=uuid4(),
        principal_type=PrincipalType.HUMAN,
        identity_id=uuid4(),
    )

    return AuthorizationContext(
        principal=principal,
        authenticated=authenticated,
        account_active=account_active,
        session_valid=session_valid,
        tenant_id=tenant_id,
        membership_id=membership_id,
        roles=roles,
        attributes=attributes or {},
    )


def make_request(
    context: AuthorizationContext,
    *,
    action: str = "project.read",
    tenant_id=None,
) -> AuthorizationRequest:
    return AuthorizationRequest(
        context=context,
        action=action,
        resource_type="project",
        resource_id="project-123",
        tenant_id=tenant_id,
        correlation_id=uuid4(),
    )


def make_evaluator(
    rule: AuthorizationRule | None = None,
    *,
    version: str = "test-policy-v1",
) -> AuthorizationEvaluator:
    if rule is None:
        rule = AuthorizationRule(allowed_roles=frozenset({"developer"}))

    policy = AuthorizationPolicy(
        rules={"project.read": rule},
        version=version,
    )
    return AuthorizationEvaluator(policy)


def test_allows_request_when_role_and_context_match() -> None:
    context = make_context()
    request = make_request(context)
    evaluator = make_evaluator(version="policy-v7")

    decision = evaluator.evaluate(request)

    assert decision.effect is AuthorizationEffect.ALLOW
    assert decision.reason is AuthorizationReason.ALLOWED
    assert decision.policy_version == "policy-v7"
    assert decision.correlation_id == request.correlation_id
    assert decision.allowed is True


def test_denies_unauthenticated_context() -> None:
    context = make_context(authenticated=False)

    decision = make_evaluator().evaluate(make_request(context))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.UNAUTHENTICATED


def test_denies_inactive_account() -> None:
    context = make_context(account_active=False)

    decision = make_evaluator().evaluate(make_request(context))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.ACCOUNT_INACTIVE


def test_denies_invalid_session() -> None:
    context = make_context(session_valid=False)

    decision = make_evaluator().evaluate(make_request(context))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.SESSION_INVALID


def test_denies_unknown_action() -> None:
    context = make_context()
    request = make_request(context, action="project.delete")

    decision = make_evaluator().evaluate(request)

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.ACTION_NOT_PERMITTED


def test_denies_when_role_is_not_permitted() -> None:
    context = make_context(roles=frozenset({"viewer"}))
    evaluator = make_evaluator(AuthorizationRule(allowed_roles=frozenset({"administrator"})))

    decision = evaluator.evaluate(make_request(context))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.ROLE_NOT_PERMITTED


def test_allows_when_one_of_multiple_permitted_roles_matches() -> None:
    context = make_context(roles=frozenset({"developer"}))
    evaluator = make_evaluator(
        AuthorizationRule(allowed_roles=frozenset({"administrator", "developer"}))
    )

    decision = evaluator.evaluate(make_request(context))

    assert decision.allowed is True


def test_denies_tenant_scoped_action_without_request_tenant() -> None:
    tenant_id = uuid4()
    context = make_context(
        tenant_id=tenant_id,
        membership_id=uuid4(),
    )
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            tenant_scoped=True,
        )
    )

    decision = evaluator.evaluate(make_request(context))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.TENANT_CONTEXT_REQUIRED


@pytest.mark.parametrize(
    ("tenant_id", "membership_id"),
    [
        (None, uuid4()),
        (uuid4(), None),
        (None, None),
    ],
)
def test_denies_tenant_scoped_action_without_membership_context(
    tenant_id,
    membership_id,
) -> None:
    context = make_context(
        tenant_id=tenant_id,
        membership_id=membership_id,
    )
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            tenant_scoped=True,
        )
    )

    decision = evaluator.evaluate(make_request(context, tenant_id=uuid4()))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.TENANT_MEMBERSHIP_REQUIRED


def test_denies_tenant_mismatch() -> None:
    context_tenant = uuid4()
    requested_tenant = uuid4()

    context = make_context(
        tenant_id=context_tenant,
        membership_id=uuid4(),
    )
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            tenant_scoped=True,
        )
    )

    decision = evaluator.evaluate(make_request(context, tenant_id=requested_tenant))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.TENANT_MISMATCH


def test_allows_matching_tenant_with_membership_context() -> None:
    tenant_id = uuid4()
    context = make_context(
        tenant_id=tenant_id,
        membership_id=uuid4(),
    )
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            tenant_scoped=True,
        )
    )

    decision = evaluator.evaluate(make_request(context, tenant_id=tenant_id))

    assert decision.allowed is True


def test_allows_when_required_attributes_match() -> None:
    context = make_context(attributes={"environment": "production", "verified": True})
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            required_attributes={
                "environment": "production",
                "verified": True,
            },
        )
    )

    decision = evaluator.evaluate(make_request(context))

    assert decision.allowed is True


def test_denies_when_required_attribute_is_missing() -> None:
    context = make_context(attributes={"environment": "production"})
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            required_attributes={"verified": True},
        )
    )

    decision = evaluator.evaluate(make_request(context))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.ATTRIBUTE_MISSING


def test_denies_when_required_attribute_value_differs() -> None:
    context = make_context(attributes={"environment": "development"})
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            required_attributes={"environment": "production"},
        )
    )

    decision = evaluator.evaluate(make_request(context))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.ATTRIBUTE_MISMATCH


def test_boolean_attribute_does_not_match_integer_attribute() -> None:
    context = make_context(attributes={"assurance_level": True})
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            required_attributes={"assurance_level": 1},
        )
    )

    decision = evaluator.evaluate(make_request(context))

    assert decision.effect is AuthorizationEffect.DENY
    assert decision.reason is AuthorizationReason.ATTRIBUTE_MISMATCH


def test_policy_rules_are_immutable() -> None:
    rules = {"project.read": AuthorizationRule(allowed_roles=frozenset({"developer"}))}
    policy = AuthorizationPolicy(rules=rules)

    rules["project.delete"] = AuthorizationRule(allowed_roles=frozenset({"administrator"}))

    assert "project.delete" not in policy.rules

    with pytest.raises(TypeError):
        policy.rules["project.delete"] = AuthorizationRule(
            allowed_roles=frozenset({"administrator"})
        )


def test_rule_attributes_are_immutable() -> None:
    attributes = {"environment": "production"}
    rule = AuthorizationRule(
        allowed_roles=frozenset({"developer"}),
        required_attributes=attributes,
    )

    attributes["environment"] = "development"

    assert rule.required_attributes["environment"] == "production"

    with pytest.raises(TypeError):
        rule.required_attributes["environment"] = "development"


def test_rejects_rule_without_permitted_roles() -> None:
    with pytest.raises(ValueError):
        AuthorizationRule(allowed_roles=frozenset())


def test_rejects_string_as_role_collection() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationRule(allowed_roles="developer")  # type: ignore[arg-type]


def test_rejects_invalid_role_values() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationRule(allowed_roles=frozenset({"developer", ""}))


def test_rejects_invalid_tenant_scope_type() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            tenant_scoped=1,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "attributes",
    [
        [],
        {"": "production"},
        {1: "production"},
        {"environment": None},
        {"environment": []},
    ],
)
def test_rejects_malformed_rule_attributes(attributes: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            required_attributes=attributes,  # type: ignore[arg-type]
        )


def test_rejects_empty_policy_version() -> None:
    with pytest.raises(ValueError):
        AuthorizationPolicy(rules={}, version=" ")


def test_rejects_non_string_policy_version() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationPolicy(
            rules={},
            version=123,  # type: ignore[arg-type]
        )


def test_rejects_non_rule_policy_entries() -> None:
    with pytest.raises(TypeError):
        AuthorizationPolicy(rules={"project.read": "allow"})  # type: ignore[dict-item]


def test_rejects_empty_policy_action() -> None:
    rule = AuthorizationRule(allowed_roles=frozenset({"developer"}))

    with pytest.raises((TypeError, ValueError)):
        AuthorizationPolicy(rules={" ": rule})


def test_rejects_non_mapping_policy_rules() -> None:
    with pytest.raises((TypeError, ValueError)):
        AuthorizationPolicy(rules=[], version="test-policy-v1")  # type: ignore[arg-type]


def test_rejects_invalid_evaluator_policy() -> None:
    with pytest.raises(TypeError):
        AuthorizationEvaluator("not-a-policy")  # type: ignore[arg-type]


def test_evaluator_rejects_invalid_request() -> None:
    evaluator = make_evaluator()

    with pytest.raises((TypeError, ValueError)):
        evaluator.evaluate("not-a-request")  # type: ignore[arg-type]
