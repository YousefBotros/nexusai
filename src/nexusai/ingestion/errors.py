"""Explicit parsing errors. Messages never contain document content."""


class ParseError(Exception):
    """Base class. `code` is stable and safe to expose to API clients."""

    code: str = "parse_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.filename: str | None = None  # set by the registry, which knows the file name


class UnsupportedFormatError(ParseError):
    code = "unsupported_format"


class MalformedDocumentError(ParseError):
    code = "malformed_document"


class EncryptedDocumentError(ParseError):
    code = "encrypted_document"


class DecodingError(ParseError):
    code = "decoding_failed"


class EmptyDocumentError(ParseError):
    """Parsed successfully, but no content could be extracted (for example a scanned PDF)."""

    code = "empty_document"


class FileTooLargeError(ParseError):
    code = "file_too_large"


class ArchiveLimitError(ParseError):
    """A DOCX package exceeded entry, size or compression-ratio limits (possible zip bomb)."""

    code = "archive_limit_exceeded"


class InvalidFilenameError(ParseError):
    code = "invalid_filename"
