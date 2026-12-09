"""Mandatory authorization enforcement for protected resource operations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Generic, Protocol, TypeVar
from uuid import UUID

from .authorization import (
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationEffect,
    AuthorizationReason,
    AuthorizationRequest,
    deny,
)
from .authorization_policy import AuthorizationEvaluator

T = TypeVar("T")


class ResourceEnforcementError(RuntimeError):
    """Base error for failures that prevent safe resource enforcement."""


class ResourceNotFoundError(ResourceEnforcementError):
    """Raised when the trusted resolver cannot find the requested resource."""


class ResourceResolutionError(ResourceEnforcementError):
    """Raised when resource resolution fails or returns inconsistent data."""


class ResourceAuthorizationError(ResourceEnforcementError):
    """Raised when the authorization evaluator cannot produce a decision."""


@dataclass(frozen=True, slots=True)
class ResolvedResource:
    """Trusted resource metadata and the resolved backend resource handle."""

    resource_type: str
    resource_id: str
    tenant_id: UUID | None
    value: object

    def __post_init__(self) -> None:
        for name, value in (
            ("resource_type", self.resource_type),
            ("resource_id", self.resource_id),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            if not value.strip():
                raise ValueError(f"{name} must not be empty")

        if self.tenant_id is not None and not isinstance(self.tenant_id, UUID):
            raise TypeError("tenant_id must be a UUID or None")

        if self.value is None:
            raise ValueError("value must contain a resolved resource handle")


class ResourceResolver(Protocol):
    """Resolve resources and their ownership from trusted backend data."""

    def resolve(
        self,
        resource_type: str,
        resource_id: str,
    ) -> ResolvedResource | None:
        """Return the authoritative resource or None when it does not exist."""
        ...


@dataclass(frozen=True, slots=True)
class ResourceOperationRequest:
    """An authenticated request to perform an action on a resource."""

    context: AuthorizationContext
    action: str
    resource_type: str
    resource_id: str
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

        if self.correlation_id is not None and not isinstance(self.correlation_id, UUID):
            raise TypeError("correlation_id must be a UUID or None")


@dataclass(frozen=True, slots=True)
class ResourceEnforcementResult(Generic[T]):
    """Authorization outcome and, only when allowed, operation result."""

    decision: AuthorizationDecision
    executed: bool
    value: T | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.decision, AuthorizationDecision):
            raise TypeError("decision must be an AuthorizationDecision")

        if type(self.executed) is not bool:
            raise TypeError("executed must be a boolean")

        if self.executed != self.decision.allowed:
            raise ValueError("execution state must match the authorization decision")

        if not self.executed and self.value is not None:
            raise ValueError("denied operations cannot contain a result")


class ResourceEnforcementGuard:
    """Resolve, authorize, and execute a protected resource operation."""

    def __init__(
        self,
        evaluator: AuthorizationEvaluator,
        resolver: ResourceResolver,
    ) -> None:
        if not isinstance(evaluator, AuthorizationEvaluator):
            raise TypeError("evaluator must be an AuthorizationEvaluator")

        if not callable(getattr(resolver, "resolve", None)):
            raise TypeError("resolver must provide a callable resolve method")

        self._evaluator = evaluator
        self._resolver = resolver

    def execute(
        self,
        request: ResourceOperationRequest,
        operation: Callable[[object], T],
    ) -> ResourceEnforcementResult[T]:
        """Execute only after trusted resolution and an explicit ALLOW.

        The operation receives the exact resource handle returned by the
        resolver. It must use that handle rather than re-resolving the
        resource from caller-supplied identifiers.
        """
        if not isinstance(request, ResourceOperationRequest):
            raise TypeError("request must be a ResourceOperationRequest")

        if not callable(operation):
            raise TypeError("operation must be callable")

        try:
            resource = self._resolver.resolve(
                request.resource_type,
                request.resource_id,
            )
        except Exception as exc:
            raise ResourceResolutionError(
                "The requested resource could not be safely resolved"
            ) from exc

        if resource is None:
            raise ResourceNotFoundError("The requested resource was not found")

        if not isinstance(resource, ResolvedResource):
            raise ResourceResolutionError("The resolver returned an invalid resource descriptor")

        if (
            resource.resource_type != request.resource_type
            or resource.resource_id != request.resource_id
        ):
            raise ResourceResolutionError(
                "The resolver returned a different resource than requested"
            )

        context = request.context

        # Ownership is checked against backend-resolved metadata, never
        # against tenant information supplied by the operation caller.
        if resource.tenant_id is not None:
            if context.tenant_id is None:
                decision = deny(
                    AuthorizationReason.TENANT_CONTEXT_REQUIRED,
                    request.correlation_id,
                )
                return ResourceEnforcementResult(
                    decision=decision,
                    executed=False,
                )

            if context.membership_id is None:
                decision = deny(
                    AuthorizationReason.TENANT_MEMBERSHIP_REQUIRED,
                    request.correlation_id,
                )
                return ResourceEnforcementResult(
                    decision=decision,
                    executed=False,
                )

            if context.tenant_id != resource.tenant_id:
                decision = deny(
                    AuthorizationReason.TENANT_MISMATCH,
                    request.correlation_id,
                )
                return ResourceEnforcementResult(
                    decision=decision,
                    executed=False,
                )

        authorization_request = AuthorizationRequest(
            context=context,
            action=request.action,
            resource_type=resource.resource_type,
            resource_id=resource.resource_id,
            tenant_id=resource.tenant_id,
            correlation_id=request.correlation_id,
        )

        try:
            decision = self._evaluator.evaluate(authorization_request)
        except Exception as exc:
            raise ResourceAuthorizationError(
                "Authorization evaluation failed; operation was not executed"
            ) from exc

        if not isinstance(decision, AuthorizationDecision):
            raise ResourceAuthorizationError("Authorization evaluator returned an invalid decision")

        if decision.effect is not AuthorizationEffect.ALLOW:
            return ResourceEnforcementResult(
                decision=decision,
                executed=False,
            )

        # Authorization and execution remain together at this boundary.
        # No reusable ALLOW token is exposed to other code.
        value = operation(resource.value)

        return ResourceEnforcementResult(
            decision=decision,
            executed=True,
            value=value,
        )
