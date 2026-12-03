"""Text cleaning and normalization (Phase 2, Task 4). Input and output are ParsedDocument."""

from nexusai.ingestion.cleaning.config import DEFAULT_CONFIG, CleaningConfig
from nexusai.ingestion.cleaning.normalize import normalize_cell, normalize_text
from nexusai.ingestion.cleaning.pipeline import clean_document
from nexusai.ingestion.cleaning.report import CleaningAction, CleaningResult

__all__ = [
    "DEFAULT_CONFIG",
    "CleaningAction",
    "CleaningConfig",
    "CleaningResult",
    "clean_document",
    "normalize_cell",
    "normalize_text",
]
