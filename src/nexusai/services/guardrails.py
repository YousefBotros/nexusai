"""Applying the P5-06 screens and recording what they did, for every entry point.

The decisions live in `security.guardrails.screen` (pure functions); this module adds the
security events, so the agent graph and the answer endpoints behave and report the same way.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.exceptions import InputRejectedError
from nexusai.db.models.security import SecurityEventType, Severity
from nexusai.security.guardrails.screen import screen_input, screen_output
from nexusai.services.security_events import record_security_event

Id = uuid.UUID | str


class Guardrails:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    @classmethod
    def for_session(cls, session: AsyncSession) -> "Guardrails":
        """Events go through their own sessions on the same engine, never the caller's."""
        return cls(async_sessionmaker(session.bind, expire_on_commit=False))

    async def check_input(
        self, text: str, *, org_id: Id, user_id: Id, source: str, request_id: str | None = None
    ) -> str:
        """The text to use downstream, with PII redacted. Raises InputRejectedError."""
        screen = screen_input(text)
        if not screen.allowed:
            await record_security_event(
                self._sessions,
                event_type=SecurityEventType.INPUT_REFUSED,
                severity=Severity.MEDIUM if screen.injection else Severity.LOW,
                source=source,
                org_id=org_id,
                user_id=user_id,
                request_id=request_id,
                detail={
                    "reasons": list(screen.refusal_reasons),
                    "patterns": list(screen.injection),
                },
            )
            raise InputRejectedError()
        if screen.pii:
            await self._pii(screen.pii, "input", org_id, user_id, source, request_id)
        return screen.text

    async def check_output(
        self, text: str, *, org_id: Id, user_id: Id, source: str, request_id: str | None = None
    ) -> str | None:
        """The text safe to return, or None when the reply must not be shown at all."""
        screen = screen_output(text)
        if screen.blocked:
            await record_security_event(
                self._sessions,
                event_type=SecurityEventType.OUTPUT_BLOCKED,
                severity=Severity.HIGH,
                source=source,
                org_id=org_id,
                user_id=user_id,
                request_id=request_id,
                detail={"reasons": list(screen.reasons)},
            )
            return None
        if screen.images_removed:
            await record_security_event(
                self._sessions,
                event_type=SecurityEventType.CONTENT_REMOVED,
                severity=Severity.MEDIUM,
                source=source,
                org_id=org_id,
                user_id=user_id,
                request_id=request_id,
                detail={"images": screen.images_removed},
            )
        if screen.pii:
            await self._pii(screen.pii, "output", org_id, user_id, source, request_id)
        return screen.text

    async def _pii(
        self,
        counts: dict[str, int],
        direction: str,
        org_id: Id,
        user_id: Id,
        source: str,
        request_id: str | None,
    ) -> None:
        await record_security_event(
            self._sessions,
            event_type=SecurityEventType.PII_REDACTED,
            severity=Severity.LOW,
            source=source,
            org_id=org_id,
            user_id=user_id,
            request_id=request_id,
            detail={"direction": direction, "types": counts},
        )
