"""Server-side sessions. The browser holds only a random session id in an HttpOnly,
SameSite=Strict cookie; the API tokens never reach the browser, so page scripts cannot read them.

Kept in process memory: one UI process. Running several needs a shared store (Phase 10).
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

COOKIE_NAME = "nexus_ui_session"
MAX_TICKETS = 5


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Session:
    id: str
    csrf: str
    expires_at: datetime
    access_token: str | None = None
    refresh_token: str | None = None
    user: dict[str, Any] | None = None
    conversation_id: str | None = None
    # Questions waiting for their stream: ticket -> question. The stream URL carries only the
    # ticket, so the question never appears in a URL or a server log.
    tickets: dict[str, str] = field(default_factory=dict)
    flash: str | None = None

    @property
    def signed_in(self) -> bool:
        return self.access_token is not None and self.user is not None

    @property
    def roles(self) -> set[str]:
        return set((self.user or {}).get("roles", []))

    def add_ticket(self, question: str) -> str:
        while len(self.tickets) >= MAX_TICKETS:
            self.tickets.pop(next(iter(self.tickets)))
        ticket = secrets.token_urlsafe(16)
        self.tickets[ticket] = question
        return ticket

    def pop_flash(self) -> str | None:
        message, self.flash = self.flash, None
        return message


class SessionStore:
    def __init__(self, ttl: timedelta, clock: Callable[[], datetime] = _now) -> None:
        self._ttl = ttl
        self._clock = clock
        self._sessions: dict[str, Session] = {}

    def create(self) -> Session:
        self._purge()
        session = Session(
            id=secrets.token_urlsafe(32),
            csrf=secrets.token_urlsafe(32),
            expires_at=self._clock() + self._ttl,
        )
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        session = self._sessions.get(session_id)
        if session is None or session.expires_at <= self._clock():
            self._sessions.pop(session_id, None)
            return None
        return session

    def rotate(self, old: Session) -> Session:
        """A new id and CSRF token for the same session, at sign-in (prevents fixation)."""
        self.destroy(old.id)
        new = self.create()
        new.flash = old.flash
        return new

    def destroy(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def _purge(self) -> None:
        now = self._clock()
        for sid in [sid for sid, s in self._sessions.items() if s.expires_at <= now]:
            del self._sessions[sid]
