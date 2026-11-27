"""Account lifecycle transition policy for INVARIUS."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from backend.app.accounts.models import Account, AccountStatus


class TransitionRequirement(StrEnum):
    """Trusted checks required before a transition can be committed."""

    TRUSTED_ACTOR_CONTEXT = "trusted_actor_context"
    AUTHORIZATION = "authorization"
    FRESH_VERIFICATION = "fresh_verification"
    ORIGINAL_REASON_RESOLVED = "original_reason_resolved"


@dataclass(frozen=True, slots=True)
class AccountTransitionPlan:
    """Proposed account transition; not evidence of a committed operation."""

    account: Account
    previous_status: AccountStatus
    target_status: AccountStatus
    changed: bool
    requirements: frozenset[TransitionRequirement]


_ALLOWED_TRANSITIONS: dict[AccountStatus, frozenset[AccountStatus]] = {
    AccountStatus.PENDING_VERIFICATION: frozenset(
        {
            AccountStatus.ACTIVE,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        }
    ),
    AccountStatus.ACTIVE: frozenset(
        {
            AccountStatus.RESTRICTED,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        }
    ),
    AccountStatus.RESTRICTED: frozenset(
        {
            AccountStatus.ACTIVE,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        }
    ),
    AccountStatus.SUSPENDED: frozenset(
        {
            AccountStatus.ACTIVE,
            AccountStatus.RESTRICTED,
            AccountStatus.DEACTIVATED,
        }
    ),
    AccountStatus.DEACTIVATED: frozenset(
        {
            AccountStatus.ACTIVE,
        }
    ),
}


_REASON_REQUIRED = frozenset(
    {
        AccountStatus.RESTRICTED,
        AccountStatus.SUSPENDED,
        AccountStatus.DEACTIVATED,
    }
)


def _normalize_reason(reason: str | None) -> str | None:
    """Validate and normalize a transition reason."""
    if reason is None:
        return None

    if not isinstance(reason, str):
        raise TypeError("reason must be a string or None")

    normalized = reason.strip()

    if not normalized:
        raise ValueError("reason must not be empty")

    if len(normalized) > 512:
        raise ValueError("reason must not exceed 512 characters")

    return normalized


def _normalize_timestamp(value: datetime | None) -> datetime:
    """Validate a transition timestamp and normalize it to UTC."""
    timestamp = datetime.now(UTC) if value is None else value

    if not isinstance(timestamp, datetime):
        raise TypeError("occurred_at must be a datetime")

    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("occurred_at must be timezone-aware")

    try:
        return timestamp.astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        raise ValueError("occurred_at cannot be represented in UTC") from exc


def plan_account_transition(
    account: Account,
    target_status: AccountStatus,
    *,
    reason: str | None = None,
    occurred_at: datetime | None = None,
) -> AccountTransitionPlan:
    """Validate and construct a proposed account lifecycle transition.

    This function performs domain-policy validation only.

    It does not authenticate the initiating actor, establish trusted
    verification, authorize the operation, persist the account, or record
    a lifecycle event. A returned plan must not be treated as a committed
    transition.

    Same-state requests are idempotent no-ops. They do not change the
    account version or produce lifecycle-event requirements.
    """
    if not isinstance(account, Account):
        raise TypeError("account must be an Account")

    if not isinstance(target_status, AccountStatus):
        raise TypeError("target_status must be an AccountStatus")

    current_status = account.status

    if current_status == target_status:
        return AccountTransitionPlan(
            account=account,
            previous_status=current_status,
            target_status=target_status,
            changed=False,
            requirements=frozenset(),
        )

    if target_status not in _ALLOWED_TRANSITIONS[current_status]:
        raise ValueError(
            f"Transition from {current_status.value} to {target_status.value} is not permitted"
        )

    normalized_reason = _normalize_reason(reason)

    if target_status in _REASON_REQUIRED and normalized_reason is None:
        raise ValueError(f"{target_status.value} transitions require a documented reason")

    if target_status not in _REASON_REQUIRED and normalized_reason is not None:
        raise ValueError(f"{target_status.value} transitions cannot have a status reason")

    timestamp = _normalize_timestamp(occurred_at)

    current_updated_at = account.updated_at

    if current_updated_at is None:
        raise ValueError("The account update timestamp is missing.")

    if timestamp < current_updated_at:
        raise ValueError("occurred_at cannot precede the current account update")

    requirements = {
        TransitionRequirement.TRUSTED_ACTOR_CONTEXT,
        TransitionRequirement.AUTHORIZATION,
    }

    if target_status == AccountStatus.ACTIVE:
        requirements.add(TransitionRequirement.FRESH_VERIFICATION)

        if current_status in {
            AccountStatus.RESTRICTED,
            AccountStatus.SUSPENDED,
            AccountStatus.DEACTIVATED,
        }:
            requirements.add(TransitionRequirement.ORIGINAL_REASON_RESOLVED)

    next_account = Account(
        identity_id=account.identity_id,
        account_id=account.account_id,
        status=target_status,
        created_at=account.created_at,
        updated_at=timestamp,
        version=account.version + 1,
        provenance=account.provenance,
        status_reason=normalized_reason,
        deactivated_at=(timestamp if target_status == AccountStatus.DEACTIVATED else None),
    )

    return AccountTransitionPlan(
        account=next_account,
        previous_status=current_status,
        target_status=target_status,
        changed=True,
        requirements=frozenset(requirements),
    )
