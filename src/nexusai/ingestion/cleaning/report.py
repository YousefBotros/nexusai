"""What cleaning changed. Every removal is reported, so nothing disappears silently."""

from dataclasses import dataclass
from typing import Literal

from nexusai.ingestion.models import ParsedDocument

ActionKind = Literal["header_removed", "footer_removed", "hyphen_joined", "block_dropped"]


@dataclass(frozen=True)
class CleaningAction:
    kind: ActionKind
    page: int | None
    before: str
    after: str | None = None


@dataclass(frozen=True)
class CleaningResult:
    document: ParsedDocument
    actions: tuple[CleaningAction, ...]
