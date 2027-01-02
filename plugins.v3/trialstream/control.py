"""Resolve a trial receipt through MoviePilot's server-side creation binding, never a client path."""

import base64
import re
import secrets
import threading
import time
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .forecast import DownloadHistory
from .index import inspect_startup, startup
from .source import MovingTorrent, TorrentSource, Unavailable
from .stream import PRIVATE, Session, Tickets, denied

VERSION = "0.1.12"


class Target(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    history_id: int = Field(gt=0, lt=2**63)
    subscription_id: int = Field(gt=0, lt=2**63)
    created_at: int = Field(gt=0, lt=2**40)
    media_source: str = Field(min_length=1, max_length=64)
    media_id: str = Field(min_length=1, max_length=128)
    season: int = Field(ge=0, le=9999)
    episode: int = Field(ge=1, le=99999)
    episode_group: str | None = Field(default=None, max_length=128)
    downloader: str = Field(min_length=1, max_length=128)
    season_packs: bool = False

    @field_validator("created_at", mode="before")
    @classmethod
    def local_subscription_date(cls, value):
        # A subscription timestamp is in MP's local timezone. Do not use the client's timezone.
        if isinstance(value, str):
            return int(time.mktime(time.strptime(value, "%Y-%m-%d %H:%M:%S")))
        return value


class HandoffRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    target: Target
    source_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)


class OpenRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    target: Target
    request_id: str = Field(min_length=1, max_length=128)
    source_id: str = Field(min_length=1, max_length=128)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    duration_limit_s: int | None = Field(default=None, ge=1, le=86400)


@dataclass(frozen=True)
class Actor:
    user_id: int
    owner: str

    @classmethod
    def from_user(cls, user):
        if not (
            user
            and user.is_active
            and user.is_superuser
            and user.notification_identity
            and user.account_type == "local"
            and not user.authorization_id
        ):
            raise denied(403)
        return cls(user.id, user.notification_identity)


@dataclass(frozen=True)
class Binding:
    actor: Actor
    target: Target
    infohash: str
    recorded: int
    file_index: int = 0


def _selection(history, target):
    note = history.note
    if not isinstance(note, Mapping):
        return None
    subscription = note.get("subscription_download")
    selection = note.get("confirmed_selection")
    if not isinstance(subscription, Mapping) or not isinstance(selection, Mapping):
        return None
    selections = selection.get("downloaders")
    if not (
        history.type == "电视剧"
        and history.media_source == target.media_source
        and history.media_id == target.media_id
        and history.seasons == f"S{target.season:02}"
        and history.episodes == f"E{target.episode:02}"
        and (history.episode_group or None) == (target.episode_group or None)
        and subscription.get("subscription_id") == target.subscription_id
        and subscription.get("submission_type") == "initial"
        and tuple(subscription.get("initial_episodes") or ()) == (target.episode,)
        and not subscription.get("upgrade_episodes")
        and selection.get("version") == 3
        and isinstance(selections, Mapping)
        # MP retains earlier selections for the same hash on other downloaders.
        and target.downloader in selections
    ):
        return None
    # The v3 receipt stores inclusive ranges of qB file indices. Only MP may
    # select the file; episode numbers and torrent titles are not file indices.
    ranges = selections[target.downloader]
    if not isinstance(ranges, (list, tuple)) or len(ranges) != 1:
        return None
    pair = ranges[0]
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return None
    first, last = pair
    if type(first) is int and type(last) is int and 0 <= first == last:
        return first
    return None


