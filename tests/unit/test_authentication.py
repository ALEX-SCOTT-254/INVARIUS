"""Tests for the M3.1.3 authentication foundation."""

from dataclasses import FrozenInstanceError
from datetime import datetime
from uuid import uuid4

import pytest

from backend.app.identity.models import Identity, IdentityType, PrincipalType
from backend.app.security.authentication import (
    AuthenticationAssertion,
    AuthenticationFailureCode,
    AuthenticationRequest,
    AuthenticationResult,
    AuthenticationService,
    AuthenticationStatus,
)


class MemoryIdentityRepository:
    def __init__(self, identities: tuple[Identity, ...] = ()) -> None:
        self.items = {item.identity_id: item for item in identities}

    def get(self, identity_id):
        return self.items.get(identity_id)


class StaticProvider:
    def __init__(self, assertion=None, error=None) -> None:
        self.assertion = assertion
        self.error = error

    def authenticate(self, request):
        if self.error is not None:
            raise self.error
        return self.assertion


def make_service(assertion=None, identities=(), error=None):
    return AuthenticationService(
        providers={"test": StaticProvider(assertion, error)},
        identities=MemoryIdentityRepository(tuple(identities)),
    )


def make_request(proof="sensitive-proof"):
    return AuthenticationRequest(
        provider="test",
        proof=proof,
        correlation_id="correlation-1",
    )


def test_successful_authentication_creates_principal_without_authority():
    identity = Identity(identity_type=IdentityType.HUMAN)
    service = make_service(
        AuthenticationAssertion(
            principal_type=PrincipalType.HUMAN,
            identity_id=identity.identity_id,
        ),
        (identity,),
    )

    result = service.authenticate(make_request())

    assert result.status == AuthenticationStatus.AUTHENTICATED
    assert result.authenticated
    assert result.principal is not None
    assert result.principal.identity_id == identity.identity_id
    assert result.principal.principal_type == PrincipalType.HUMAN
    assert not hasattr(result.principal, "permissions")


def test_rejected_proof_fails_closed():
    result = make_service().authenticate(make_request())

    assert result.status == AuthenticationStatus.REJECTED
    assert result.failure_code == AuthenticationFailureCode.INVALID_CREDENTIALS
    assert result.principal is None
    assert not result.authenticated


def test_provider_exception_returns_unavailable_without_exposing_message():
    result = make_service(error=RuntimeError("secret-value")).authenticate(make_request())

    assert result.status == AuthenticationStatus.UNAVAILABLE
    assert result.failure_code == AuthenticationFailureCode.PROVIDER_UNAVAILABLE
    assert "secret-value" not in repr(result)


def test_unknown_provider_is_rejected():
    result = make_service().authenticate(AuthenticationRequest(provider="missing", proof="proof"))

    assert result.status == AuthenticationStatus.REJECTED
    assert result.principal is None


def test_unknown_local_identity_is_rejected():
    result = make_service(
        AuthenticationAssertion(
            principal_type=PrincipalType.HUMAN,
            identity_id=uuid4(),
        )
    ).authenticate(make_request())

    assert result.failure_code == AuthenticationFailureCode.IDENTITY_NOT_FOUND
    assert result.principal is None


def test_identity_type_mismatch_is_rejected():
    identity = Identity(identity_type=IdentityType.SERVICE)
    result = make_service(
        AuthenticationAssertion(
            principal_type=PrincipalType.HUMAN,
            identity_id=identity.identity_id,
        ),
        (identity,),
    ).authenticate(make_request())

    assert result.failure_code == AuthenticationFailureCode.IDENTITY_TYPE_MISMATCH
    assert result.principal is None


def test_federated_assertion_requires_issuer_and_can_authenticate():
    assertion = AuthenticationAssertion(
        principal_type=PrincipalType.FEDERATED,
        issuer="https://identity.example",
    )
    result = make_service(assertion).authenticate(make_request())

    assert result.authenticated
    assert result.principal is not None
    assert result.principal.issuer == "https://identity.example"


def test_agent_assertion_is_not_accepted_by_this_milestone():
    with pytest.raises(ValueError, match="not supported"):
        AuthenticationAssertion(principal_type=PrincipalType.AGENT)


def test_authentication_request_does_not_expose_proof_in_repr():
    request = make_request("private-secret")

    assert "private-secret" not in repr(request)


