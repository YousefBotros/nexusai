"""Pure transition rules. The API and the service both call plan_change, so these tests are the
single authority on what a classification change may do."""

import pytest

from nexusai.core.constants import AccessLevel, LifecycleStatus
from nexusai.core.exceptions import BadRequestError, ConflictError
from nexusai.services.classification import plan_change


def change(
    *,
    access: str = "NEEDS_REVIEW",
    lifecycle: str = "UNDETERMINED",
    new_access: AccessLevel = AccessLevel.ALL_EMPLOYEES,
    new_lifecycle: LifecycleStatus = LifecycleStatus.UNDETERMINED,
    reason: str = "Reviewed by the policy owner",
    successor: bool = False,
):  # type: ignore[no-untyped-def]
    return plan_change(
        current_access=access,
        current_lifecycle=lifecycle,
        new_access=new_access,
        new_lifecycle=new_lifecycle,
        reason=reason,
        has_confirmed_successor=successor,
    )


def test_needs_review_resolves_to_a_concrete_level_with_a_reason() -> None:
    result = change(new_lifecycle=LifecycleStatus.CURRENT)
    assert result.from_access is AccessLevel.NEEDS_REVIEW
    assert result.to_access is AccessLevel.ALL_EMPLOYEES
    assert result.to_lifecycle is LifecycleStatus.CURRENT


@pytest.mark.parametrize("reason", ["", "   ", "\n\t"])
def test_a_blank_reason_is_refused(reason: str) -> None:
    with pytest.raises(BadRequestError, match="reason is required"):
        change(reason=reason)


def test_a_reason_over_500_characters_is_refused() -> None:
    with pytest.raises(BadRequestError, match="at most 500"):
        change(reason="x" * 501)


def test_reason_is_trimmed_before_it_is_recorded() -> None:
    assert change(reason="   Approved by CISO   ").reason == "Approved by CISO"


def test_needs_review_can_never_be_assigned() -> None:
    with pytest.raises(BadRequestError, match="cannot be assigned"):
        change(access="ALL_EMPLOYEES", new_access=AccessLevel.NEEDS_REVIEW)


def test_a_resolved_document_cannot_return_to_needs_review() -> None:
    with pytest.raises(BadRequestError, match="cannot be assigned"):
        change(access="ROLE_RESTRICTED", new_access=AccessLevel.NEEDS_REVIEW)


def test_a_no_op_is_refused() -> None:
    with pytest.raises(BadRequestError, match="no change"):
        change(
            access="ALL_EMPLOYEES",
            lifecycle="CURRENT",
            new_access=AccessLevel.ALL_EMPLOYEES,
            new_lifecycle=LifecycleStatus.CURRENT,
        )


def test_concrete_to_concrete_reclassification_is_allowed_with_a_reason() -> None:
    result = change(
        access="ROLE_RESTRICTED",
        lifecycle="CURRENT",
        new_access=AccessLevel.NAMED_RESTRICTED,
        new_lifecycle=LifecycleStatus.CURRENT,
    )
    assert result.from_access is AccessLevel.ROLE_RESTRICTED
    assert result.to_access is AccessLevel.NAMED_RESTRICTED


def test_current_is_refused_while_a_confirmed_successor_exists() -> None:
    with pytest.raises(ConflictError, match="cannot be CURRENT"):
        change(new_lifecycle=LifecycleStatus.CURRENT, successor=True)


def test_superseded_requires_a_confirmed_successor() -> None:
    with pytest.raises(ConflictError, match="requires a confirmed successor"):
        change(lifecycle="CURRENT", new_lifecycle=LifecycleStatus.SUPERSEDED, successor=False)


def test_superseded_is_allowed_with_a_confirmed_successor() -> None:
    result = change(
        lifecycle="CURRENT",
        new_lifecycle=LifecycleStatus.SUPERSEDED,
        successor=True,
    )
    assert result.to_lifecycle is LifecycleStatus.SUPERSEDED


@pytest.mark.parametrize("target", [LifecycleStatus.UNDETERMINED, LifecycleStatus.DRAFT])
def test_other_lifecycle_targets_need_no_successor(target: LifecycleStatus) -> None:
    result = change(lifecycle="CURRENT", new_lifecycle=target)
    assert result.to_lifecycle is target