def resolve(actor, target, history_by_id, owned_tasks):
    history = history_by_id(target.history_id)
    if history is None:
        raise Unavailable("gone")
    infohash = history.download_hash
    if (
        history.id != target.history_id
        or history.downloader != target.downloader
        or not re.fullmatch("[0-9a-f]{40}", infohash or "")
    ):
        raise Unavailable("unsupported")
    key = (target.downloader, infohash)
    # 3.4.1 writes this binding in the same transaction as a NEW task only. Reuse does
    # not update the binding; a subsequent creation of the same hash replaces it.
    owned = owned_tasks(actor.owner, [key]).get(key)
    if (
        not owned
        or owned.id != target.history_id
        or owned.downloader != target.downloader
        or owned.download_hash != infohash
        or owned.date != history.date
    ):
        raise Unavailable("unsupported")
    index = _selection(owned, target)
    if index is None:
        raise Unavailable("unsupported")
    recorded = int(time.mktime(time.strptime(owned.date, "%Y-%m-%d %H:%M:%S")))
    if not target.created_at - 10 <= recorded <= int(time.time()) + 10:
        raise Unavailable("unsupported")
    return Binding(actor, target, infohash, recorded, index)


def transferred_file(binding, meta, records):
    """Only a unique, successful local transfer of this exact download. Never open its path here."""
    target = binding.target
    submitted = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(binding.recorded))
    paths = set()
    for row in records:
        if not (
            row.status is True
            and row.origin != "external"
            and row.downloader == target.downloader
            and row.download_hash == binding.infohash
            and row.type == "电视剧"
            and row.media_source == target.media_source
            and row.media_id == target.media_id
            and row.seasons == f"S{target.season:02}"
            and row.episodes == f"E{target.episode:02}"
            and (row.episode_group or None) == (target.episode_group or None)
            and isinstance(row.date, str)
            and re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", row.date)
            and row.date >= submitted
        ):
            continue
        item = row.dest_fileitem
        if not (
            row.dest_storage == "local"
            and isinstance(item, Mapping)
            and item.get("storage") == "local"
            and item.get("type") == "file"
            and type(item.get("size")) is int
            and item["size"] == meta.size
            and isinstance(row.dest, str)
            and row.dest == item.get("path")
        ):
            continue
        path = PurePosixPath(row.dest)
        if (
            path.is_absolute()
            and ".." not in path.parts
            and not row.dest.startswith("//")
            and not any(ord(c) < 32 for c in row.dest)
            and "\\" not in row.dest
            and str(path) == row.dest
            and path.name == item.get("name")
            and path.suffix.lower() == PurePosixPath(meta.name).suffix.lower()
        ):
            paths.add(path)
    if len(paths) != 1:
        return None
    path = paths.pop()
    return {"storage": "local", "type": "file", "path": str(path), "name": path.name, "size": meta.size}


@dataclass
class Entry:
    session: Session
    touched: float
    video: int | None = None
    history: DownloadHistory = field(default_factory=DownloadHistory)
    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0
    duration: float | None = None


