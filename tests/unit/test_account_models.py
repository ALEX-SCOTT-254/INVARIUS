"""Unit tests for the INVARIUS account domain model."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from backend.app.accounts.models import Account, AccountStatus

CREATED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
IDENTITY_ID = uuid4()


class TestAccountDefaults:
    def test_creates_account_with_valid_defaults(self) -> None:
        account = Account(identity_id=IDENTITY_ID)

        assert account.identity_id == IDENTITY_ID
        assert account.status == AccountStatus.PENDING_VERIFICATION
        assert account.version == 1
        assert account.provenance == "invarius"
        assert account.created_at.tzinfo == UTC
        assert account.updated_at == account.created_at
        assert account.status_reason is None
        assert account.deactivated_at is None

    def test_default_creation_and_update_timestamps_match(self) -> None:
        account = Account(identity_id=IDENTITY_ID)

        assert account.created_at == account.updated_at

    def test_explicit_none_update_timestamp_uses_creation_timestamp(self) -> None:
        account = Account(
            identity_id=IDENTITY_ID,
            created_at=CREATED_AT,
            updated_at=None,
        )

        assert account.updated_at == CREATED_AT

    def test_normalizes_timestamps_to_utc(self) -> None:
        local_created = datetime.fromisoformat("2026-01-01T15:00:00+03:00")
        local_updated = datetime.fromisoformat("2026-01-01T16:00:00+03:00")

        account = Account(
            identity_id=IDENTITY_ID,
            created_at=local_created,
            updated_at=local_updated,
        )

        assert account.created_at == datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        assert account.updated_at == datetime(2026, 1, 1, 13, 0, tzinfo=UTC)

    def test_account_is_immutable(self) -> None:
        account = Account(identity_id=IDENTITY_ID)

        with pytest.raises(FrozenInstanceError):
            account.version = 2  # type: ignore[misc]


class TestAccountIdentityAndVersionValidation:
    def test_rejects_non_uuid_identity_id(self) -> None:
        with pytest.raises(TypeError, match="identity_id"):
            Account(identity_id="not-a-uuid")  # type: ignore[arg-type]

    def test_rejects_non_uuid_account_id(self) -> None:
        with pytest.raises(TypeError, match="account_id"):
            Account(
                identity_id=IDENTITY_ID,
                account_id="not-a-uuid",  # type: ignore[arg-type]
            )

    def test_rejects_invalid_status(self) -> None:
        with pytest.raises(TypeError, match="status"):
            Account(
                identity_id=IDENTITY_ID,
                status="active",  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("version", [0, -1])
    def test_rejects_non_positive_version(self, version: int) -> None:
        with pytest.raises(ValueError, match="version must be positive"):
            Account(identity_id=IDENTITY_ID, version=version)

    @pytest.mark.parametrize("version", [True, 1.5, "1"])
    def test_rejects_non_integer_version(self, version: object) -> None:
        with pytest.raises(TypeError, match="version"):
            Account(
                identity_id=IDENTITY_ID,
                version=version,  # type: ignore[arg-type]
            )


class TestAccountTimestampValidation:
    def test_rejects_naive_creation_timestamp(self) -> None:
        with pytest.raises(ValueError, match="created_at must be timezone-aware"):
            Account(
                identity_id=IDENTITY_ID,
                created_at=datetime(2026, 1, 1),
            )

    def test_rejects_non_datetime_creation_timestamp(self) -> None:
        with pytest.raises(TypeError, match="created_at"):
            Account(
                identity_id=IDENTITY_ID,
                created_at="2026-01-01",  # type: ignore[arg-type]
            )

    def test_rejects_naive_update_timestamp(self) -> None:
        with pytest.raises(ValueError, match="updated_at must be timezone-aware"):
            Account(
                identity_id=IDENTITY_ID,
                created_at=CREATED_AT,
                updated_at=datetime(2026, 1, 1, 13, 0),
            )

    def test_rejects_update_timestamp_before_creation(self) -> None:
        with pytest.raises(ValueError, match="updated_at cannot precede created_at"):
            Account(
                identity_id=IDENTITY_ID,
                created_at=CREATED_AT,
                updated_at=CREATED_AT - timedelta(seconds=1),
            )


class TestAccountProvenanceValidation:
    @pytest.mark.parametrize("provenance", ["", " ", "\t"])
    def test_rejects_empty_provenance(self, provenance: str) -> None:
        with pytest.raises(ValueError, match="provenance"):
            Account(identity_id=IDENTITY_ID, provenance=provenance)

    def test_rejects_non_string_provenance(self) -> None:
        with pytest.raises(ValueError, match="provenance"):
            Account(
                identity_id=IDENTITY_ID,
                provenance=123,  # type: ignore[arg-type]
            )

    def test_rejects_overlong_provenance(self) -> None:
        with pytest.raises(ValueError, match="128 characters"):
            Account(identity_id=IDENTITY_ID, provenance="x" * 129)


class TestAccountStatusReasonValidation:
    @pytest.mark.parametrize(
        "status",
        [
            AccountStatus.RESTRICTED,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        ],
    )
    def test_restricted_suspended_and_deactivated_require_reason(
        self,
        status: AccountStatus,
    ) -> None:
        with pytest.raises(ValueError, match="require a status_reason"):
            Account(
                identity_id=IDENTITY_ID,
                status=status,
                status_reason=None,
                deactivated_at=CREATED_AT if status == AccountStatus.DEACTIVATED else None,
            )

    @pytest.mark.parametrize(
        "status",
        [
            AccountStatus.PENDING_VERIFICATION,
            AccountStatus.ACTIVE,
        ],
    )
    def test_pending_and_active_reject_status_reason(
        self,
        status: AccountStatus,
    ) -> None:
        with pytest.raises(ValueError, match="cannot have a status_reason"):
            Account(
                identity_id=IDENTITY_ID,
                status=status,
                status_reason="not permitted",
            )

    def test_normalizes_status_reason(self) -> None:
        account = Account(
            identity_id=IDENTITY_ID,
            status=AccountStatus.SUSPENDED,
            status_reason="  security review  ",
        )

        assert account.status_reason == "security review"

    def test_rejects_blank_status_reason(self) -> None:
        with pytest.raises(ValueError, match="non-empty string"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.SUSPENDED,
                status_reason="   ",
            )

    def test_rejects_non_string_status_reason(self) -> None:
        with pytest.raises(TypeError, match="status_reason"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.SUSPENDED,
                status_reason=123,  # type: ignore[arg-type]
            )

    def test_rejects_overlong_status_reason(self) -> None:
        with pytest.raises(ValueError, match="512 characters"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.SUSPENDED,
                status_reason="x" * 513,
            )


class TestAccountDeactivationValidation:
    def test_accepts_valid_deactivated_account(self) -> None:
        deactivated_at = CREATED_AT + timedelta(hours=1)

        account = Account(
            identity_id=IDENTITY_ID,
            status=AccountStatus.DEACTIVATED,
            created_at=CREATED_AT,
            updated_at=deactivated_at,
            status_reason="User requested deactivation",
            deactivated_at=deactivated_at,
        )

        assert account.status == AccountStatus.DEACTIVATED
        assert account.deactivated_at == deactivated_at
        assert account.updated_at == deactivated_at

    def test_requires_deactivated_timestamp(self) -> None:
        with pytest.raises(ValueError, match="require deactivated_at"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.DEACTIVATED,
                created_at=CREATED_AT,
                updated_at=CREATED_AT + timedelta(hours=1),
                status_reason="User requested deactivation",
            )

    def test_rejects_deactivated_timestamp_for_active_account(self) -> None:
        with pytest.raises(ValueError, match="only valid for deactivated accounts"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.ACTIVE,
                created_at=CREATED_AT,
                updated_at=CREATED_AT + timedelta(hours=1),
                deactivated_at=CREATED_AT + timedelta(minutes=30),
            )

    def test_rejects_deactivated_timestamp_before_creation(self) -> None:
        with pytest.raises(ValueError, match="between created_at and updated_at"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.DEACTIVATED,
                created_at=CREATED_AT,
                updated_at=CREATED_AT + timedelta(hours=1),
                status_reason="User requested deactivation",
                deactivated_at=CREATED_AT - timedelta(seconds=1),
            )

    def test_rejects_deactivated_timestamp_after_update(self) -> None:
        with pytest.raises(ValueError, match="between created_at and updated_at"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.DEACTIVATED,
                created_at=CREATED_AT,
                updated_at=CREATED_AT + timedelta(hours=1),
                status_reason="User requested deactivation",
                deactivated_at=CREATED_AT + timedelta(hours=2),
            )

    def test_requires_deactivated_timestamp_to_match_update_timestamp(self) -> None:
        with pytest.raises(ValueError, match="must match updated_at"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.DEACTIVATED,
                created_at=CREATED_AT,
                updated_at=CREATED_AT + timedelta(hours=2),
                status_reason="User requested deactivation",
                deactivated_at=CREATED_AT + timedelta(hours=1),
            )

    def test_rejects_naive_deactivated_timestamp(self) -> None:
        with pytest.raises(ValueError, match="deactivated_at must be timezone-aware"):
            Account(
                identity_id=IDENTITY_ID,
                status=AccountStatus.DEACTIVATED,
                created_at=CREATED_AT,
                updated_at=CREATED_AT + timedelta(hours=1),
                status_reason="User requested deactivation",
                deactivated_at=datetime(2026, 1, 1, 13, 0),
            )
