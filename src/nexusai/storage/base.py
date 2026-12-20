"""Storage interfaces shared by document services and storage backends."""

from dataclasses import dataclass
from typing import BinaryIO, Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class StoredObject:
    """Metadata returned after an object has been durably written."""

    key: str
    size_bytes: int
    sha256: str


class ObjectTooLargeError(Exception):
    """Raised when an incoming object exceeds its configured byte limit."""


class ObjectStorage(Protocol):
    """Minimal interface required by the document upload service."""

    def write(self, org_id: UUID, source: BinaryIO, *, max_bytes: int) -> StoredObject:
        """Stream an object into storage and return its generated key and digest."""

    def open(self, key: str) -> BinaryIO:
        """Open a stored object for binary reading."""

    def delete(self, key: str) -> None:
        """Delete a stored object; deleting a missing key is harmless."""
