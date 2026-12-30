"""Domain errors — framework-free exceptions used across all layers."""

from __future__ import annotations


class ConfigurationError(Exception):
    """Required configuration is missing or invalid."""


class SourceAuthenticationError(Exception):
    """Upstream source rejected credentials (HTTP 401 or 403)."""


class SourceTransportError(Exception):
    """Upstream source transport failed after bounded retries."""


class UnsupportedResourceError(SourceTransportError):
    """An optional provider resource is unavailable."""


class SourcePayloadError(Exception):
    """A single provider record is malformed.

    Carries ``external_id`` so callers can tie the error to the
    offending record while continuing to process the page. The
    ``external_id`` is included in the string representation so
    log lines and user-facing messages carry it.
    """

    def __init__(self, message: str, *, external_id: str | None = None) -> None:
        if external_id is not None:
            full_message = f"{message} (external_id={external_id})"
        else:
            full_message = message
        super().__init__(full_message)
        self.external_id: str | None = external_id


class NotFoundError(Exception):
    """A requested entity was not found in storage."""


class ConflictError(Exception):
    """An optimistic-concurrency version check failed."""


class SchemaVersionError(Exception):
    """The database schema is newer than this build supports."""


class SchemaRepairError(Exception):
    """A database schema shape is ambiguous and cannot be repaired safely."""


class InvalidGpxError(ValueError):
    """Raised when GPX cannot be parsed or fails safety/validation checks."""


class GpxTooLargeError(InvalidGpxError):
    """Raised when GPX input exceeds the configured byte cap.

    A distinct subclass lets callers report an oversized-input reason without
    string matching, while remaining an ``InvalidGpxError`` for existing
    callers.
    """
