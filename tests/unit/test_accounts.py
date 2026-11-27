"""Focused tests for the M3.1 account domain model."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from backend.app.accounts.models import Account, AccountStatus


class TestAccount:
    def test_creates_pending_account_with_valid_defaults(self) -> None:
        account = Account(identity_id=uuid4())

        assert account.account_id is not None
        assert account.status == AccountStatus.PENDING_VERIFICATION
        assert account.version == 1
        assert account.provenance == "invarius"
        assert account.created_at.tzinfo == UTC
        assert account.updated_at.tzinfo == UTC
        assert account.deactivated_at is None

    def test_rejects_non_uuid_identity_id(self) -> None:
        with pytest.raises(TypeError, match="identity_id"):
            Account(identity_id="invalid")  # type: ignore[arg-type]

    def test_rejects_invalid_status(self) -> None:
        with pytest.raises(TypeError, match="status"):
            Account(
                identity_id=uuid4(),
                status="active",  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("version", [True, 1.5, "1"])
    def test_rejects_non_integer_version(self, version: object) -> None:
        with pytest.raises(TypeError, match="version"):
            Account(identity_id=uuid4(), version=version)  # type: ignore[arg-type]

    def test_rejects_non_positive_version(self) -> None:
        with pytest.raises(ValueError, match="positive"):
            Account(identity_id=uuid4(), version=0)

    def test_rejects_naive_timestamp(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            Account(
                identity_id=uuid4(),
                created_at=datetime(2026, 1, 1),
            )

    def test_rejects_updated_timestamp_before_creation(self) -> None:
        created_at = datetime(2026, 1, 2, tzinfo=UTC)
        updated_at = created_at - timedelta(seconds=1)

        with pytest.raises(ValueError, match="updated_at"):
            Account(
                identity_id=uuid4(),
                created_at=created_at,
                updated_at=updated_at,
            )

    @pytest.mark.parametrize(
        "status",
        [
            AccountStatus.RESTRICTED,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        ],
    )
    def test_requires_reason_for_restricted_suspended_and_deactivated(
        self,
        status: AccountStatus,
    ) -> None:
        with pytest.raises(ValueError, match="status_reason"):
            Account(
                identity_id=uuid4(),
                status=status,
            )

    def test_deactivated_account_requires_deactivation_timestamp(self) -> None:
        with pytest.raises(ValueError, match="deactivated_at"):
            Account(
                identity_id=uuid4(),
                status=AccountStatus.DEACTIVATED,
                status_reason="Requested deactivation",
            )

    def test_deactivated_account_accepts_consistent_timestamp(self) -> None:
        now = datetime.now(UTC)

        account = Account(
            identity_id=uuid4(),
            status=AccountStatus.DEACTIVATED,
            status_reason="Requested deactivation",
            created_at=now,
            updated_at=now,
            deactivated_at=now,
        )

        assert account.deactivated_at == now

    def test_active_account_cannot_have_deactivation_timestamp(self) -> None:
        now = datetime.now(UTC)

        with pytest.raises(ValueError, match="only valid"):
            Account(
                identity_id=uuid4(),
                created_at=now,
                updated_at=now,
                deactivated_at=now,
            )

    def test_account_is_immutable(self) -> None:
        account = Account(identity_id=uuid4())

        with pytest.raises(FrozenInstanceError):
            account.version = 2  # type: ignore[misc]
