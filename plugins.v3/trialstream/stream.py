"""Ticket-only data plane. Never forward MoviePilot login credentials to qB."""

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from .index import Gap, lookup
from .source import MovingTorrent, TorrentSource, Unavailable, parse_range

PRIVATE = {"Cache-Control": "private, no-store, no-transform"}
RANGES = {**PRIVATE, "Accept-Ranges": "bytes"}


class GapRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_id: str = Field(min_length=1, max_length=128)
    offset_bytes: int = Field(ge=0, lt=2**63)
    playable_until_ms: int = Field(ge=0, lt=2**53)
    video_stream_index: int = Field(ge=0, lt=64)
    audio_stream_index: int | None = Field(default=None, ge=0, lt=64)
    max_skip_ms: int = Field(ge=1, le=10000)


@dataclass(eq=False, repr=False)
class Session:
    source_id: str
    source: TorrentSource
    authorized: Callable[[], bool]
    session_id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    reads: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(6))
    probes: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(1))
    ticket: str = ""
    expires: int = 0
    opening_id: str = ""
    request_id: str = ""

    def same_source(self, other):
        return self.source is other.source and self.source_id == other.source_id

    def new_playback(self):
        # All players for a task share the reader and its concurrency limits, never credentials.
        return Session(self.source_id, self.source, self.authorized, reads=self.reads, probes=self.probes)

    def receipt(self):
        return {
            "session_id": self.session_id,
            "source_id": self.source_id,
            "ticket": self.ticket,
            "expires_at": self.expires,
            "size_bytes": self.source.meta.size,
        }


def denied(code):
    return HTTPException(code, headers=PRIVATE)


class Tickets:
    """Short lived in-memory grants. The control plane must authorize issuance and renewal."""

    # MP-authenticated handoff may finish just after the data ticket expires.
    # A retained session cannot be renewed or used for video or gap requests.
    HANDOFF_SECONDS = 45

    def __init__(self, enabled, ttl=300):
        self.enabled = enabled
        self.ttl = ttl
        self.lock = threading.Lock()
        self.sessions: dict[str, Session] = {}
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            self.sessions.clear()

    def issue(self, session: Session, request_id: str, renew: str | None = None):
        if not self.enabled() or not session.authorized():
            raise denied(403)
        with self.lock:
            if self.closed:
                raise denied(403)
            now = time.time()
            self.sessions = {k: v for k, v in self.sessions.items() if v.expires + self.HANDOFF_SECONDS > now}
            if renew is not None:
                current = self.sessions.get(renew)
                if current is None or current.expires <= now:
                    raise denied(401)
                if not current.same_source(session):
                    raise denied(403)
                if current.request_id == request_id:
                    return current.receipt()
                session = current
            else:
                players = [s for s in self.sessions.values() if s.same_source(session)]
                for player in players:
                    if player.opening_id == request_id and player.expires > now:
                        return player.receipt()
                # Control caps the number of sources at four. Bound the live grants separately
                # so exiting and reopening an episode cannot exhaust the other sources' slots.
                if len(players) >= 32:
                    # Retained metadata must not consume a live playback slot.
                    oldest = min(players, key=lambda player: player.expires)
                    if oldest.expires > now:
                        raise denied(429)
                    del self.sessions[oldest.session_id]
                if session.ticket:
                    session = session.new_playback()
                session.opening_id = request_id
            session.ticket = secrets.token_urlsafe(32)
            session.request_id = request_id
            session.expires = int(now) + self.ttl
            self.sessions[session.session_id] = session
            return session.receipt()

    def has_players(self, source):
        with self.lock:
            now = time.time()
            return any(s.same_source(source) and s.expires + self.HANDOFF_SECONDS > now for s in self.sessions.values())

    def revoke(self, source):
        with self.lock:
            self.sessions = {k: v for k, v in self.sessions.items() if not v.same_source(source)}

    def player(self, source, session_id):
        with self.lock:
            session = self.sessions.get(session_id)
            if session is None or not session.same_source(source):
                raise denied(403)
            return session

    def active(self, session, *, handoff=False):
        with self.lock:
            return (
                not self.closed
                and self.enabled()
                and self.sessions.get(session.session_id) is session
                and session.expires + (self.HANDOFF_SECONDS if handoff else 0) > time.time()
            )

    def require(self, request: Request) -> Session:
        if not self.enabled():
            raise denied(403)
        tokens = request.headers.getlist("x-trial-ticket")
        if len(tokens) != 1 or not tokens[0].isascii() or not tokens[0]:
            raise denied(401)
        with self.lock:
            if self.closed:
                raise denied(403)
            session = next(
                (s for s in self.sessions.values() if secrets.compare_digest(tokens[0], s.ticket)), None
            )
            if session is None or session.expires <= time.time():
                raise denied(401)
        try:
            allowed = session.authorized()
        except Exception:  # noqa: BLE001 - contain host and downloader errors at the HTTP boundary
            raise denied(503) from None
        if not allowed:
            with self.lock:
                self.sessions.pop(session.session_id, None)
            raise denied(403)
        return session