class Control:
    """One explicitly configured downloader. Only the SDK adapter may create the qB client."""

    def __init__(self, enabled, name, connection, resolve_binding, client, transfers=None, *, library_mounts=tuple):
        self.tickets = Tickets(enabled)
        self.name = name
        self.connection = connection
        self.resolve_binding = resolve_binding
        self.client = client
        self.transfers = transfers
        self.library_mounts = library_mounts
        self.entries: dict[Binding, Entry] = {}
        self.creating: set[Binding] = set()
        self.lock = threading.Lock()

    def close(self):
        self.tickets.close()
        with self.lock:
            entries, self.entries = self.entries, {}
        for entry in entries.values():
            entry.session.source.retire()

    def recent_scheduling(self):
        # Diagnostics should neither wait on media probes nor delay playback.
        if not self.lock.acquire(blocking=False):
            return []
        try:
            sources = [entry.session.source for entry in self.entries.values()]
        finally:
            self.lock.release()
        return [pair for source in sources if (pair := source.recent_scheduling()) is not None]

    def _resolve(self, actor, target):
        if self.tickets.closed or not self.tickets.enabled():
            raise denied(403)
        if target.downloader != self.name:
            raise Unavailable("unsupported")
        return self.resolve_binding(actor, target)

    def _create(self, binding):
        instance, mounts = self.connection()
        if instance is None or not mounts:
            raise Unavailable("unsupported")
        source = TorrentSource(
            self.client(instance), binding.infohash, mounts,
            selected=binding.file_index, season_packs=binding.target.season_packs,
        )
        if not binding.target.created_at - 10 <= source.meta.added <= binding.recorded + 10:
            raise Unavailable("unsupported")

        def authorized():
            try:
                current, current_mounts = self.connection()
                return (
                    current is instance
                    and current_mounts == mounts
                    and self._resolve(binding.actor, binding.target) == binding
                )
            except (Unavailable, HTTPException):
                return False

        return Entry(Session(secrets.token_urlsafe(24), source, authorized), time.monotonic())

    @contextmanager
    def _entry(self, binding, *, create=False):
        # Pin the entry before leaving the dictionary lock. Metadata, qB and
        # demuxer I/O must never block another torrent's renewal or handoff.
        now = time.monotonic()
        # Release the dictionary lock before retiring any source, even on a busy admission.
        with ExitStack() as retired, self.lock:
            if create:
                for key, old in list(self.entries.items()):
                    if not old.users and now - old.touched > 90 and not self.tickets.has_players(old.session):
                        retired.callback(self.entries.pop(key).session.source.retire)
            entry = self.entries.get(binding)
            if entry is None:
                if not create:
                    raise denied(409)
                if binding in self.creating or len(self.entries) + len(self.creating) >= 4:
                    raise Unavailable("pending")
                self.creating.add(binding)
            else:
                entry.users += 1
                entry.touched = now
        if entry is None:
            try:
                entry = self._create(binding)
                with self.lock:
                    closed = self.tickets.closed
                    if not closed:
                        entry.users = 1
                        self.entries[binding] = entry
                if closed:
                    entry.session.source.retire()
                    raise denied(403)
            finally:
                with self.lock:
                    self.creating.discard(binding)
        try:
            if not entry.lock.acquire(blocking=not create):
                raise Unavailable("pending")
            try:
                with self.lock:
                    if self.entries.get(binding) is not entry:
                        raise denied(409)
                yield entry
            finally:
                entry.lock.release()
        finally:
            with self.lock:
                entry.users -= 1

    def status(self, actor, target):
        binding = self._resolve(actor, target)
        with self._entry(binding, create=True) as entry:
            session = entry.session
            if not session.authorized():
                with self.lock:
                    if self.entries.get(binding) is entry:
                        del self.entries[binding]
                raise Unavailable("gone")
            source = session.source
            snap = source.progress()
            prefix = source.prefix()
            if entry.video is None or entry.duration is None:
                probe = inspect_startup(source)
                if probe is not None:
                    entry.video, entry.duration = probe
            forecast = entry.history.assess(snap, source.meta, entry.duration)
            ready = entry.video is not None and forecast.ready
            return {
                "state": "startable" if ready else "waiting",
                "source_id": session.source_id,
                "candidate_prefix_bytes": prefix,
                "size_bytes": source.meta.size,
                "video_stream_index": entry.video,
                "retry_after_s": 2,
                "duration_s": entry.duration,
                "minimum_duration_s": forecast.minimum_duration_s,
                "reason": None if ready else forecast.reason or "pending",
            }

    def open(self, actor, request):
        binding = self._resolve(actor, request.target)
        with self._entry(binding) as entry:
            if entry.session.source_id != request.source_id:
                raise denied(409)
            if entry.video is None:
                raise denied(409)
            session = entry.session
            try:
                snap = session.source.progress(force=True, renewing=request.session_id is not None)
            except MovingTorrent:
                # Only an unexpired player bound to this task can renew during a move.
                # Tickets.issue rechecks the owner, session and downloader bindings.
                if request.session_id is None:
                    raise
            if request.session_id is None:
                # Revalidate a stale card when starting, never revoke a running player
                # just because a new playback would need to wait.
                forecast = entry.history.assess(snap, session.source.meta, entry.duration)
                if not forecast.ready or (
                    request.duration_limit_s is not None
                    and (forecast.minimum_duration_s is None or forecast.minimum_duration_s > request.duration_limit_s)
                ):
                    # No ticket was issued. Only this conflict is safe to retry at start.
                    raise HTTPException(409, headers={**PRIVATE, "Retry-After": "1"})
                try:
                    if startup(session.source) != entry.video:
                        raise denied(409)
                except Unavailable as error:
                    if error.state != "pending":
                        raise
                    # The container probe touched a piece still waiting for .parts.
                    raise HTTPException(409, headers={**PRIVATE, "Retry-After": "1"}) from None
            receipt = self.tickets.issue(session, request.request_id, request.session_id)
            return {**receipt, "video_stream_index": entry.video, "handoff": self.transfers is not None}

    def handoff(self, actor, request):
        # A removed torrent cannot be refreshed. Only an already issued session may use
        # its original v1 digests, under the same MP user, creation binding and mounts.
        binding = self._resolve(actor, request.target)
        with self.lock:
            entry = self.entries.get(binding)
            if not entry or self.transfers is None:
                raise denied(409)
            if entry.session.source_id != request.source_id:
                raise denied(403)
            session = self.tickets.player(entry.session, request.session_id)
        if not self.tickets.active(session, handoff=True) or not session.authorized():
            raise denied(403)
        meta = session.source.meta
        file = transferred_file(binding, meta, self.transfers(binding.infohash))
        if file is None:
            return {"state": "waiting"}
        digests = meta.digests
        if len(meta.files) > 1:
            digests = session.source.handoff_hashes(file, self.library_mounts)
        if digests is None:
            return {"state": "waiting"}
        hashes = base64.b64encode(b"".join(digests)).decode("ascii")
        if not self.tickets.active(session, handoff=True) or not session.authorized():
            raise denied(403)
        return {
            "state": "ready",
            "source_id": session.source_id,
            "session_id": session.session_id,
            "file": file,
            "piece_size": meta.piece_size,
            "piece_hashes": hashes,
            **({"piece_offset": meta.piece_offset} if len(meta.files) > 1 else {}),
        }


