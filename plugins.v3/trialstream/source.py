"""Read one authorized file in a v1 torrent. Never modify qB state."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import struct
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_PIECE = 32 << 20
MAX_REPLY = 4 << 20
MAX_CACHE = 32 << 20


class Unavailable(Exception):
    """An expected download state or a closed access boundary, with no paths in errors."""

    def __init__(self, state: str, reason: str | None = None):
        self.state = state
        self.reason = reason or state
        super().__init__(state)


class MovingTorrent(Unavailable):
    """qB itself reports a move for the same, still selected file."""

    def __init__(self):
        super().__init__("moving")


def _require(ok, state="unsupported", reason=None):
    if not ok:
        raise Unavailable(state, reason)


def _positive(value, reason="file_size"):
    _require(type(value) is int and value > 0, reason=reason)
    return value


def close_client(client):
    """Close qbittorrentapi's underlying requests.Session without sending a logout call."""
    session = getattr(client, "_http_session", None)
    if session is not None and callable(getattr(session, "close", None)):
        try:
            session.close()
        finally:
            client._http_session = None


def parse_range(header: str | None, size: int) -> tuple[int, int]:
    """Single byte-range only. Internal ranges are half open."""
    match = re.fullmatch(r"(?i:bytes)=([0-9]{0,19})-([0-9]{0,19})", header or "")
    _require(match and any(match.groups()), "bad_range")
    first, last = match.groups()
    if not first:
        _require(int(last) > 0, "unsatisfiable")
        return max(0, size - int(last)), size
    start = int(first)
    stop = min(int(last) + 1, size) if last else size
    _require(start < stop, "unsatisfiable")
    return start, stop


@dataclass(frozen=True)
class Mount:
    """Configured on the server. The client cannot supply either path."""

    remote: PurePosixPath
    local: Path

    def open(self, path: PurePosixPath) -> int:
        _require(self.local.is_absolute() and self.remote.is_absolute())
        _require(path.is_relative_to(self.remote) and ".." not in path.parts)
        parts = path.relative_to(self.remote).parts
        _require(parts)
        # Resolve each component relative to the already opened parent. Never reopen by name
        # after verification. O_NONBLOCK also prevents a substituted FIFO hanging a worker.
        directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(self.local, directory)
        try:
            for part in parts[:-1]:
                child = os.open(part, directory, dir_fd=parent)
                os.close(parent)
                parent = child
            return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)


