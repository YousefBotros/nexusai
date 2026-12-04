"""Classification transition rules. The only place that decides whether a change is allowed.

Approved rules (Task 5):
  1. A reason is required, after trimming. It is capped at 500 characters.
  2. NEEDS_REVIEW is the default for unresolved documents. It can never be assigned, so a
     resolved document never returns to it. Every change therefore sets a concrete access level.
  3. The request must change something. A no-op is refused so the audit trail stays meaningful.
  4. Setting lifecycle CURRENT is refused while a CONFIRMED successor exists.
  5. Setting lifecycle SUPERSEDED requires a CONFIRMED successor, so supersession is never claimed
     without evidence.
  6. Concrete-to-concrete access changes are allowed with a reason and an audit record. They are
     a reclassification, not a promotion into searchability.

Searchability is never granted by this module. Retrieval still requires a current version, a
current lifecycle, a concrete access level and an explicit grant where needed (services/access.py).
"""

from dataclasses import dataclass

from nexusai.core.constants import AccessLevel, LifecycleStatus
from nexusai.core.exceptions import BadRequestError, ConflictError

MAX_REASON_LENGTH = 500


@dataclass(frozen=True)
class ClassificationChange:
    from_access: AccessLevel
    to_access: AccessLevel
    from_lifecycle: LifecycleStatus
    to_lifecycle: LifecycleStatus
    reason: str


def plan_change(
    *,
    current_access: str,
    current_lifecycle: str,
    new_access: AccessLevel,
    new_lifecycle: LifecycleStatus,
    reason: str,
    has_confirmed_successor: bool,
) -> ClassificationChange:
    cleaned = reason.strip()
    if not cleaned:
        raise BadRequestError("a reason is required for every classification change")
    if len(cleaned) > MAX_REASON_LENGTH:
        raise BadRequestError(f"reason must be at most {MAX_REASON_LENGTH} characters")
    if new_access is AccessLevel.NEEDS_REVIEW:
        raise BadRequestError(
            "NEEDS_REVIEW is the default for unresolved documents and cannot be assigned"
        )
    if new_access.value == current_access and new_lifecycle.value == current_lifecycle:
        raise BadRequestError("no change requested")
    if new_lifecycle is LifecycleStatus.CURRENT and has_confirmed_successor:
        raise ConflictError("a confirmed successor exists, so the document cannot be CURRENT")
    if new_lifecycle is LifecycleStatus.SUPERSEDED and not has_confirmed_successor:
        raise ConflictError("SUPERSEDED requires a confirmed successor edge")
    return ClassificationChange(
        from_access=AccessLevel(current_access),
        to_access=new_access,
        from_lifecycle=LifecycleStatus(current_lifecycle),
        to_lifecycle=new_lifecycle,
        reason=cleaned,
    )