def test_result_rejects_impossible_success_state():
    with pytest.raises(ValueError, match="require a principal"):
        AuthenticationResult(status=AuthenticationStatus.AUTHENTICATED)


def test_result_rejects_naive_timestamp():
    with pytest.raises(ValueError, match="timezone-aware"):
        AuthenticationResult(
            status=AuthenticationStatus.REJECTED,
            failure_code=AuthenticationFailureCode.INVALID_CREDENTIALS,
            occurred_at=datetime(2026, 1, 1),
        )


def test_result_is_immutable():
    result = make_service().authenticate(make_request())

    with pytest.raises(FrozenInstanceError):
        result.status = AuthenticationStatus.AUTHENTICATED  # type: ignore[misc]


def test_result_preserves_correlation_id():
    result = make_service().authenticate(make_request())

    assert result.correlation_id == "correlation-1"


def test_identity_repository_failure_fails_closed():
    class BrokenRepository:
        def get(self, identity_id):
            raise RuntimeError("private storage details")

    identity_id = uuid4()
    service = AuthenticationService(
        providers={
            "test": StaticProvider(
                AuthenticationAssertion(
                    principal_type=PrincipalType.HUMAN,
                    identity_id=identity_id,
                )
            )
        },
        identities=BrokenRepository(),
    )

    result = service.authenticate(make_request())

    assert result.status == AuthenticationStatus.UNAVAILABLE
    assert result.failure_code == AuthenticationFailureCode.IDENTITY_STORE_UNAVAILABLE
    assert result.principal is None


def test_provider_configuration_rejects_invalid_name():
    with pytest.raises(ValueError, match="provider names"):
        AuthenticationService(
            providers={"": StaticProvider()},
            identities=MemoryIdentityRepository(),
        )


def test_provider_configuration_requires_authenticate_method():
    class InvalidProvider:
        pass

    with pytest.raises(TypeError, match="authenticate"):
        AuthenticationService(
            providers={"test": InvalidProvider()},
            identities=MemoryIdentityRepository(),
        )


def test_authenticate_rejects_invalid_request_type():
    service = make_service()

    with pytest.raises(TypeError, match="AuthenticationRequest"):
        service.authenticate(object())


def test_federated_assertion_rejects_local_identity():
    with pytest.raises(ValueError, match="cannot reference a local identity"):
        AuthenticationAssertion(
            principal_type=PrincipalType.FEDERATED,
            identity_id=uuid4(),
            issuer="https://identity.example",
        )


def test_local_assertion_rejects_federated_issuer():
    with pytest.raises(ValueError, match="cannot specify a federated issuer"):
        AuthenticationAssertion(
            principal_type=PrincipalType.HUMAN,
            identity_id=uuid4(),
            issuer="https://identity.example",
        )


def test_authentication_result_rejects_invalid_principal():
    with pytest.raises(ValueError, match="require a principal"):
        AuthenticationResult(
            status=AuthenticationStatus.AUTHENTICATED,
            principal=object(),
        )


def test_malformed_identity_repository_response_fails_closed():
    class MalformedRepository:
        def get(self, identity_id):
            return object()

    identity_id = uuid4()
    service = AuthenticationService(
        providers={
            "test": StaticProvider(
                AuthenticationAssertion(
                    principal_type=PrincipalType.HUMAN,
                    identity_id=identity_id,
                )
            )
        },
        identities=MalformedRepository(),
    )

    result = service.authenticate(make_request())

    assert result.status == AuthenticationStatus.UNAVAILABLE
    assert result.failure_code == AuthenticationFailureCode.IDENTITY_STORE_UNAVAILABLE
    assert result.principal is None


def test_repository_returning_different_identity_fails_closed():
    requested_id = uuid4()
    different_identity = Identity(identity_type=IdentityType.HUMAN)

    class MismatchedRepository:
        def get(self, identity_id):
            assert identity_id == requested_id
            return different_identity

    service = AuthenticationService(
        providers={
            "test": StaticProvider(
                AuthenticationAssertion(
                    principal_type=PrincipalType.HUMAN,
                    identity_id=requested_id,
                )
            )
        },
        identities=MismatchedRepository(),
    )

    result = service.authenticate(make_request())

    assert result.status == AuthenticationStatus.UNAVAILABLE
    assert result.failure_code == AuthenticationFailureCode.IDENTITY_STORE_UNAVAILABLE
    assert result.principal is None