def failure(exc, size):
    state = exc.state
    if state in ("moving", "pending"):
        return Response(
            status_code=503,
            headers={
                **PRIVATE,
                "Retry-After": "1",
                "X-Trial-State": state,
                **({"X-Trial-Move": "qb"} if isinstance(exc, MovingTorrent) else {}),
            },
        )
    if state in ("gone", "missing"):
        return Response(status_code=410, headers={**PRIVATE, "X-Trial-State": "gone"})
    if state == "unsatisfiable":
        return Response(status_code=416, headers={**RANGES, "Content-Range": f"bytes */{size}"})
    if state == "corrupt":
        return Response(status_code=502, headers={**PRIVATE, "X-Trial-State": "corrupt"})
    status = {"unsupported": 409, "bad_range": 400}.get(state, 503)
    return Response(status_code=status, headers=PRIVATE)


def data_routes(tickets: Tickets):
    ticket_dependency = Depends(tickets.require)

    def stream(request: Request, session: Session = ticket_dependency):
        source = session.source
        size = source.meta.size
        if not session.reads.acquire(blocking=False):
            return Response(status_code=429, headers=PRIVATE)
        try:
            if request.method == "HEAD":
                source.prefix()
                return Response(headers={**RANGES, "Content-Length": str(size)})
            ranges = request.headers.getlist("range")
            if len(ranges) != 1:
                raise Unavailable("bad_range")
            start, stop = parse_range(ranges[0], size)
            data = source.read(start, stop)
            hints = {}
            if stop == start + 1:
                hints["X-Trial-Contiguous-Bytes"] = str(source.contiguous_bytes(start))
            if not tickets.active(session):
                return Response(status_code=403, headers=PRIVATE)
            return Response(
                data,
                status_code=206,
                media_type="application/octet-stream",
                headers={
                    **RANGES,
                    **hints,
                    "Content-Range": f"bytes {start}-{start + len(data) - 1}/{size}",
                },
            )
        except Unavailable as exc:
            return failure(exc, size)
        except Exception:  # noqa: BLE001 - contain host and downloader errors at the HTTP boundary
            # Do not relay downloader exceptions (request URLs, credentials, paths).
            return Response(status_code=503, headers=PRIVATE)
        finally:
            session.reads.release()

    def gap(query: GapRequest, session: Session = ticket_dependency):
        if query.source_id != session.source_id:
            raise denied(403)
        if not session.probes.acquire(blocking=False):
            return JSONResponse({"state": "waiting", "retry_after_s": 1}, headers=PRIVATE)
        try:
            result = lookup(session.source, Gap(**query.model_dump(exclude={"source_id"})))
            if not tickets.active(session):
                return Response(status_code=403, headers=PRIVATE)
            return JSONResponse({**result, "source_id": session.source_id}, headers=PRIVATE)
        except Unavailable as exc:
            return failure(exc, session.source.meta.size)
        except Exception:  # noqa: BLE001 - contain host and downloader errors at the HTTP boundary
            return Response(status_code=503, headers=PRIVATE)
        finally:
            session.probes.release()

    # MoviePilot's allow_anonymous suppresses its API Key fallback only. All three routes
    # have a mandatory Depends(tickets.require), including when the plugin is disabled.
    return [
        {"path": "/stream", "endpoint": stream, "methods": ["GET"], "allow_anonymous": True},
        {"path": "/stream", "endpoint": stream, "methods": ["HEAD"], "allow_anonymous": True},
        {"path": "/gap", "endpoint": gap, "methods": ["POST"], "allow_anonymous": True},
    ]
