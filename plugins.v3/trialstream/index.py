"""Conservative, bounded MP4/MKV demux through the same verified byte reader as HTTP."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from fractions import Fraction

import av

from .source import TorrentSource, Unavailable

MIB = 1 << 20


class NoIndex(Exception):
    pass


class VerifiedIO:
    """Never let the demuxer open a path, read a hole as EOF, or scan an entire movie."""

    def __init__(self, source: TorrentSource):
        self.source = source
        self.offset = 0
        self.remaining = 16 * MIB
        self.operations = 2048
        self.deadline = time.monotonic() + 1.5
        self.failed = False

    def check(self):
        self.operations -= 1
        if self.failed or self.operations < 0 or time.monotonic() > self.deadline:
            self.failed = True
            raise NoIndex

    def seek(self, delta, whence):
        self.check()
        if whence == 0x10000:
            return self.source.meta.size
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self.offset, os.SEEK_END: self.source.meta.size}
        if whence not in base or not 0 <= base[whence] + delta <= self.source.meta.size:
            self.failed = True
            raise NoIndex
        self.offset = base[whence] + delta
        return self.offset

    def tell(self):
        return self.offset

    def read(self, size):
        self.check()
        stop = min(self.offset + size, self.source.meta.size)
        if size < 0 or stop - self.offset > self.remaining:
            self.failed = True
            raise NoIndex
        if stop == self.offset:
            return b""
        try:
            data = self.source.read(self.offset, stop, probe=True)
        except Exception:
            self.failed = True
            raise
        self.offset += len(data)
        self.remaining -= len(data)
        return data

    def _moov(self):
        # Read only the top-level headers, skipping mdat by its declared size.
        # An unavailable tail must not be silently interpreted as a shorter movie.
        size = self.source.meta.size
        start = 0
        for _ in range(128):
            self.seek(start, os.SEEK_SET)
            header = self.read(8)
            if len(header) != 8:
                raise NoIndex
            length = int.from_bytes(header[:4], "big")
            width = 8
            if length == 0:
                length = size - start
            elif length == 1:
                extended = self.read(8)
                if len(extended) != 8:
                    raise NoIndex
                length = int.from_bytes(extended, "big")
                width = 16
            if length < width or start + length > size:
                raise NoIndex
            if header[4:] == b"moov":
                if length > 6 * MIB:
                    raise NoIndex
                while self.offset < start + length:
                    if not self.read(start + length - self.offset):
                        raise NoIndex
                self.seek(0, os.SEEK_SET)
                return
            start += length
        raise NoIndex

    def container(self):
        mkv = self.source.meta.name.lower().endswith(".mkv")
        if not mkv:
            self._moov()
        return av.open(
            self,
            format="matroska" if mkv else "mov",
            options={
                "probesize": "524288",
                "analyzeduration": "500000",
                "protocol_whitelist": "none",
                "enable_drefs": "0",
                "use_absolute_path": "0",
                "max_streams": "64",
                "max_index_size": "16777216",
            },
        )


def inspect_startup(source: TorrentSource) -> tuple[int, float | None] | None:
    """Return the single primary video stream index, not a promise of first frame."""
    if source.prefix() < min(MIB, source.meta.size):
        return None
    reader = VerifiedIO(source)
    try:
        with reader.container() as container:
            if len(container.streams.video) != 1:
                return None
            video = container.streams.video[0]
            if not video.codec_context.width or not video.codec_context.height:
                return None
            first = next(container.demux(video))
            reader.check()
            if first.is_keyframe and first.size and not first.is_corrupt:
                # Prefer the video timeline. An unusually long subtitle track can
                # inflate container.duration and understate the required download rate.
                lengths = []
                if container.duration and container.duration > 0:
                    lengths.append(container.duration / av.time_base)
                if video.duration and video.duration > 0 and video.time_base:
                    lengths.append(float(video.duration * video.time_base))
                return video.index, min(lengths, default=None)
    except (NoIndex, av.FFmpegError, StopIteration, ValueError, OverflowError):
        return None
    return None


def startup(source: TorrentSource) -> int | None:
    probe = inspect_startup(source)
    return probe[0] if probe else None


@dataclass(frozen=True)
class Gap:
    offset_bytes: int
    playable_until_ms: int
    video_stream_index: int
    audio_stream_index: int | None
    max_skip_ms: int


def _independent(packet, video):
    """Reject non-IDR open GOPs, even when the container sets the sync flag."""
    if not packet.is_keyframe or packet.is_corrupt or not 0 < packet.size <= 8 * MIB:
        return False
    codec = video.codec_context
    config = codec.extradata or b""
    data = bytes(packet)
    if codec.name == "mpeg4" and config:
        start = data.find(b"\0\0\x01\xb6")
        return 0 <= start < len(data) - 4 and data[start + 4] >> 6 == 0
    index = {"h264": 4, "hevc": 21}.get(codec.name)
    if index is None or len(config) <= index or config[0] != 1:
        return False
    width = (config[index] & 3) + 1
    pos = 0
    for _ in range(256):
        if pos + width >= len(data):
            return False
        length = int.from_bytes(data[pos : pos + width], "big")
        pos += width
        if not length or pos + length > len(data):
            return False
        if codec.name == "h264":
            kind = data[pos] & 31
            if 1 <= kind <= 5:
                return kind == 5
        else:
            kind = (data[pos] >> 1) & 63
            if kind < 32:
                return kind in (19, 20)
        pos += length
    return False


def _entry(container, video, query, begin, end, origin, reader):
    # Prime lazy Matroska Cues at the origin. Seeking past a sparse index may scan a missing cluster.
    tick = video.time_base
    target = (origin + Fraction(query.playable_until_ms, 1000)) / tick
    if "matroska" in container.format.name:
        container.seek(int(origin / tick), stream=video, backward=True)
    entries = video.index_entries
    left, right = 0, len(entries)
    while left < right:
        mid = (left + right) // 2
        if entries[mid].timestamp < target:
            left = mid + 1
        else:
            right = mid
    for i in range(left, min(left + 1024, len(entries))):
        reader.check()
        entry = entries[i]
        if (entry.timestamp * tick - origin) * 1000 > query.playable_until_ms + query.max_skip_ms:
            break
        if entry.is_keyframe and begin <= entry.pos < end:
            return entry.timestamp, entry.pos
    raise NoIndex


def _landing(container, reader, query, begin, end):
    if container.start_time is None or len(container.streams.video) != 1:
        return None
    video = container.streams.video[0]
    if video.index != query.video_stream_index or not video.time_base:
        return None
    tracks = [video]
    if container.streams.audio or query.audio_stream_index is not None:
        audio = next((s for s in container.streams.audio if s.index == query.audio_stream_index), None)
        if audio is None:
            return None
        tracks.append(audio)
    origin = Fraction(container.start_time, av.time_base)
    timestamp, position = _entry(container, video, query, begin, end, origin, reader)
    container.seek(timestamp, stream=video, backward=False)
    resume = None
    first, last = {}, {}
    for packet in container.demux(*tracks):
        reader.check()
        # Interleaved audio may precede the selected video keyframe by a few KiB.
        # Keep both streams inside the same contiguous verified island.
        lower = position if packet.stream.index == video.index else begin
        if packet.pos is None or not lower <= packet.pos < end or packet.is_corrupt:
            return None
        if packet.pts is None or not packet.time_base or not packet.size or packet.pos + packet.size > end:
            return None
        pts = round((packet.pts * packet.time_base - origin) * 1000)
        index = packet.stream.index
        if index == video.index and resume is None:
            if not _independent(packet, video):
                return None
            resume = pts
            if not 0 < resume - query.playable_until_ms <= query.max_skip_ms:
                return None
        first.setdefault(index, pts)
        if index in last and abs(pts - last[index]) > 500:
            return None
        last[index] = pts
        if resume is not None and len(last) == len(tracks) and min(last.values()) >= resume + 1000:
            if any(abs(start - resume) > 250 for start in first.values()):
                return None
            return resume
    return None


def lookup(source: TorrentSource, query: Gap) -> dict:
    waiting = {"state": "waiting", "retry_after_s": 1}
    try:
        bounds = source.gap(query.offset_bytes, force=True)
        if bounds is None:
            source.read(query.offset_bytes, query.offset_bytes + 1)
            return {"state": "filled"}
        reader = VerifiedIO(source)
        with reader.container() as container:
            resume = _landing(container, reader, query, *bounds)
            reader.check()
        if resume is None:
            return waiting
        current = source.gap(query.offset_bytes, force=True)
        if current is None:
            source.read(query.offset_bytes, query.offset_bytes + 1)
            return {"state": "filled"}
        if current != bounds:
            return waiting
        return {"state": "candidate", "resume_ms": resume, "offset_bytes": query.offset_bytes}
    except Unavailable as error:
        if error.state not in ("pending", "moving"):
            raise
    except (NoIndex, av.FFmpegError, ValueError, OverflowError):
        pass
    return waiting