def control_routes(control, current, unavailable_reason=None):
    actor_dependency = Depends(current)

    def capabilities(actor: Actor = actor_dependency):
        enabled = control.tickets.enabled() and not control.tickets.closed
        return JSONResponse(
            {
                "protocol_version": 1,
                "season_packs": True,
                "plugin_version": VERSION,
                "reason": None if enabled else (unavailable_reason or "disabled"),
                "enabled": enabled,
                "eligible": enabled,
                "downloaders": [control.name] if enabled else [],
                "containers": ["mp4", "mkv"] if enabled else [],
            },
            headers=PRIVATE,
        )

    def status(target: Target, actor: Actor = actor_dependency):
        try:
            result = control.status(actor, target)
        except HTTPException:
            raise
        except Unavailable as error:
            state = {"gone": "gone", "unsupported": "unsupported", "corrupt": "unsupported"}
            result = {"state": state.get(error.state, "waiting"), "reason": error.state, "retry_after_s": 2}
        except Exception:  # noqa: BLE001 - contain host and downloader errors at the HTTP boundary
            result = {"state": "waiting", "reason": "unavailable", "retry_after_s": 5}
        return JSONResponse(result, headers=PRIVATE)

    def open_stream(body: OpenRequest, actor: Actor = actor_dependency):
        try:
            return JSONResponse(control.open(actor, body), headers=PRIVATE)
        except HTTPException:
            raise
        except Unavailable:
            raise denied(409) from None
        except Exception:  # noqa: BLE001 - contain host and downloader errors at the HTTP boundary
            raise denied(503) from None

    def handoff(body: HandoffRequest, actor: Actor = actor_dependency):
        try:
            return JSONResponse(control.handoff(actor, body), headers=PRIVATE)
        except HTTPException:
            raise
        except Unavailable:
            raise denied(409) from None
        except Exception:  # noqa: BLE001 - never relay a path or backend error
            raise denied(503) from None

    return [
        {"path": "/capabilities", "endpoint": capabilities, "methods": ["GET"], "auth": "bear"},
        {"path": "/status", "endpoint": status, "methods": ["POST"], "auth": "bear"},
        {"path": "/open", "endpoint": open_stream, "methods": ["POST"], "auth": "bear"},
        {"path": "/handoff", "endpoint": handoff, "methods": ["POST"], "auth": "bear"},
    ]
