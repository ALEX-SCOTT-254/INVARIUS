from __future__ import annotations

from uuid import uuid4

import pytest

from backend.app.identity.models import Principal, PrincipalType
from backend.app.security.authorization import (
    AuthorizationContext,
    AuthorizationEffect,
    AuthorizationReason,
)
from backend.app.security.authorization_policy import (
    AuthorizationEvaluator,
    AuthorizationPolicy,
    AuthorizationRule,
)
from backend.app.security.resource_enforcement import (
    ResolvedResource,
    ResourceAuthorizationError,
    ResourceEnforcementGuard,
    ResourceEnforcementResult,
    ResourceNotFoundError,
    ResourceOperationRequest,
    ResourceResolutionError,
)


def make_context(
    *,
    authenticated: bool = True,
    account_active: bool = True,
    session_valid: bool = True,
    tenant_id=None,
    membership_id=None,
    roles: frozenset[str] = frozenset({"developer"}),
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
    )


def make_request(
    context: AuthorizationContext,
    *,
    action: str = "project.read",
    resource_type: str = "project",
    resource_id: str = "project-123",
) -> ResourceOperationRequest:
    return ResourceOperationRequest(
        context=context,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        correlation_id=uuid4(),
    )


def make_evaluator(
    rule: AuthorizationRule | None = None,
) -> AuthorizationEvaluator:
    if rule is None:
        rule = AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
        )

    policy = AuthorizationPolicy(
        rules={"project.read": rule},
        version="resource-enforcement-test-v1",
    )
    return AuthorizationEvaluator(policy)


class FakeResourceResolver:
    def __init__(self, resource: object | None) -> None:
        self.resource = resource
        self.calls: list[tuple[str, str]] = []

    def resolve(
        self,
        resource_type: str,
        resource_id: str,
    ) -> ResolvedResource | None:
        self.calls.append((resource_type, resource_id))
        return self.resource  # type: ignore[return-value]


class RaisingResourceResolver:
    def resolve(
        self,
        resource_type: str,
        resource_id: str,
    ) -> ResolvedResource | None:
        raise RuntimeError("resolver backend failure")


class RaisingAuthorizationEvaluator(AuthorizationEvaluator):
    def evaluate(self, request):
        raise RuntimeError("authorization backend failure")


def make_resource(
    *,
    tenant_id=None,
    resource_type: str = "project",
    resource_id: str = "project-123",
    value: object | None = None,
) -> ResolvedResource:
    return ResolvedResource(
        resource_type=resource_type,
        resource_id=resource_id,
        tenant_id=tenant_id,
        value=value if value is not None else {"name": "INVARIUS"},
    )


def test_executes_operation_after_explicit_allow() -> None:
    context = make_context()
    request = make_request(context)
    resource = make_resource()
    resolver = FakeResourceResolver(resource)
    guard = ResourceEnforcementGuard(make_evaluator(), resolver)
    received: list[object] = []

    result = guard.execute(
        request,
        lambda handle: received.append(handle) or "completed",
    )

    assert isinstance(result, ResourceEnforcementResult)
    assert result.decision.effect is AuthorizationEffect.ALLOW
    assert result.decision.reason is AuthorizationReason.ALLOWED
    assert result.executed is True
    assert result.value == "completed"
    assert received == [resource.value]
    assert resolver.calls == [("project", "project-123")]


def test_denied_operation_is_never_executed() -> None:
    context = make_context(roles=frozenset({"viewer"}))
    request = make_request(context)
    resolver = FakeResourceResolver(make_resource())
    guard = ResourceEnforcementGuard(make_evaluator(), resolver)
    executed: list[bool] = []

    result = guard.execute(
        request,
        lambda handle: executed.append(True),
    )

    assert result.decision.effect is AuthorizationEffect.DENY
    assert result.executed is False
    assert result.value is None
    assert executed == []


def test_tenant_scoped_operation_allows_matching_tenant() -> None:
    tenant_id = uuid4()
    context = make_context(
        tenant_id=tenant_id,
        membership_id=uuid4(),
    )
    request = make_request(context)
    resolver = FakeResourceResolver(make_resource(tenant_id=tenant_id))
    evaluator = make_evaluator(
        AuthorizationRule(
            allowed_roles=frozenset({"developer"}),
            tenant_scoped=True,
        )
    )
    guard = ResourceEnforcementGuard(evaluator, resolver)

    result = guard.execute(request, lambda handle: "read")

    assert result.decision.effect is AuthorizationEffect.ALLOW
    assert result.executed is True
    assert result.value == "read"


