"""Read one already-authorized, single-file v1 torrent. Never modify qB state."""

from __future__ import annotations

import hashlib
import os
import re
import stat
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

    def __init__(self, state: str):
        self.state = state
        super().__init__(state)


class MovingTorrent(Unavailable):
    """qB itself reports a move for the same, still selected file."""

    def __init__(self):
        super().__init__("moving")


def _require(ok, state="unsupported"):
    if not ok:
        raise Unavailable(state)


def _positive(value):
    _require(type(value) is int and value > 0)
    return value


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

    @classmethod
    def load(cls, client, infohash: str, row: dict) -> Metadata:
        files = client.torrents_files(torrent_hash=infohash)
        _require(len(files) == 1)
        item = files[0]
        _require(item.get("index") == 0 and _positive(item.get("priority")))
        name = item.get("name")
        _require(isinstance(name, str) and "\\" not in name and not any(ord(c) < 32 for c in name))
        # qB may wrap the sole file in a release folder or a Subfolder layout.
        _require(all(part not in ("", ".", "..") for part in name.split("/")))
        _require(PurePosixPath(name).suffix.lower() in (".mkv", ".mp4"))
        size = _positive(item.get("size"))
        props = client.torrents_properties(torrent_hash=infohash)
        _require(props.get("infohash_v1") == infohash and not props.get("infohash_v2"))
        _require(props.get("total_size") == size and row.get("total_size") == size)
        length = _positive(props.get("piece_size"))
        _require(length <= MAX_PIECE and length & (length - 1) == 0)
        count = (size + length - 1) // length
        _require(count == props.get("pieces_num") and count <= 1_000_000)
        _require(item.get("piece_range") == [0, count - 1])
        hashes = client.torrents_piece_hashes(torrent_hash=infohash)
        _require(
            len(hashes) == count
            and all(isinstance(d, str) and re.fullmatch("[a-fA-F0-9]{40}", d) for d in hashes)
        )
        return cls(
            infohash,
            _positive(row.get("added_on")),
            name,
            size,
            length,
            tuple(bytes.fromhex(d) for d in hashes),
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


class TorrentSource:
    """Per authorized task, including the downloader instance. Caller owns the dedicated client."""

    def __init__(self, client, infohash: str, mounts: tuple[Mount, ...]):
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
        row = self._row(infohash)
        _require(row.get("state") != "moving", "moving")
        self.meta = Metadata.load(client, infohash, row)

    def _row(self, infohash):
        rows = self._client.torrents_info(torrent_hashes=[infohash])
        if len(rows) != 1 or rows[0].get("hash") != infohash:
            self._gone = True
            raise Unavailable("gone")
        row = rows[0]
        _require(row.get("infohash_v1") == infohash and not row.get("infohash_v2"))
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
        if row.get("added_on") != m.added or row.get("total_size") != m.size:
            self._gone = True
            raise Unavailable("gone")
        files = self._client.torrents_files(torrent_hash=m.infohash)
        if (
            len(files) != 1
            or files[0].get("index") != 0
            or files[0].get("name") != m.name
            or files[0].get("size") != m.size
            or not files[0].get("priority")
            or files[0].get("piece_range") != [0, len(m.digests) - 1]
        ):
            self._gone = True
            self._clear()
            raise Unavailable("gone")
        if row.get("state") == "moving":
            self._clear()
            raise MovingTorrent()
        raw = row.get("content_path")
        _require(isinstance(raw, str) and raw and "\0" not in raw)
        actual = PurePosixPath(raw)
        _require(actual.is_absolute() and ".." not in actual.parts)
        _require(actual.name in (PurePosixPath(m.name).name, PurePosixPath(m.name).name + ".!qB"), "gone")
        _require(str(actual) == raw and not raw.startswith("//"))
        # Require the exact file reported by torrents/files, not just a common prefix.
        for key in ("download_path", "save_path"):
            if not isinstance(row.get(key), str) or not row[key]:
                continue
            root = PurePosixPath(row[key])
            paths = (root / m.name, root / (m.name + ".!qB"))
            if root.is_absolute() and ".." not in root.parts and actual in paths:
                break
        else:
            raise Unavailable("unsupported")
        values = self._client.torrents_piece_states(torrent_hash=m.infohash)
        _require(
            len(values) == len(m.digests) and all(type(x) is int and x in (0, 1, 2) for x in values),
            "unavailable",
        )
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

        availability = row.get("availability")
        self._snapshot = Snapshot(
            bytes(values),
            paths,
            time.monotonic(),
            seq if type(seq) is bool else None,
            ends if type(ends) is bool else None,
            row.get("state") in ("downloading", "forcedDL"),
            counter("dlspeed"), counter("time_active"), counter("eta"),
            availability if type(availability) in (int, float) else None,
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

    def progress(self, *, force=False) -> Snapshot:
        with self._lock:
            return self._refresh(force)

    def prefix(self, *, force=False):
        with self._lock:
            states = self._refresh(force).states
            first = next((i for i, s in enumerate(states) if s != 2), len(states))
            return min(self.meta.size, first * self.meta.piece_size)

    def contiguous_bytes(self, offset: int) -> int:
        """Advisory only. Never use this count to authorize bytes or skip verification."""
        with self._lock:
            snap = self._snapshot
            if not snap or self._gone:
                return 0
            m = self.meta
            index = offset // m.piece_size
            # qB piece states are 0, 1 or 2. Only 2 means complete.
            stop = min(
                i for i in (snap.states.find(b"\x00", index), snap.states.find(b"\x01", index), len(snap.states))
                if i >= 0
            )
            return max(0, min(m.size, stop * m.piece_size) - offset)

    def gap(self, offset: int, *, force=False) -> tuple[int, int] | None:
        """Bounds of the next contiguous run following this missing piece."""
        _require(0 <= offset < self.meta.size, "unsatisfiable")
        with self._lock:
            states = self._refresh(force).states
            index = offset // self.meta.piece_size
            if states[index] == 2:
                return None
            first = states.find(b"\x02", index)
            _require(first != -1, "pending")
            last = next((i for i in range(first, len(states)) if states[i] != 2), len(states))
            return first * self.meta.piece_size, min(self.meta.size, last * self.meta.piece_size)

    def _open(self, snap):
        paths = snap.paths
        mounts = [m for m in self._mounts if paths[0].is_relative_to(m.remote)]
        _require(len(mounts) == 1)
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
            raise Unavailable("unavailable") from None
        finally:
            for fd in found:
                os.close(fd)

    def _piece(self, fd, index):
        if index in self._pieces:
            self._pieces.move_to_end(index)
            return self._pieces[index]
        m = self.meta
        offset = index * m.piece_size
        size = min(m.piece_size, m.size - offset)
        data = os.pread(fd, size, offset)
        if len(data) != size or hashlib.sha1(data).digest() != m.digests[index]:
            self._snapshot = None
            raise Unavailable("mismatch")
        while self._cached_bytes + size > MAX_CACHE:
            self._cached_bytes -= len(self._pieces.popitem(last=False)[1])
        self._pieces[index] = data
        self._cached_bytes += size
        return data

    def read(self, start: int, stop: int) -> bytes:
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
                    return self._read_locked(start, stop)
                except Unavailable as error:
                    if error.state != "mismatch":
                        raise
                    if attempt == len(delays):
                        self._gone = True
                        self._clear()
                        raise Unavailable("corrupt") from None

    def _read_locked(self, start, stop):
        m = self.meta
        snap = self._refresh()
        index = start // m.piece_size
        fd = self._open(snap)
        try:
            # A recheck can mark every piece missing after MP has moved the file.
            # Only report a download gap while the source is actually present.
            if snap.states[index] != 2:
                raise Unavailable("pending")
            result = bytearray()
            while start < stop and snap.states[index] == 2:
                data = self._piece(fd, index)
                left = start % m.piece_size
                count = min(stop - start, len(data) - left)
                result.extend(memoryview(data)[left : left + count])
                start += count
                index += 1
            return bytes(result)
        finally:
            os.close(fd)
