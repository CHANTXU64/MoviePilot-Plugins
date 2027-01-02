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
    def exclusive(files, selected):
        return all(index == selected or item["priority"] == 0 for index, item in enumerate(files))

    @staticmethod
    def layout(files, selected, length):
        _require(0 <= selected < len(files))
        result = []
        offset = 0
        for index, item in enumerate(files):
            _require(type(item.get("index")) is int and item["index"] == index)
            priority = item.get("priority")
            _require(type(priority) is int and priority >= 0 and (index != selected or priority > 0))
            name = item.get("name")
            _require(isinstance(name, str) and "\\" not in name and not any(ord(c) < 32 for c in name))
            _require(all(part not in ("", ".", "..") for part in name.split("/")))
            size = _positive(item.get("size"))
            _require(item.get("piece_range") == [offset // length, (offset + size - 1) // length])
            result.append((name, size))
            offset += size
        _require(len({name for name, _ in result}) == len(result))
        return tuple(result)

    @classmethod
    def load(cls, client, infohash: str, row: dict, selected=0, season_packs=False) -> Metadata:
        files = client.torrents_files(torrent_hash=infohash)
        _require(len(files) == 1 or season_packs)
        props = client.torrents_properties(torrent_hash=infohash)
        _require(props.get("infohash_v1") == infohash and not props.get("infohash_v2"))
        length = _positive(props.get("piece_size"))
        _require(length <= MAX_PIECE and length & (length - 1) == 0)
        layout = cls.layout(files, selected, length)
        _require(cls.exclusive(files, selected))
        name, size = layout[selected]
        _require(PurePosixPath(name).suffix.lower() in (".mkv", ".mp4"))
        total = sum(n for _, n in layout)
        _require(props.get("total_size") == total and row.get("total_size") == total)
        count = (total + length - 1) // length
        _require(count == props.get("pieces_num") and count <= 1_000_000)
        start = sum(n for _, n in layout[:selected])
        first, skip = divmod(start, length)
        stop = (start + size + length - 1) // length
        hashes = client.torrents_piece_hashes(torrent_hash=infohash)
        _require(len(hashes) == count)
        relevant = hashes[first:stop]
        _require(all(isinstance(d, str) and re.fullmatch("[a-fA-F0-9]{40}", d) for d in relevant))
        return cls(
            infohash, _positive(row.get("added_on")), name, size, length,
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
    single_selection: bool = True


class TorrentSource:
    """Per authorized task, including the downloader instance. Caller owns the dedicated client."""

    def __init__(self, client, infohash: str, mounts: tuple[Mount, ...], *, selected=0, season_packs=False):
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
        self.meta = Metadata.load(client, infohash, row, selected, season_packs)
        self._edges = tuple(i for i in {0, len(self.meta.digests) - 1} if self.meta.shared(i))
        self._edge_hashes = {}
        self._edge_retry = {}
        self._roots = ()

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
        if row.get("added_on") != m.added or row.get("total_size") != m.total_size:
            self._gone = True
            raise Unavailable("gone")
        files = self._client.torrents_files(torrent_hash=m.infohash)
        try:
            layout = m.layout(files, m.file_index, m.piece_size)
        except Unavailable:
            layout = None
        if layout != m.files:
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
        _require(str(actual) == raw and not raw.startswith("//"))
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
            raise Unavailable("unsupported")
        self._roots = (root, *(r for r in roots if r != root))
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
            counter("dlspeed"), counter("time_active"), counter("eta"),
            availability if type(availability) in (int, float) else None,
            single_selection=m.exclusive(files, m.file_index),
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

    def progress(self, *, force=False, renewing=False) -> Snapshot:
        with self._lock:
            snap = self._refresh(force)
            # An existing lease is bound to one file. Appending more files changes
            # the forecast for a new start, not the identity of the playing file.
            _require(renewing or snap.single_selection)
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

    def _part_matches(self, fd, index, data):
        """libtorrent v1 puts bytes of skipped files in .<infohash>.parts.

        Its big-endian slot table can lag active writes. A fresh single-selection
        download needs at most two slots. Neither a slot nor its header is trusted:
        only the original whole-piece digest can authenticate the file slice.
        """
        m = self.meta
        number = m.first_piece + index
        header = (8 + 4 * m.piece_count + 1023) // 1024 * 1024
        slots = [0, 1]
        if os.pread(fd, 8, 0) == struct.pack(">II", m.piece_count, m.piece_size):
            entry = os.pread(fd, 4, 8 + 4 * number)
            if len(entry) == 4:
                slot = int.from_bytes(entry, "big")
                if slot < m.piece_count:
                    slots.insert(0, slot)
        left = m.piece_offset if index == 0 else 0
        length = min(m.piece_size, m.total_size - number * m.piece_size)
        right = length - left - len(data)
        for slot in dict.fromkeys(slots):
            base = header + slot * m.piece_size
            prefix = os.pread(fd, left, base) if left else b""
            suffix = os.pread(fd, right, base + length - right) if right else b""
            if len(prefix) != left or len(suffix) != right:
                continue
            digest = hashlib.sha1(prefix)
            digest.update(data)
            digest.update(suffix)
            if digest.digest() == m.digests[index]:
                return True
        return False

    def _verify_edge(self, index, data):
        m = self.meta
        for root in self._roots:
            path = root / f".{m.infohash}.parts"
            mounts = [mount for mount in self._mounts if path.is_relative_to(mount.remote)]
            if len(mounts) != 1:
                continue
            try:
                fd = mounts[0].open(path)
                try:
                    if stat.S_ISREG(os.fstat(fd).st_mode) and self._part_matches(fd, index, data):
                        self._edge_hashes[index] = hashlib.sha1(data).digest()
                        return
                finally:
                    os.close(fd)
            except OSError:
                continue
        # No adjacent bytes from a different episode may be sent to the client.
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
                    raise Unavailable("pending")
                data = self._piece(fd, index)
                left = start - m.boundary(index)
                count = min(stop - start, len(data) - left)
                result.extend(memoryview(data)[left : left + count])
                start += count
                index += 1
            return bytes(result)
        finally:
            os.close(fd)
