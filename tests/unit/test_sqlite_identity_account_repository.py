"""Dedicated tests for SQLite identity and account persistence."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from backend.app.accounts.events import AccountLifecycleEvent
from backend.app.accounts.models import Account, AccountStatus
from backend.app.core.errors import ValidationError
from backend.app.identity.models import Identity, IdentityType
from backend.app.platform.sqlite_identity_account_repository import (
    SQLiteIdentityAccountRepository,
)
from backend.app.platform.storage import (
    StorageBackendError,
    StorageConflictError,
)


@pytest.fixture
def repositories(tmp_path):
    """Provide a fresh file-backed identity/account repository."""
    repository = SQLiteIdentityAccountRepository(tmp_path / "identity-account.sqlite3")
    try:
        yield repository
    finally:
        repository.close()


def make_identity(
    *,
    identity_id: UUID | None = None,
    identity_type: IdentityType = IdentityType.HUMAN,
) -> Identity:
    """Build a valid identity for repository tests."""
    return Identity(
        identity_id=identity_id or uuid4(),
        identity_type=identity_type,
        created_at=datetime.now(UTC),
        provenance="repository-test",
        version=1,
    )


def make_account(
    identity_id: UUID,
    *,
    account_id: UUID | None = None,
    created_at: datetime | None = None,
) -> Account:
    """Build a valid initial account."""
    timestamp = created_at or datetime.now(UTC)
    return Account(
        identity_id=identity_id,
        account_id=account_id or uuid4(),
        status=AccountStatus.PENDING_VERIFICATION,
        created_at=timestamp,
        updated_at=timestamp,
        version=1,
        provenance="repository-test",
    )


def make_transition(
    account: Account,
    target_status: AccountStatus,
    *,
    reason: str | None = None,
    event_id: UUID | None = None,
    occurred_at: datetime | None = None,
) -> tuple[Account, AccountLifecycleEvent]:
    """Build a matching next-version account and lifecycle event."""
    timestamp = occurred_at or (account.updated_at + timedelta(seconds=1))

    deactivated_at = timestamp if target_status == AccountStatus.DEACTIVATED else None

    candidate = Account(
        identity_id=account.identity_id,
        account_id=account.account_id,
        status=target_status,
        created_at=account.created_at,
        updated_at=timestamp,
        version=account.version + 1,
        provenance=account.provenance,
        status_reason=reason,
        deactivated_at=deactivated_at,
    )

    event = AccountLifecycleEvent(
        event_id=event_id or uuid4(),
        occurred_at=timestamp,
        account_id=candidate.account_id,
        identity_id=candidate.identity_id,
        initiating_principal_id=uuid4(),
        previous_status=account.status,
        new_status=target_status,
        reason=reason,
        account_version=candidate.version,
    )

    return candidate, event


def create_human_account(repositories) -> tuple[Identity, Account]:
    """Create and return a HUMAN identity and its initial account."""
    identity = make_identity()
    repositories.identities.create(identity)

    account = make_account(identity.identity_id)
    repositories.accounts.create(account)

    return identity, account


def test_bundle_exposes_separate_repository_facades(repositories):
    assert repositories.identities is not None
    assert repositories.accounts is not None

    assert callable(repositories.identities.create)
    assert callable(repositories.identities.get)

    assert callable(repositories.accounts.create)
    assert callable(repositories.accounts.get)
    assert callable(repositories.accounts.get_by_identity)
    assert callable(repositories.accounts.transition)
    assert callable(repositories.accounts.get_lifecycle_events)


def test_identity_create_and_get_round_trip(repositories):
    identity = make_identity()

    created = repositories.identities.create(identity)
    retrieved = repositories.identities.get(identity.identity_id)

    assert created == identity
    assert retrieved == identity


def test_missing_identity_returns_none(repositories):
    assert repositories.identities.get(uuid4()) is None


def test_duplicate_identity_creation_does_not_overwrite_existing_identity(
    repositories,
):
    identity_id = uuid4()
    original = make_identity(identity_id=identity_id)

    repositories.identities.create(original)

    replacement = Identity(
        identity_id=identity_id,
        identity_type=IdentityType.SERVICE,
        created_at=original.created_at + timedelta(seconds=1),
        provenance="replacement-attempt",
        version=1,
    )

    with pytest.raises(StorageConflictError):
        repositories.identities.create(replacement)

    assert repositories.identities.get(identity_id) == original


def test_identity_records_cannot_be_updated_or_deleted(repositories):
    identity = make_identity()
    repositories.identities.create(identity)

    connection = repositories._database.connection_or_raise()

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            UPDATE invarius_identities
            SET provenance = ?
            WHERE identity_id = ?
            """,
            ("modified", str(identity.identity_id)),
        )

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            DELETE FROM invarius_identities
            WHERE identity_id = ?
            """,
            (str(identity.identity_id),),
        )

    assert repositories.identities.get(identity.identity_id) == identity


def test_account_create_and_get_round_trip(repositories):
    identity = make_identity()
    repositories.identities.create(identity)

    account = make_account(identity.identity_id)
    created = repositories.accounts.create(account)

    assert created == account
    assert repositories.accounts.get(account.account_id) == account
    assert repositories.accounts.get_by_identity(identity.identity_id) == account


def test_missing_account_returns_none(repositories):
    assert repositories.accounts.get(uuid4()) is None
    assert repositories.accounts.get_by_identity(uuid4()) is None


def test_account_creation_rejects_missing_identity(repositories):
    account = make_account(uuid4())

    with pytest.raises(ValidationError):
        repositories.accounts.create(account)

    assert repositories.accounts.get(account.account_id) is None


@pytest.mark.parametrize(
    "identity_type",
    [IdentityType.SERVICE, IdentityType.API_CLIENT],
)
def test_account_creation_rejects_non_human_identity(
    repositories,
    identity_type,
):
    identity = make_identity(identity_type=identity_type)
    repositories.identities.create(identity)

    account = make_account(identity.identity_id)

    with pytest.raises(ValidationError):
        repositories.accounts.create(account)

    assert repositories.accounts.get(account.account_id) is None


def test_one_identity_cannot_own_two_accounts(repositories):
    identity = make_identity()
    repositories.identities.create(identity)

    first_account = make_account(identity.identity_id)
    second_account = make_account(identity.identity_id)

    repositories.accounts.create(first_account)

    with pytest.raises(StorageConflictError):
        repositories.accounts.create(second_account)

    assert repositories.accounts.get_by_identity(identity.identity_id) == (first_account)
    assert repositories.accounts.get(second_account.account_id) is None


def test_account_id_must_be_unique(repositories):
    first_identity = make_identity()
    second_identity = make_identity()

    repositories.identities.create(first_identity)
    repositories.identities.create(second_identity)

    shared_account_id = uuid4()
    first_account = make_account(
        first_identity.identity_id,
        account_id=shared_account_id,
    )
    second_account = make_account(
        second_identity.identity_id,
        account_id=shared_account_id,
    )

    repositories.accounts.create(first_account)

    with pytest.raises(StorageConflictError):
        repositories.accounts.create(second_account)

    assert repositories.accounts.get(shared_account_id) == first_account
    assert repositories.accounts.get_by_identity(second_identity.identity_id) is None


@pytest.mark.parametrize(
    "case",
    [
        "non_initial_version",
        "active_status",
        "restricted_status",
        "deactivated_status",
        "updated_timestamp",
    ],
)
def test_account_creation_rejects_non_initial_account_state(
    repositories,
    case,
):
    identity = make_identity()
    repositories.identities.create(identity)

    account = make_account(identity.identity_id)

    values = {
        "identity_id": account.identity_id,
        "account_id": account.account_id,
        "status": account.status,
        "created_at": account.created_at,
        "updated_at": account.updated_at,
        "version": account.version,
        "provenance": account.provenance,
        "status_reason": account.status_reason,
        "deactivated_at": account.deactivated_at,
    }

    if case == "non_initial_version":
        values["version"] = 2

    elif case == "active_status":
        values["status"] = AccountStatus.ACTIVE

    elif case == "restricted_status":
        values["status"] = AccountStatus.RESTRICTED
        values["status_reason"] = "Restriction cannot be an initial state"

    elif case == "deactivated_status":
        deactivated_at = account.created_at + timedelta(seconds=1)
        values["status"] = AccountStatus.DEACTIVATED
        values["status_reason"] = "Deactivation cannot be an initial state"
        values["updated_at"] = deactivated_at
        values["deactivated_at"] = deactivated_at

    elif case == "updated_timestamp":
        values["updated_at"] = account.created_at + timedelta(seconds=1)

    invalid_initial_account = Account(**values)

    with pytest.raises(ValidationError):
        repositories.accounts.create(invalid_initial_account)

    assert repositories.accounts.get(account.account_id) is None


def test_transition_persists_account_and_matching_event_atomically(
    repositories,
):
    _, original = create_human_account(repositories)

    candidate, event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )

    result = repositories.accounts.transition(
        candidate,
        event,
        expected_version=original.version,
    )

    assert result == candidate
    assert repositories.accounts.get(original.account_id) == candidate
    assert repositories.accounts.get_by_identity(original.identity_id) == (candidate)
    assert repositories.accounts.get_lifecycle_events(original.account_id) == (event,)


def test_transition_rejects_stale_expected_version(repositories):
    _, original = create_human_account(repositories)

    candidate, event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )

    # Commit the transition first. The database is now at version 2.
    repositories.accounts.transition(
        candidate,
        event,
        expected_version=original.version,
    )

    # Replay the version-2 candidate using the old expected version.
    # The candidate is structurally valid, but the stored version has
    # advanced, so the repository must reject the stale write.
    with pytest.raises(StorageConflictError):
        repositories.accounts.transition(
            candidate,
            event,
            expected_version=original.version,
        )

    assert repositories.accounts.get(original.account_id) == candidate
    assert repositories.accounts.get_lifecycle_events(original.account_id) == (event,)


def test_transition_rejects_candidate_with_wrong_version(repositories):
    _, original = create_human_account(repositories)

    candidate, event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )

    with pytest.raises(ValidationError):
        repositories.accounts.transition(
            candidate,
            event,
            expected_version=original.version + 1,
        )

    assert repositories.accounts.get(original.account_id) == original
    assert repositories.accounts.get_lifecycle_events(original.account_id) == ()


def test_transition_rejects_event_for_another_account(repositories):
    _, original = create_human_account(repositories)

    candidate, event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )

    mismatched_event = AccountLifecycleEvent(
        event_id=event.event_id,
        occurred_at=event.occurred_at,
        account_id=uuid4(),
        identity_id=event.identity_id,
        initiating_principal_id=event.initiating_principal_id,
        previous_status=event.previous_status,
        new_status=event.new_status,
        reason=event.reason,
        account_version=event.account_version,
    )

    with pytest.raises(ValidationError):
        repositories.accounts.transition(
            candidate,
            mismatched_event,
            expected_version=original.version,
        )

    assert repositories.accounts.get(original.account_id) == original
    assert repositories.accounts.get_lifecycle_events(original.account_id) == ()


def test_transition_rejects_event_with_wrong_previous_status(repositories):
    _, original = create_human_account(repositories)

    candidate, event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )

    mismatched_event = AccountLifecycleEvent(
        event_id=event.event_id,
        occurred_at=event.occurred_at,
        account_id=event.account_id,
        identity_id=event.identity_id,
        initiating_principal_id=event.initiating_principal_id,
        previous_status=AccountStatus.SUSPENDED,
        new_status=event.new_status,
        reason=event.reason,
        account_version=event.account_version,
    )

    with pytest.raises(ValidationError):
        repositories.accounts.transition(
            candidate,
            mismatched_event,
            expected_version=original.version,
        )

    assert repositories.accounts.get(original.account_id) == original
    assert repositories.accounts.get_lifecycle_events(original.account_id) == ()


def test_transition_rejects_immutable_account_field_changes(repositories):
    _, original = create_human_account(repositories)

    candidate, event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )

    modified_candidate = Account(
        identity_id=candidate.identity_id,
        account_id=candidate.account_id,
        status=candidate.status,
        created_at=candidate.created_at,
        updated_at=candidate.updated_at,
        version=candidate.version,
        provenance="changed-provenance",
    )

    with pytest.raises(ValidationError):
        repositories.accounts.transition(
            modified_candidate,
            event,
            expected_version=original.version,
        )

    assert repositories.accounts.get(original.account_id) == original
    assert repositories.accounts.get_lifecycle_events(original.account_id) == ()


def test_duplicate_event_id_rolls_back_account_update(repositories):
    _, original = create_human_account(repositories)

    first_candidate, first_event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )

    repositories.accounts.transition(
        first_candidate,
        first_event,
        expected_version=original.version,
    )

    second_candidate, second_event = make_transition(
        first_candidate,
        AccountStatus.RESTRICTED,
        reason="Repeated event identifier test",
        event_id=first_event.event_id,
    )

    with pytest.raises(StorageConflictError):
        repositories.accounts.transition(
            second_candidate,
            second_event,
            expected_version=first_candidate.version,
        )

    # The account UPDATE must have been rolled back when event insertion
    # failed because the event identifier already existed.
    assert repositories.accounts.get(original.account_id) == first_candidate
    assert repositories.accounts.get_lifecycle_events(original.account_id) == (first_event,)


def test_lifecycle_events_are_returned_in_account_version_order(
    repositories,
):
    _, original = create_human_account(repositories)

    active_account, active_event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )
    repositories.accounts.transition(
        active_account,
        active_event,
        expected_version=original.version,
    )

    restricted_account, restricted_event = make_transition(
        active_account,
        AccountStatus.RESTRICTED,
        reason="Controlled restriction",
    )
    repositories.accounts.transition(
        restricted_account,
        restricted_event,
        expected_version=active_account.version,
    )

    events = repositories.accounts.get_lifecycle_events(original.account_id)

    assert events == (active_event, restricted_event)
    assert tuple(event.account_version for event in events) == (2, 3)


def test_lifecycle_events_cannot_be_updated_or_deleted(repositories):
    _, original = create_human_account(repositories)

    candidate, event = make_transition(
        original,
        AccountStatus.ACTIVE,
    )
    repositories.accounts.transition(
        candidate,
        event,
        expected_version=original.version,
    )

    connection = repositories._database.connection_or_raise()

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            UPDATE invarius_account_lifecycle_events
            SET reason = ?
            WHERE event_id = ?
            """,
            ("modified", str(event.event_id)),
        )

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            DELETE FROM invarius_account_lifecycle_events
            WHERE event_id = ?
            """,
            (str(event.event_id),),
        )

    assert repositories.accounts.get_lifecycle_events(original.account_id) == (event,)


def test_accounts_cannot_be_deleted(repositories):
    _, account = create_human_account(repositories)
    connection = repositories._database.connection_or_raise()

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            DELETE FROM invarius_accounts
            WHERE account_id = ?
            """,
            (str(account.account_id),),
        )

    assert repositories.accounts.get(account.account_id) == account


