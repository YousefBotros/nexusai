import hashlib
import io
from pathlib import Path
from uuid import uuid4

import pytest

from nexusai.storage import LocalObjectStorage, ObjectTooLargeError


def test_write_returns_generated_tenant_scoped_key_and_digest(tmp_path: Path) -> None:
    org_id = uuid4()
    content = b"nexusai document content"
    storage = LocalObjectStorage(tmp_path)

    stored = storage.write(org_id, io.BytesIO(content), max_bytes=1024)

    assert stored.key.startswith(f"{org_id}/")
    assert len(stored.key.split("/")[1]) == 32
    assert stored.size_bytes == len(content)
    assert stored.sha256 == hashlib.sha256(content).hexdigest()
    with storage.open(stored.key) as handle:
        assert handle.read() == content


def test_write_streams_multiple_chunks(tmp_path: Path) -> None:
    class ChunkedSource:
        def __init__(self) -> None:
            self.chunks = iter([b"first", b"second", b""])

        def read(self, size: int = -1) -> bytes:
            return next(self.chunks)

    storage = LocalObjectStorage(tmp_path)
    stored = storage.write(uuid4(), ChunkedSource(), max_bytes=20)  # type: ignore[arg-type]

    with storage.open(stored.key) as handle:
        assert handle.read() == b"firstsecond"


def test_oversized_stream_leaves_no_object_or_temporary_file(tmp_path: Path) -> None:
    storage = LocalObjectStorage(tmp_path)

    with pytest.raises(ObjectTooLargeError):
        storage.write(uuid4(), io.BytesIO(b"x" * 11), max_bytes=10)

    assert not [path for path in tmp_path.rglob("*") if path.is_file()]
    assert not list(tmp_path.rglob("upload-*.tmp"))


@pytest.mark.parametrize(
    "key",
    [
        "../outside",
        "/etc/passwd",
        "org/../secret",
        "org//" + "a" * 32,
        "org/./" + "a" * 32,
        "org\\\\secret",
        "not-a-uuid/" + "a" * 32,
        str(uuid4()) + "/../" + "a" * 32,
        str(uuid4()) + "/" + "A" * 32,
    ],
)
def test_open_and_delete_reject_noncanonical_keys(tmp_path: Path, key: str) -> None:
    storage = LocalObjectStorage(tmp_path)

    with pytest.raises(ValueError, match="invalid storage key"):
        storage.open(key)

    with pytest.raises(ValueError, match="invalid storage key"):
        storage.delete(key)


def test_delete_is_idempotent(tmp_path: Path) -> None:
    storage = LocalObjectStorage(tmp_path)
    stored = storage.write(uuid4(), io.BytesIO(b"content"), max_bytes=100)

    storage.delete(stored.key)
    storage.delete(stored.key)

    assert not (tmp_path / stored.key.split("/")[0]).exists()


def test_symlink_cannot_escape_storage_root(tmp_path: Path) -> None:
    storage = LocalObjectStorage(tmp_path / "root")
    outside = tmp_path / "outside"
    outside.mkdir()
    org_id = uuid4()
    storage.root.mkdir(parents=True)
    try:
        (storage.root / str(org_id)).symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not permitted on this platform")
    key = f"{org_id}/" + "a" * 32

    with pytest.raises(ValueError, match="escapes"):
        storage.open(key)
