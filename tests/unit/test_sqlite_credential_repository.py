from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from backend.app.platform.sqlite_identity_account_repository import (
    SQLiteIdentityAccountRepository,
)
from backend.app.platform.storage import StorageConflictError
from backend.app.security.credential_events import CredentialEventType
from backend.app.security.credentials import (
    CredentialService,
    CredentialStatus,
)


@pytest.fixture
def repository(tmp_path: Path) -> SQLiteIdentityAccountRepository:
    instance = SQLiteIdentityAccountRepository(tmp_path / "identity.db")
    yield instance
    instance.close()


def test_create_and_get_credential(repository: SQLiteIdentityAccountRepository) -> None:
    issued = CredentialService.issue(uuid4())

    created = repository.credentials.create(issued.credential)
    loaded = repository.credentials.get(created.credential_id)

    assert loaded == created
    assert loaded is not None
    assert loaded.principal_id == issued.credential.principal_id
    assert loaded.secret_digest == issued.credential.secret_digest
    assert CredentialService.verify(loaded, issued.secret)


def test_create_records_created_lifecycle_event(
    repository: SQLiteIdentityAccountRepository,
) -> None:
    issued = CredentialService.issue(uuid4())

    created = repository.credentials.create(
        issued.credential,
        correlation_id="test-create",
    )
    events = repository.credentials.get_lifecycle_events(created.credential_id)

    assert len(events) == 1
    assert events[0].credential_id == created.credential_id
    assert events[0].principal_id == created.principal_id
    assert events[0].event_type == CredentialEventType.CREATED
    assert events[0].credential_version == 1
    assert events[0].correlation_id == "test-create"


def test_get_returns_none_for_missing_credential(
    repository: SQLiteIdentityAccountRepository,
) -> None:
    assert repository.credentials.get(uuid4()) is None


def test_revoke_updates_credential_and_records_event(
    repository: SQLiteIdentityAccountRepository,
) -> None:
    now = datetime.now(UTC)
    issued = CredentialService.issue(uuid4(), now=now)
    created = repository.credentials.create(issued.credential)
    revoked_at = now + timedelta(seconds=1)

    revoked = repository.credentials.revoke(
        created.credential_id,
        expected_version=created.version,
        at=revoked_at,
        correlation_id="test-revoke",
    )

    assert revoked.status == CredentialStatus.REVOKED
    assert revoked.revoked_at == revoked_at
    assert revoked.version == created.version + 1

    loaded = repository.credentials.get(created.credential_id)
    assert loaded == revoked
    assert loaded is not None
    assert not CredentialService.verify(loaded, issued.secret)

    events = repository.credentials.get_lifecycle_events(created.credential_id)
    assert [event.event_type for event in events] == [
        CredentialEventType.CREATED,
        CredentialEventType.REVOKED,
    ]
    assert events[-1].credential_version == revoked.version
    assert events[-1].correlation_id == "test-revoke"


def test_revoke_rejects_stale_expected_version(
    repository: SQLiteIdentityAccountRepository,
) -> None:
    issued = CredentialService.issue(uuid4())
    created = repository.credentials.create(issued.credential)

    repository.credentials.revoke(
        created.credential_id,
        expected_version=created.version,
    )

    with pytest.raises(StorageConflictError):
        repository.credentials.revoke(
            created.credential_id,
            expected_version=created.version,
        )


def test_revoke_rejects_missing_credential(
    repository: SQLiteIdentityAccountRepository,
) -> None:
    with pytest.raises(StorageConflictError):
        repository.credentials.revoke(
            uuid4(),
            expected_version=1,
        )


def test_lifecycle_events_are_ordered_by_credential_version(
    repository: SQLiteIdentityAccountRepository,
) -> None:
    issued = CredentialService.issue(uuid4())
    created = repository.credentials.create(issued.credential)

    repository.credentials.revoke(
        created.credential_id,
        expected_version=created.version,
    )

    events = repository.credentials.get_lifecycle_events(created.credential_id)

    assert [event.credential_version for event in events] == [1, 2]
