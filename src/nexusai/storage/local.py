"""Filesystem-backed object storage with generated, tenant-scoped keys."""

import hashlib
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from uuid import UUID, uuid4

from nexusai.storage.base import ObjectTooLargeError, StoredObject

_CHUNK_SIZE = 1024 * 1024
_OBJECT_NAME = re.compile(r"^[0-9a-f]{32}$")


class LocalObjectStorage:
    """Store objects below a fixed root without using client-supplied path components."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.temp_root = self.root / ".tmp"

    def _path_for_key(self, key: str) -> Path:
        """Resolve only canonical `<org UUID>/<32 lowercase hex>` object keys."""
        if not isinstance(key, str) or "\\" in key or "\x00" in key:
            raise ValueError("invalid storage key")
        relative = PurePosixPath(key)
        parts = relative.parts
        if (
            relative.is_absolute()
            or len(parts) != 2
            or any(part in {"", ".", ".."} for part in parts)
            or not _OBJECT_NAME.fullmatch(parts[1])
        ):
            raise ValueError("invalid storage key")
        try:
            org_id = UUID(parts[0])
        except ValueError as exc:
            raise ValueError("invalid storage key") from exc
        if str(org_id) != parts[0] or key != f"{parts[0]}/{parts[1]}":
            raise ValueError("invalid storage key")

        candidate = (self.root / parts[0] / parts[1]).resolve()
        if not candidate.is_relative_to(self.root):
            raise ValueError("storage key escapes the storage root")
        return candidate

    def write(self, org_id: UUID, source: BinaryIO, *, max_bytes: int) -> StoredObject:
        if max_bytes < 0:
            raise ValueError("max_bytes must not be negative")

        key = f"{org_id}/{uuid4().hex}"
        destination = self._path_for_key(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        self.temp_root.mkdir(parents=True, exist_ok=True)
        temporary_root = self.temp_root.resolve()
        if not temporary_root.is_relative_to(self.root):
            raise ValueError("temporary storage directory escapes the storage root")

        temporary_path: Path | None = None
        digest = hashlib.sha256()
        size = 0
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=temporary_root, prefix="upload-", suffix=".tmp", delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                while chunk := source.read(_CHUNK_SIZE):
                    if not isinstance(chunk, bytes):
                        raise TypeError("storage source must return bytes")
                    size += len(chunk)
                    if size > max_bytes:
                        raise ObjectTooLargeError(
                            f"object exceeds the configured limit of {max_bytes} bytes"
                        )
                    digest.update(chunk)
                    temporary.write(chunk)
                temporary.flush()
                os.fsync(temporary.fileno())

            os.replace(temporary_path, destination)
            temporary_path = None
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

        return StoredObject(key=key, size_bytes=size, sha256=digest.hexdigest())

    def open(self, key: str) -> BinaryIO:
        return self._path_for_key(key).open("rb")

    def delete(self, key: str) -> None:
        path = self._path_for_key(key)
        path.unlink(missing_ok=True)
        parent = path.parent
        with suppress(OSError):
            parent = path.parent
            with suppress(OSError):
                parent.rmdir()