@dataclass(frozen=True)
class Metadata:
    infohash: str
    added: int
    name: str
    size: int
    piece_size: int
    digests: tuple[bytes, ...]

    # File offsets in this module and on the wire start at zero. Only qB uses
    # torrent-global piece numbers. digests contains just the intersecting pieces.
    file_index: int = 0
    files: tuple[tuple[str, int], ...] = ()
    first_piece: int = 0
    piece_offset: int = 0
    total_size: int = 0

    @property
    def piece_count(self):
        return (self.total_size + self.piece_size - 1) // self.piece_size

    def boundary(self, index):
        return max(0, min(self.size, index * self.piece_size - self.piece_offset))

    def piece_at(self, offset):
        return (offset + self.piece_offset) // self.piece_size

    def shared(self, index):
        start = (self.first_piece + index) * self.piece_size
        length = min(self.piece_size, self.total_size - start)
        return self.boundary(index + 1) - self.boundary(index) != length

    @staticmethod
    def selection_matches(files, selected, previous):
        return all(index == selected or index in previous or item["priority"] == 0
                   for index, item in enumerate(files))

    @staticmethod
    def layout(files, selected, length):
        _require(0 <= selected < len(files), reason="file_index")
        result = []
        offset = 0
        for index, item in enumerate(files):
            _require(type(item.get("index")) is int and item["index"] == index, reason="file_order")
            priority = item.get("priority")
            _require(type(priority) is int and priority >= 0 and (index != selected or priority > 0), reason="file_priority")
            name = item.get("name")
            _require(isinstance(name, str) and "\\" not in name and not any(ord(c) < 32 for c in name), reason="file_path")
            _require(all(part not in ("", ".", "..") for part in name.split("/")), reason="file_path")
            size = _positive(item.get("size"))
            _require(item.get("piece_range") == [offset // length, (offset + size - 1) // length], reason="piece_layout")
            result.append((name, size))
            offset += size
        _require(len({name for name, _ in result}) == len(result), reason="duplicate_path")
        return tuple(result)

    @classmethod
    def load(cls, client, infohash: str, row: dict, selected=0, season_packs=False, previous=frozenset()) -> Metadata:
        files = client.torrents_files(torrent_hash=infohash)
        _require(len(files) == 1 or season_packs, reason="pack_client")
        props = client.torrents_properties(torrent_hash=infohash)
        _require(props.get("infohash_v1") == infohash and not props.get("infohash_v2"), reason="torrent_format")
        length = _positive(props.get("piece_size"), "piece_size")
        _require(length <= MAX_PIECE and length & (length - 1) == 0, reason="piece_size")
        layout = cls.layout(files, selected, length)
        _require(not previous or (season_packs and selected not in previous and max(previous) < len(files)),
                 reason="append_layout")
        _require(cls.selection_matches(files, selected, previous), reason="live_selection")
        name, size = layout[selected]
        _require(PurePosixPath(name).suffix.lower() in (".mkv", ".mp4"), reason="container")
        total = sum(n for _, n in layout)
        _require(props.get("total_size") == total and row.get("total_size") == total, reason="torrent_size")
        count = (total + length - 1) // length
        _require(count == props.get("pieces_num") and count <= 1_000_000, reason="piece_count")
        start = sum(n for _, n in layout[:selected])
        first, skip = divmod(start, length)
        stop = (start + size + length - 1) // length
        hashes = client.torrents_piece_hashes(torrent_hash=infohash)
        _require(len(hashes) == count, reason="hash_count")
        relevant = hashes[first:stop]
        _require(all(isinstance(d, str) and re.fullmatch("[a-fA-F0-9]{40}", d) for d in relevant), reason="piece_hashes")
        return cls(
            infohash, _positive(row.get("added_on"), "task_time"), name, size, length,
            tuple(bytes.fromhex(d) for d in relevant), selected, layout, first, skip, total,
        )


@dataclass(frozen=True)
class Snapshot:
    states: bytes
    paths: tuple[PurePosixPath, ...]
    updated: float
    sequential: bool | None
    first_last: bool | None
    downloading: bool = False
    speed: int | None = None
    active: int | None = None
    eta: int | None = None
    availability: float | None = None
    selection_matches: bool = True


class TorrentSource:
    """Per authorized task, including the downloader instance. Caller owns the dedicated client."""

    def __init__(self, client, infohash: str, mounts: tuple[Mount, ...], *, selected=0, season_packs=False,
                 previous=frozenset()):
        _require(isinstance(infohash, str) and re.fullmatch("[a-f0-9]{40}", infohash))
        _require(mounts)
        self._client = client
        self._mounts = mounts
        self._lock = threading.Lock()
        self._pieces = OrderedDict()
        self._cached_bytes = 0
        self._snapshot = None
        self._gone = False
        self._identity = None
        self._previous = previous
        self._roots = ()
        self._wanted = previous
        try:
            row = self._row(infohash)
            _require(row.get("state") != "moving", "moving")
            self.meta = Metadata.load(client, infohash, row, selected, season_packs, previous)
        except BaseException:
            close_client(client)
            raise
        self._edges = tuple(i for i in {0, len(self.meta.digests) - 1} if self.meta.shared(i))
        self._edge_hashes = {}
        self._edge_retry = {}

    def _row(self, infohash):
        rows = self._client.torrents_info(torrent_hashes=[infohash])
        if len(rows) != 1 or rows[0].get("hash") != infohash:
            self._gone = True
            raise Unavailable("gone", "task_missing")
        row = rows[0]
        _require(row.get("infohash_v1") == infohash and not row.get("infohash_v2"), reason="torrent_format")
        _require(row.get("state") != "missingFiles", "missing")
        _require(row.get("state") not in ("error", "unknown"), "unavailable")
        return row

    def _refresh(self, force=False):
        _require(not self._gone, "gone")
        snap = self._snapshot
        if not force and snap and time.monotonic() - snap.updated < 0.25:
            return snap
        self._snapshot = None
        m = self.meta
        row = self._row(m.infohash)
        if row.get("added_on") != m.added or row.get("total_size") != m.total_size:
            self._gone = True
            raise Unavailable("gone", "task_replaced")
        files = self._client.torrents_files(torrent_hash=m.infohash)
        try:
            layout = m.layout(files, m.file_index, m.piece_size)
        except Unavailable as error:
            self._gone = True
            self._clear()
            raise Unavailable("gone", error.reason) from None
        if layout != m.files:
            self._gone = True
            self._clear()
            raise Unavailable("gone", "layout_changed")
        if row.get("state") == "moving":
            self._clear()
            raise MovingTorrent()
        raw = row.get("content_path")
        _require(isinstance(raw, str) and raw and "\0" not in raw, reason="content_path")
        actual = PurePosixPath(raw)
        _require(actual.is_absolute() and ".." not in actual.parts, reason="content_path")
        _require(str(actual) == raw and not raw.startswith("//"), reason="content_path")
        roots = []
        for key in ("download_path", "save_path"):
            value = row.get(key)
            if isinstance(value, str) and value and "\0" not in value:
                root = PurePosixPath(value)
                if root.is_absolute() and ".." not in root.parts and root not in roots:
                    roots.append(root)
        multi = len(m.files) > 1
        if not multi:
            leaf = PurePosixPath(m.name).name
            _require(actual.name in (leaf, leaf + ".!qB"), "gone")
        common = PurePosixPath(m.name).parts[0]
        wrapped = all(name.startswith(common + "/") for name, _ in m.files)
        for root in roots:
            paths = (root / m.name, root / (m.name + ".!qB"))
            # For a multi-file torrent qB reports the containing directory.
            expected = (root / common if wrapped else root)
            if (actual == expected if multi else actual in paths):
                break
        else:
            raise Unavailable("unsupported", "content_root")
        self._roots = (root, *(r for r in roots if r != root))
        self._wanted = {i for i, item in enumerate(files) if item["priority"] > 0}
        values = self._client.torrents_piece_states(torrent_hash=m.infohash)
        _require(
            len(values) == m.piece_count and all(type(x) is int and x in (0, 1, 2) for x in values),
            "unavailable",
        )
        values = values[m.first_piece : m.first_piece + len(m.digests)]
        if snap and (
            snap.paths != paths
            or any(before == 2 and after != 2 for before, after in zip(snap.states, values))
        ):
            self._clear()
        seq = row.get("seq_dl")
        ends = row.get("f_l_piece_prio")
        def counter(key):
            value = row.get(key)
            return value if type(value) is int and 0 <= value < 2**63 else None

        availability = files[m.file_index].get("availability") if multi else row.get("availability")
        self._snapshot = Snapshot(
            bytes(values),
            paths,
            time.monotonic(),
            seq if type(seq) is bool else None,
            ends if type(ends) is bool else None,
            row.get("state") in ("downloading", "forcedDL"),
            # qB's clock and ETA include earlier episodes. Only use the
            # current episode's observed piece growth for an appended file.
            counter("dlspeed"), None if self._previous else counter("time_active"),
            None if self._previous else counter("eta"),
            availability if type(availability) in (int, float) else None,
            selection_matches=m.selection_matches(files, m.file_index, self._previous),
        )
        return self._snapshot

    def recent_scheduling(self):
        # Read an immutable snapshot only. The diagnostics page must never start a torrent lookup.
        snap = self._snapshot
        if (
            self._gone
            or not snap
            or time.monotonic() - snap.updated > 60
            or snap.states.count(2) == len(snap.states)
        ):
            return None
        return snap.sequential, snap.first_last

    def _clear(self):
        self._cached_bytes = 0
        self._pieces.clear()

    def retire(self):
        with self._lock:
            self._gone = True
            self._clear()
            close_client(self._client)

    def progress(self, *, force=False, renewing=False) -> Snapshot:
        with self._lock:
            snap = self._refresh(force)
            # An existing lease is bound to one file. Appending more files changes
            # the forecast for a new start, not the identity of the playing file.
            _require(renewing or snap.selection_matches, reason="live_selection")
            self._cache_edges(snap)
            return snap

    def _cache_edges(self, snap, fd=None):
        """Best effort only. Range reads and handoff still require verified bytes."""
        for index in self._edges:
            if snap.states[index] != 2 or index in self._edge_hashes:
                continue
            retry_at, delay = self._edge_retry.get(index, (0, 0.25))
            if time.monotonic() < retry_at:
                continue
            try:
                handle = fd if fd is not None else self._open(snap)
                try:
                    self._piece(handle, index)
                finally:
                    if fd is None:
                        os.close(handle)
            except (Unavailable, OSError):
                # qB may finish before the file or .parts is visible on this mount.
                # Never sleep under the lock or evict a player for a speculative read.
                self._snapshot = None
                self._edge_retry[index] = (time.monotonic() + delay, min(delay * 2, 16))
            else:
                self._edge_retry.pop(index, None)

    def prefix(self, *, force=False):
        with self._lock:
            states = self._refresh(force).states
            first = next((i for i, s in enumerate(states) if s != 2), len(states))
            return self.meta.boundary(first)

    def contiguous_bytes(self, offset: int) -> int:
        """Advisory only. Never use this count to authorize bytes or skip verification."""
        with self._lock:
            snap = self._snapshot
            if not snap or self._gone:
                return 0
            m = self.meta
            index = m.piece_at(offset)
            # qB piece states are 0, 1 or 2. Only 2 means complete.
            stop = min(
                i for i in (snap.states.find(b"\x00", index), snap.states.find(b"\x01", index), len(snap.states))
                if i >= 0
            )
            return max(0, m.boundary(stop) - offset)

    def gap(self, offset: int, *, force=False) -> tuple[int, int] | None:
        """Bounds of the next contiguous run following this missing piece."""
        _require(0 <= offset < self.meta.size, "unsatisfiable")
        with self._lock:
            states = self._refresh(force).states
            index = self.meta.piece_at(offset)
            if states[index] == 2:
                return None
            first = states.find(b"\x02", index)
            _require(first != -1, "pending")
            last = next((i for i in range(first, len(states)) if states[i] != 2), len(states))
            return self.meta.boundary(first), self.meta.boundary(last)

    def _open(self, snap):
        paths = snap.paths
        mounts = [m for m in self._mounts if paths[0].is_relative_to(m.remote)]
        _require(len(mounts) == 1, reason="mount_path")
        found = []
        try:
            for path in paths:
                try:
                    found.append(mounts[0].open(path))
                except FileNotFoundError:
                    continue
            if not found:
                # qB may still be moving the same task, or a mount may be catching up.
                # Refresh its identity and both file names again on the next request.
                self._snapshot = None
                self._clear()
                raise Unavailable("moving")
            _require(len(found) == 1, "unavailable")
            st = os.fstat(found[0])
            _require(stat.S_ISREG(st.st_mode) and st.st_size <= self.meta.size, "unavailable")
            identity = (st.st_dev, st.st_ino)
            if identity != self._identity:
                self._clear()
                self._identity = identity
            return found.pop()
        except OSError:
            raise Unavailable("unavailable", "file_access") from None
        finally:
            for fd in found:
                os.close(fd)

    def _neighbor_bytes(self, name, length, offset, count, reverse):
        # The adjacent file may have finished in a different directory already.
        for root in reversed(self._roots) if reverse else self._roots:
            path = root / name
            mounts = [mount for mount in self._mounts if path.is_relative_to(mount.remote)]
            if len(mounts) != 1:
                continue
            paths = (path, path.with_name(path.name + ".!qB"))
            for candidate in reversed(paths) if reverse else paths:
                try:
                    fd = mounts[0].open(candidate)
                    try:
                        st = os.fstat(fd)
                        if stat.S_ISREG(st.st_mode) and offset + count <= st.st_size <= length:
                            data = os.pread(fd, count, offset)
                            if len(data) == count:
                                return data
                    finally:
                        os.close(fd)
                except (OSError, Unavailable):
                    continue
        return None

    def _neighbors(self, size, *, before, reverse):
        """Disk slices relative to this side of the piece. Leave gaps for .parts."""
        files = self.meta.files
        number = self.meta.file_index
        remaining = size
        slices = []
        # Bound speculative opens on torrents with thousands of tiny attachments.
        for _ in range(64):
            if not remaining:
                break
            number += -1 if before else 1
            name, length = files[number]
            count = min(remaining, length)
            data = self._neighbor_bytes(name, length, length - count if before else 0, count, reverse)
            if data is not None:
                start = remaining - count if before else size - remaining
                # A handoff may outlive qB before the last priority refresh.
                # A neighboring video is a candidate even then. This only
                # orders digest checks and never grants playback permission.
                rank = 0 if number in self._wanted else 1 if name.lower().endswith((".mp4", ".mkv")) else 2
                slices.append((start, data, rank))
            remaining -= count
        return slices[::-1] if before else slices

    @staticmethod
    def _side_candidates(raw, slices):
        # The slot may be stale, or an unselected file may just be a placeholder.
        # Overlay selected files, then videos, then remaining files. Try each
        # distinct group once, without enumerating every combination.
        yield raw
        if not slices:
            return
        for priority in (sorted({s[2] for s in slices}) if raw else (2,)):
            merged = bytearray(raw)
            for start, data, rank in slices:
                if rank > priority:
                    continue
                if start > len(merged):
                    break  # Never fill a missing span with invented zeroes.
                merged[start:start + len(data)] = data
            if merged != raw:
                yield merged

    def _part_matches(self, fd, number, left, right, matches):
        """Try the recorded libtorrent v1 slot first. Later appends may use
        slots beyond the first two before the big-endian table is flushed."""
        m = self.meta
        header = (8 + 4 * m.piece_count + 1023) // 1024 * 1024
        length = min(m.piece_size, m.total_size - number * m.piece_size)
        occupied = max(0, os.fstat(fd).st_size - header)
        count = min(m.piece_count, (occupied + m.piece_size - 1) // m.piece_size)
        # Bound both the number of reads and the amount hashed while holding the
        # source lock. Newly allocated slots often sit at the end of the file.
        limit = min(64, (64 << 20) // m.piece_size)
        slots = []
        if os.pread(fd, 8, 0) == struct.pack(">II", m.piece_count, m.piece_size):
            entry = os.pread(fd, 4, 8 + 4 * number)
            if len(entry) == 4:
                slot = int.from_bytes(entry, "big")
                if slot < count:
                    slots.append(slot)
        incomplete = not slots and count > limit
        if count > limit:
            slots.extend(range(limit // 2))
            slots.extend(range(count - (limit - limit // 2), count))
        else:
            slots.extend(range(count))
        for slot in dict.fromkeys(slots):
            base = header + slot * m.piece_size
            before = os.pread(fd, left, base) if left else b""
            after = os.pread(fd, right, base + length - right) if right else b""
            if matches(before, after):
                return True
        return None if incomplete else False

    def _verify_edge(self, index, data):
        m = self.meta
        number = m.first_piece + index
        left = m.piece_offset if index == 0 else 0
        right = min(m.piece_size, m.total_size - number * m.piece_size) - left - len(data)

        def verified(before, after):
            if len(before) != left or len(after) != right:
                return False
            digest = hashlib.sha1(before)
            digest.update(data)
            digest.update(after)
            return digest.digest() == m.digests[index]

        # Prefer selected files over unselected placeholders. If a move left
        # stale copies in the active directory, also try the other root first.
        waiting = False
        for reverse in (False, True):
            prefix = self._neighbors(left, before=True, reverse=reverse)
            suffix = self._neighbors(right, before=False, reverse=reverse)

            def matches(before, after):
                return any(
                    verified(head, tail)
                    for head in self._side_candidates(before, prefix)
                    for tail in self._side_candidates(after, suffix)
                )

            if matches(b"", b""):
                self._edge_hashes[index] = hashlib.sha1(data).digest()
                return
            for root in self._roots:
                path = root / f".{m.infohash}.parts"
                mounts = [mount for mount in self._mounts if path.is_relative_to(mount.remote)]
                if len(mounts) != 1:
                    continue
                try:
                    fd = mounts[0].open(path)
                    try:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            continue
                        result = self._part_matches(fd, number, left, right, matches)
                        if result:
                            self._edge_hashes[index] = hashlib.sha1(data).digest()
                            return
                        waiting |= result is None
                    finally:
                        os.close(fd)
                except (OSError, Unavailable):
                    continue
            if not prefix and not suffix:
                break
        if waiting:
            raise Unavailable("pending", "shared_piece")
        raise Unavailable("mismatch")

    def handoff_hashes(self, item, library_mounts):
        """Caller has authenticated a unique local MP transfer of this episode."""
        with self._lock:
            m = self.meta
            missing = [i for i in self._edges if i not in self._edge_hashes]
            if missing:
                # A move can finish before the player reaches the last shared piece.
                # Read only its slice from MP's confirmed local destination, with the
                # same no-symlink walk. Never keep an open file across requests.
                try:
                    path = PurePosixPath(item["path"])
                    roots = [m for m in library_mounts() if path.is_relative_to(m.remote)]
                    if not roots:
                        return None
                    fd = max(roots, key=lambda m: len(m.remote.parts)).open(path)
                    try:
                        st = os.fstat(fd)
                        _require(stat.S_ISREG(st.st_mode) and st.st_size == m.size, "moving")
                        for index in missing:
                            start = m.boundary(index)
                            size = m.boundary(index + 1) - start
                            data = os.pread(fd, size, start)
                            _require(len(data) == size, "moving")
                            self._verify_edge(index, data)
                    finally:
                        os.close(fd)
                except (OSError, Unavailable):
                    return None
            return tuple(self._edge_hashes.get(i, digest) for i, digest in enumerate(m.digests))

    def _piece(self, fd, index):
        if index in self._pieces:
            self._pieces.move_to_end(index)
            return self._pieces[index]
        m = self.meta
        offset = m.boundary(index)
        size = m.boundary(index + 1) - offset
        data = os.pread(fd, size, offset)
        _require(len(data) == size, "mismatch")
        if m.shared(index) and index not in self._edge_hashes:
            self._verify_edge(index, data)
        elif hashlib.sha1(data).digest() != self._edge_hashes.get(index, m.digests[index]):
            self._snapshot = None
            raise Unavailable("mismatch")
        while self._cached_bytes + size > MAX_CACHE:
            self._cached_bytes -= len(self._pieces.popitem(last=False)[1])
        self._pieces[index] = data
        self._cached_bytes += size
        return data

    def read(self, start: int, stop: int, *, probe=False) -> bytes:
        """Return only verified data starting exactly at start. Never concatenate across a hole."""
        m = self.meta
        _require(0 <= start < stop <= m.size, "unsatisfiable")
        stop = min(stop, start + MAX_REPLY)
        # A mount may lag qB. Never sleep with a file open or the source locked.
        delays = (0, 0.1, 0.2)
        for attempt, delay in enumerate(delays, 1):
            if delay:
                time.sleep(delay)
            with self._lock:
                if delay:
                    self._snapshot = None
                try:
                    return self._read_locked(start, stop, probe)
                except Unavailable as error:
                    if error.state != "mismatch":
                        raise
                    self._snapshot = None
                    if attempt == len(delays):
                        self._gone = True
                        self._clear()
                        raise Unavailable("corrupt") from None

    def _read_locked(self, start, stop, probe):
        m = self.meta
        snap = self._refresh()
        index = m.piece_at(start)
        fd = self._open(snap)
        try:
            # The client stops polling status while playing. Save a newly completed
            # tail before qB removes .parts, even if this range is far from the end.
            self._cache_edges(snap, fd)
            # A recheck can mark every piece missing after MP has moved the file.
            # Only report a download gap while the source is actually present.
            if snap.states[index] != 2:
                raise Unavailable("pending")
            result = bytearray()
            while start < stop and snap.states[index] == 2:
                # A demux probe must respect the prefetch backoff. Only actual
                # stream reads retry a mismatch and can retire a corrupt source.
                if probe and index in self._edge_retry and index not in self._edge_hashes:
                    raise Unavailable("pending", "shared_piece")
                data = self._piece(fd, index)
                left = start - m.boundary(index)
                count = min(stop - start, len(data) - left)
                result.extend(memoryview(data)[left : left + count])
                start += count
                index += 1
            return bytes(result)
        finally:
            os.close(fd)
