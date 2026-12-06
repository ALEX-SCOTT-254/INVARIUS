from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from backend.app.security.credentials import (
    Credential,
    CredentialService,
    CredentialStatus,
    IssuedCredential,
)


def test_issue_generates_distinct_high_entropy_credentials() -> None:
    principal_id = uuid4()

    first = CredentialService.issue(principal_id)
    second = CredentialService.issue(principal_id)

    assert isinstance(first, IssuedCredential)
    assert first.credential.credential_id != second.credential.credential_id
    assert first.secret != second.secret
    assert len(first.credential.secret_digest) == 32
    assert first.credential.secret_digest != second.credential.secret_digest
    assert first.credential.principal_id == principal_id


def test_raw_secret_and_digest_are_not_exposed_in_repr() -> None:
    issued = CredentialService.issue(uuid4())

    assert issued.secret not in repr(issued)
    assert issued.secret not in repr(issued.credential)
    assert issued.credential.secret_digest.hex() not in repr(issued.credential)


def test_verify_accepts_correct_secret() -> None:
    issued = CredentialService.issue(uuid4())

    assert CredentialService.verify(issued.credential, issued.secret)


def test_verify_rejects_incorrect_secret() -> None:
    issued = CredentialService.issue(uuid4())

    assert not CredentialService.verify(issued.credential, "incorrect-secret")


def test_verify_rejects_expired_credential() -> None:
    now = datetime.now(UTC)
    issued = CredentialService.issue(
        uuid4(),
        expires_at=now + timedelta(seconds=1),
        now=now,
    )

    assert not CredentialService.verify(
        issued.credential,
        issued.secret,
        at=now + timedelta(seconds=1),
    )


def test_verify_rejects_revoked_credential() -> None:
    issued = CredentialService.issue(uuid4())
    revoked = CredentialService.revoke(issued.credential)

    assert not CredentialService.verify(revoked, issued.secret)


def test_issue_rejects_expiry_not_after_creation() -> None:
    now = datetime.now(UTC)

    with pytest.raises(ValueError, match="later than now"):
        CredentialService.issue(uuid4(), expires_at=now, now=now)


def test_revoke_updates_status_timestamp_and_version() -> None:
    now = datetime.now(UTC)
    issued = CredentialService.issue(uuid4(), now=now)
    revoked = CredentialService.revoke(
        issued.credential,
        at=now + timedelta(seconds=1),
    )

    assert revoked.status == CredentialStatus.REVOKED
    assert revoked.revoked_at == now + timedelta(seconds=1)
    assert revoked.version == issued.credential.version + 1
    assert revoked.credential_id == issued.credential.credential_id
    assert revoked.principal_id == issued.credential.principal_id
    assert revoked.secret_digest == issued.credential.secret_digest


def test_revoke_is_idempotent() -> None:
    issued = CredentialService.issue(uuid4())
    revoked = CredentialService.revoke(issued.credential)

    assert CredentialService.revoke(revoked) is revoked


def test_issue_normalizes_timestamps_to_utc() -> None:
    from datetime import timezone

    local_time = datetime(2026, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=3)))
    issued = CredentialService.issue(uuid4(), now=local_time)

    assert issued.credential.created_at.tzinfo == UTC
    assert issued.credential.created_at.hour == 9


def test_credential_rejects_naive_creation_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        Credential(
            credential_id=uuid4(),
            principal_id=uuid4(),
            secret_digest=b"x" * 32,
            created_at=datetime(2026, 1, 1),
        )


def test_credential_rejects_invalid_expiry() -> None:
    now = datetime.now(UTC)

    with pytest.raises(ValueError, match="later than created_at"):
        Credential(
            credential_id=uuid4(),
            principal_id=uuid4(),
            secret_digest=b"x" * 32,
            created_at=now,
            expires_at=now,
        )


def test_credential_rejects_invalid_revocation_state() -> None:
    with pytest.raises(ValueError, match="require revoked_at"):
        Credential(
            credential_id=uuid4(),
            principal_id=uuid4(),
            secret_digest=b"x" * 32,
            status=CredentialStatus.REVOKED,
        )


def test_credential_rejects_active_state_with_revocation_timestamp() -> None:
    now = datetime.now(UTC)

    with pytest.raises(ValueError, match="cannot have revoked_at"):
        Credential(
            credential_id=uuid4(),
            principal_id=uuid4(),
            secret_digest=b"x" * 32,
            created_at=now,
            revoked_at=now,
        )


@pytest.mark.parametrize(
    ("field_name", "value", "exception"),
    [
        ("credential_id", "not-a-uuid", TypeError),
        ("principal_id", "not-a-uuid", TypeError),
        ("secret_digest", b"short", ValueError),
        ("version", 0, ValueError),
        ("version", True, TypeError),
        ("status", "active", TypeError),
    ],
)
def test_credential_rejects_invalid_fields(
    field_name: str,
    value: object,
    exception: type[Exception],
) -> None:
    values: dict[str, object] = {
        "credential_id": uuid4(),
        "principal_id": uuid4(),
        "secret_digest": b"x" * 32,
    }
    values[field_name] = value

    with pytest.raises(exception):
        Credential(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("credential", "secret"),
    [
        (None, "secret"),
        ("not-a-credential", "secret"),
        (CredentialService.issue(uuid4()).credential, None),
        (CredentialService.issue(uuid4()).credential, 123),
    ],
)
def test_verify_fails_closed_for_invalid_argument_types(
    credential: object,
    secret: object,
) -> None:
    assert not CredentialService.verify(credential, secret)  # type: ignore[arg-type]


def test_revoke_rejects_timestamp_before_creation() -> None:
    now = datetime.now(UTC)
    issued = CredentialService.issue(uuid4(), now=now)

    with pytest.raises(ValueError, match="cannot precede"):
        CredentialService.revoke(
            issued.credential,
            at=now - timedelta(seconds=1),
        )
