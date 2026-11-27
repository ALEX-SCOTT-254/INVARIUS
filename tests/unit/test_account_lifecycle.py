"""Tests for account lifecycle transition policy."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from backend.app.accounts.lifecycle import (
    TransitionRequirement,
    plan_account_transition,
)
from backend.app.accounts.models import Account, AccountStatus

CREATED_AT = datetime(2026, 1, 1, tzinfo=UTC)
UPDATED_AT = CREATED_AT + timedelta(days=1)
TRANSITION_AT = CREATED_AT + timedelta(days=2)


def make_account(status: AccountStatus) -> Account:
    """Build an account in a requested valid lifecycle state."""
    reason = (
        "Existing documented status reason"
        if status
        in {
            AccountStatus.RESTRICTED,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        }
        else None
    )

    return Account(
        identity_id=uuid4(),
        status=status,
        created_at=CREATED_AT,
        updated_at=UPDATED_AT,
        version=4,
        status_reason=reason,
        deactivated_at=(UPDATED_AT if status == AccountStatus.DEACTIVATED else None),
    )


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (AccountStatus.PENDING_VERIFICATION, AccountStatus.ACTIVE),
        (AccountStatus.PENDING_VERIFICATION, AccountStatus.SUSPENDED),
        (AccountStatus.PENDING_VERIFICATION, AccountStatus.DEACTIVATED),
        (AccountStatus.ACTIVE, AccountStatus.RESTRICTED),
        (AccountStatus.ACTIVE, AccountStatus.SUSPENDED),
        (AccountStatus.ACTIVE, AccountStatus.DEACTIVATED),
        (AccountStatus.RESTRICTED, AccountStatus.ACTIVE),
        (AccountStatus.RESTRICTED, AccountStatus.SUSPENDED),
        (AccountStatus.RESTRICTED, AccountStatus.DEACTIVATED),
        (AccountStatus.SUSPENDED, AccountStatus.ACTIVE),
        (AccountStatus.SUSPENDED, AccountStatus.RESTRICTED),
        (AccountStatus.SUSPENDED, AccountStatus.DEACTIVATED),
        (AccountStatus.DEACTIVATED, AccountStatus.ACTIVE),
    ],
)
def test_approved_transitions_produce_next_version(
    current: AccountStatus,
    target: AccountStatus,
) -> None:
    account = make_account(current)
    reason = (
        "Documented transition reason"
        if target
        in {
            AccountStatus.RESTRICTED,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        }
        else None
    )

    plan = plan_account_transition(
        account,
        target,
        reason=reason,
        occurred_at=TRANSITION_AT,
    )

    assert plan.changed
    assert plan.previous_status == current
    assert plan.target_status == target
    assert plan.account.status == target
    assert plan.account.version == account.version + 1
    assert plan.account.identity_id == account.identity_id
    assert plan.account.account_id == account.account_id
    assert TransitionRequirement.AUTHORIZATION in plan.requirements
    assert TransitionRequirement.TRUSTED_ACTOR_CONTEXT in plan.requirements


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (AccountStatus.PENDING_VERIFICATION, AccountStatus.RESTRICTED),
        (AccountStatus.ACTIVE, AccountStatus.PENDING_VERIFICATION),
        (AccountStatus.RESTRICTED, AccountStatus.PENDING_VERIFICATION),
        (AccountStatus.SUSPENDED, AccountStatus.PENDING_VERIFICATION),
        (AccountStatus.DEACTIVATED, AccountStatus.SUSPENDED),
    ],
)
def test_unapproved_transitions_are_rejected(
    current: AccountStatus,
    target: AccountStatus,
) -> None:
    account = make_account(current)

    with pytest.raises(ValueError, match="not permitted"):
        plan_account_transition(
            account,
            target,
            reason="Transition reason",
            occurred_at=TRANSITION_AT,
        )


@pytest.mark.parametrize(
    "status",
    list(AccountStatus),
)
def test_same_state_transition_is_idempotent(
    status: AccountStatus,
) -> None:
    account = make_account(status)

    plan = plan_account_transition(account, status)

    assert not plan.changed
    assert plan.account is account
    assert plan.account.version == account.version
    assert plan.requirements == frozenset()


def test_restricted_transition_requires_reason() -> None:
    account = make_account(AccountStatus.ACTIVE)

    with pytest.raises(ValueError, match="require a documented reason"):
        plan_account_transition(
            account,
            AccountStatus.RESTRICTED,
            occurred_at=TRANSITION_AT,
        )


def test_active_transition_rejects_status_reason() -> None:
    account = make_account(AccountStatus.PENDING_VERIFICATION)

    with pytest.raises(ValueError, match="cannot have a status reason"):
        plan_account_transition(
            account,
            AccountStatus.ACTIVE,
            reason="Unnecessary reason",
            occurred_at=TRANSITION_AT,
        )


def test_transition_reason_is_normalized() -> None:
    account = make_account(AccountStatus.ACTIVE)

    plan = plan_account_transition(
        account,
        AccountStatus.RESTRICTED,
        reason="  Security review  ",
        occurred_at=TRANSITION_AT,
    )

    assert plan.account.status_reason == "Security review"


def test_deactivation_sets_deactivation_timestamp() -> None:
    account = make_account(AccountStatus.ACTIVE)

    plan = plan_account_transition(
        account,
        AccountStatus.DEACTIVATED,
        reason="Account closure requested",
        occurred_at=TRANSITION_AT,
    )

    assert plan.account.deactivated_at == TRANSITION_AT


@pytest.mark.parametrize(
    "current",
    [
        AccountStatus.RESTRICTED,
        AccountStatus.SUSPENDED,
        AccountStatus.DEACTIVATED,
    ],
)
def test_reactivation_requires_additional_trusted_checks(
    current: AccountStatus,
) -> None:
    account = make_account(current)

    plan = plan_account_transition(
        account,
        AccountStatus.ACTIVE,
        occurred_at=TRANSITION_AT,
    )

    assert TransitionRequirement.FRESH_VERIFICATION in plan.requirements
    assert TransitionRequirement.ORIGINAL_REASON_RESOLVED in plan.requirements
    assert plan.account.status_reason is None
    assert plan.account.deactivated_at is None


def test_pending_activation_requires_verification() -> None:
    account = make_account(AccountStatus.PENDING_VERIFICATION)

    plan = plan_account_transition(
        account,
        AccountStatus.ACTIVE,
        occurred_at=TRANSITION_AT,
    )

    assert TransitionRequirement.FRESH_VERIFICATION in plan.requirements
    assert TransitionRequirement.ORIGINAL_REASON_RESOLVED not in plan.requirements


def test_transition_rejects_stale_timestamp() -> None:
    account = make_account(AccountStatus.ACTIVE)

    with pytest.raises(ValueError, match="cannot precede"):
        plan_account_transition(
            account,
            AccountStatus.SUSPENDED,
            reason="Security review",
            occurred_at=CREATED_AT,
        )


def test_transition_rejects_naive_timestamp() -> None:
    account = make_account(AccountStatus.ACTIVE)

    with pytest.raises(ValueError, match="timezone-aware"):
        plan_account_transition(
            account,
            AccountStatus.SUSPENDED,
            reason="Security review",
            occurred_at=datetime(2026, 1, 3),
        )


def test_transition_rejects_empty_reason() -> None:
    account = make_account(AccountStatus.ACTIVE)

    with pytest.raises(ValueError, match="must not be empty"):
        plan_account_transition(
            account,
            AccountStatus.SUSPENDED,
            reason="   ",
            occurred_at=TRANSITION_AT,
        )
