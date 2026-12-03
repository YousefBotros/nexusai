"""Decoding for plain-text formats (TXT, CSV). Decoding is explicit, never guessed silently."""

import codecs
from dataclasses import dataclass

from nexusai.ingestion.errors import DecodingError

# cp1252 is the usual Windows fallback. Five byte values are undefined in it.
_FALLBACK = "cp1252"


@dataclass(frozen=True)
class DecodedText:
    text: str
    encoding: str
    fallback_used: bool


def decode_text(content: bytes) -> DecodedText:
    """Order: UTF-8 (BOM stripped if present), UTF-16 with a BOM, then cp1252.

    Content with NUL bytes and no UTF-16 BOM is treated as binary and rejected, because
    cp1252 would otherwise accept almost any bytes and hide the problem.
    """
    if content.startswith(codecs.BOM_UTF8):
        return DecodedText(_decode(content[3:], "utf-8"), "utf-8-bom", False)
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return DecodedText(_decode(content, "utf-16"), "utf-16", False)
    if b"\x00" in content:
        raise DecodingError("content looks binary (NUL bytes) and is not text")
    try:
        return DecodedText(content.decode("utf-8"), "utf-8", False)
    except UnicodeDecodeError:
        pass
    return DecodedText(_decode(content, _FALLBACK), _FALLBACK, True)


def _decode(data: bytes, encoding: str) -> str:
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise DecodingError(f"text is not valid {encoding} (byte offset {exc.start})") from exc