def test_repository_close_is_idempotent(repositories):
    repositories.close()
    repositories.close()

    with pytest.raises(StorageBackendError):
        repositories.identities.get(uuid4())


def test_context_manager_closes_shared_database(tmp_path):
    database_path = tmp_path / "context-manager.sqlite3"

    with SQLiteIdentityAccountRepository(database_path) as repositories:
        identity = make_identity()
        repositories.identities.create(identity)
        assert repositories.identities.get(identity.identity_id) == identity

    with pytest.raises(StorageBackendError):
        repositories.identities.get(identity.identity_id)


def test_repository_rejects_in_memory_database():
    with pytest.raises(ValidationError):
        SQLiteIdentityAccountRepository(":memory:")


@pytest.mark.parametrize(
    "timeout_seconds",
    [0, -1, float("inf"), float("nan"), True, "5"],
)
def test_repository_rejects_invalid_timeout(tmp_path, timeout_seconds):
    with pytest.raises(ValidationError):
        SQLiteIdentityAccountRepository(
            tmp_path / "invalid-timeout.sqlite3",
            timeout_seconds=timeout_seconds,
        )


def test_repository_rejects_missing_parent_directory(tmp_path):
    missing_path = tmp_path / "missing" / "identity-account.sqlite3"

    with pytest.raises(StorageBackendError):
        SQLiteIdentityAccountRepository(missing_path)