def test_tenant_mismatch_denies_without_execution() -> None:
    context = make_context(
        tenant_id=uuid4(),
        membership_id=uuid4(),
    )
    resource = make_resource(tenant_id=uuid4())
    resolver = FakeResourceResolver(resource)
    guard = ResourceEnforcementGuard(make_evaluator(), resolver)
    executed: list[bool] = []

    result = guard.execute(
        make_request(context),
        lambda handle: executed.append(True),
    )

    assert result.decision.effect is AuthorizationEffect.DENY
    assert result.decision.reason is AuthorizationReason.TENANT_MISMATCH
    assert result.executed is False
    assert executed == []


def test_tenant_resource_requires_tenant_context() -> None:
    context = make_context(membership_id=uuid4())
    resolver = FakeResourceResolver(make_resource(tenant_id=uuid4()))
    guard = ResourceEnforcementGuard(make_evaluator(), resolver)
    executed: list[bool] = []

    result = guard.execute(
        make_request(context),
        lambda handle: executed.append(True),
    )

    assert result.decision.reason is AuthorizationReason.TENANT_CONTEXT_REQUIRED
    assert result.executed is False
    assert executed == []


def test_tenant_resource_requires_membership_context() -> None:
    context = make_context(tenant_id=uuid4())
    resolver = FakeResourceResolver(make_resource(tenant_id=context.tenant_id))
    guard = ResourceEnforcementGuard(make_evaluator(), resolver)
    executed: list[bool] = []

    result = guard.execute(
        make_request(context),
        lambda handle: executed.append(True),
    )

    assert result.decision.reason is AuthorizationReason.TENANT_MEMBERSHIP_REQUIRED
    assert result.executed is False
    assert executed == []


def test_missing_resource_raises_without_execution() -> None:
    resolver = FakeResourceResolver(None)
    guard = ResourceEnforcementGuard(make_evaluator(), resolver)
    executed: list[bool] = []

    with pytest.raises(ResourceNotFoundError):
        guard.execute(
            make_request(make_context()),
            lambda handle: executed.append(True),
        )

    assert executed == []


def test_resolver_exception_fails_closed() -> None:
    guard = ResourceEnforcementGuard(
        make_evaluator(),
        RaisingResourceResolver(),
    )
    executed: list[bool] = []

    with pytest.raises(ResourceResolutionError):
        guard.execute(
            make_request(make_context()),
            lambda handle: executed.append(True),
        )

    assert executed == []


def test_invalid_resolver_result_fails_closed() -> None:
    resolver = FakeResourceResolver({"untrusted": "descriptor"})
    guard = ResourceEnforcementGuard(make_evaluator(), resolver)
    executed: list[bool] = []

    with pytest.raises(ResourceResolutionError):
        guard.execute(
            make_request(make_context()),
            lambda handle: executed.append(True),
        )

    assert executed == []


def test_resolver_cannot_substitute_a_different_resource() -> None:
    resolver = FakeResourceResolver(make_resource(resource_id="different-project"))
    guard = ResourceEnforcementGuard(make_evaluator(), resolver)
    executed: list[bool] = []

    with pytest.raises(ResourceResolutionError):
        guard.execute(
            make_request(make_context()),
            lambda handle: executed.append(True),
        )

    assert executed == []


def test_evaluator_exception_fails_closed() -> None:
    evaluator = RaisingAuthorizationEvaluator(
        AuthorizationPolicy(
            rules={
                "project.read": AuthorizationRule(
                    allowed_roles=frozenset({"developer"}),
                )
            },
            version="failure-test-v1",
        )
    )
    guard = ResourceEnforcementGuard(
        evaluator,
        FakeResourceResolver(make_resource()),
    )
    executed: list[bool] = []

    with pytest.raises(ResourceAuthorizationError):
        guard.execute(
            make_request(make_context()),
            lambda handle: executed.append(True),
        )

    assert executed == []


def test_operation_exception_propagates_after_allow() -> None:
    guard = ResourceEnforcementGuard(
        make_evaluator(),
        FakeResourceResolver(make_resource()),
    )

    def failing_operation(handle: object) -> None:
        raise RuntimeError("operation failed")

    with pytest.raises(RuntimeError, match="operation failed"):
        guard.execute(make_request(make_context()), failing_operation)


def test_request_rejects_empty_action() -> None:
    with pytest.raises(ValueError, match="action"):
        ResourceOperationRequest(
            context=make_context(),
            action=" ",
            resource_type="project",
            resource_id="project-123",
        )


def test_resolved_resource_rejects_empty_resource_id() -> None:
    with pytest.raises(ValueError, match="resource_id"):
        ResolvedResource(
            resource_type="project",
            resource_id=" ",
            tenant_id=None,
            value=object(),
        )


def test_resolved_resource_rejects_missing_handle() -> None:
    with pytest.raises(ValueError, match="value"):
        ResolvedResource(
            resource_type="project",
            resource_id="project-123",
            tenant_id=None,
            value=None,
        )
