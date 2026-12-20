"""The parser contract. A parser turns bytes into a ParsedDocument and nothing else.

Parsers take bytes, not paths, so they can be tested without a filesystem and reused once
Task 4 introduces a storage abstraction. They do no cleaning, chunking or I/O.
"""

from typing import Protocol

from nexusai.core.constants import FileType
from nexusai.ingestion.models import ParsedDocument


class DocumentParser(Protocol):
    file_type: FileType

    def parse(self, content: bytes) -> ParsedDocument:
        """Raise a ParseError subclass on failure; never return partial content silently."""
        ...
