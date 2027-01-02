"""Conservative, bounded MP4/MKV demux through the same verified byte reader as HTTP."""

from __future__ import annotations

import os
import time
from bisect import bisect_left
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
        self.voids = {}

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
        for start, replacement in self.voids.items():
            left = max(start, self.offset)
            right = min(start + len(replacement), self.offset + len(data))
            if left < right:
                data = data[:left - self.offset] + replacement[left - start:right - start] + data[right - self.offset:]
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

    def _element(self, offset, limit):
        """Read one bounded EBML header. The all-ones size denotes an unknown end."""
        self.seek(offset, os.SEEK_SET)
        header = self.read(min(12, limit - offset))
        if not header or not header[0]:
            raise NoIndex
        width = 9 - header[0].bit_length()
        if width > 4 or len(header) <= width or not header[width]:
            raise NoIndex
        length = 9 - header[width].bit_length()
        if width + length > len(header):
            raise NoIndex
        key = int.from_bytes(header[:width], "big")
        mask = (1 << (7 * length)) - 1
        size = int.from_bytes(header[width:width + length], "big") & mask
        body = offset + width + length
        end = None if size == mask else body + size
        if end is not None and end > limit:
            raise NoIndex
        return key, body, end

    def _matroska(self, startup):
        # Only the probe sees same-length EBML Void elements. The player and
        # all hashing use the untouched file. Cues remain available for seeks.
        limit = self.source.meta.size
        offset = 0
        in_segment = False
        skip = {}
        seen = set()
        for _ in range(128):
            key, body, end = self._element(offset, limit)
            if not in_segment:
                if key == 0x18538067:  # Segment may have an unknown length.
                    limit = end or limit
                    in_segment = True
                    offset = body
                    continue
            elif key == 0x1F43B675:  # First Cluster
                if startup and self.source.prefix() < body:
                    raise Unavailable("pending")
                if {0x1549A966, 0x1654AE6B} <= seen:  # Info and Tracks are inline.
                    self.voids = skip
                self.seek(0, os.SEEK_SET)
                return
            if end is None or end >= limit:
                raise NoIndex
            if in_segment:
                seen.add(key)
                if key == 0x1941A469 or (startup and key == 0x114D9B74):  # Attachments, SeekHead
                    # Replace the ID and size only. libavformat seeks past the
                    # payload without consuming the font files or trailing tags.
                    for width in range(1, 9):
                        size = end - offset - 1 - width
                        if 0 <= size < (1 << (7 * width)) - 1:
                            skip[offset] = b"\xec" + ((1 << (7 * width)) | size).to_bytes(width, "big")
                            break
                    else:
                        raise NoIndex
            offset = end
        raise NoIndex

    def container(self, *, startup=False):
        mkv = self.source.meta.name.lower().endswith(".mkv")
        if mkv:
            self._matroska(startup)
        else:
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
        with reader.container(startup=True) as container:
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


def _landing(container, reader, query, begin, end, *, all_audio=False):
    if container.start_time is None or len(container.streams.video) != 1:
        return None
    video = container.streams.video[0]
    if video.index != query.video_stream_index or not video.time_base:
        return None
    tracks = [video]
    if all_audio:
        tracks.extend(container.streams.audio)
    elif container.streams.audio or query.audio_stream_index is not None:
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


def can_skip_startup_gap(source, video_index, start, begin, end):
    """Preflight one real gap. The player will recheck it at its actual clock and audio track."""
    try:
        if not (0 < start < begin < end <= source.meta.size and begin - start <= 8 * MIB):
            return False
        reader = VerifiedIO(source)
        with reader.container() as container:
            if container.start_time is None or abs(container.start_time) >= av.time_base * 0.3:
                return False
            if len(container.streams.video) != 1:
                return False
            video = container.streams.video[0]
            if video.index != video_index or not video.time_base:
                return False
            origin = Fraction(container.start_time, av.time_base)
            # A cue before the hole is a conservative lower bound only if its
            # picture is readable. Never infer a skip duration from file size.
            if "matroska" in container.format.name:
                container.seek(int(origin / video.time_base), stream=video, backward=True)
            entries = video.index_entries
            high = bisect_left(entries, start, key=lambda item: item.pos)
            anchor = 0
            for i in range(high - 1, max(-1, high - 1025), -1):
                reader.check()
                cue = entries[i]
                # Leave room for demux read-ahead. A Matroska Cue may point
                # at the header of the very packet whose payload is missing.
                if not cue.is_keyframe or cue.pos < 0 or cue.pos + max(65536, cue.size) > start:
                    continue
                estimate = int((cue.timestamp * video.time_base - origin) * 1000)
                if estimate <= 0:
                    break
                container.seek(cue.timestamp, stream=video, backward=True)
                packet = next(container.demux(video))
                if (packet.pos is None or not cue.pos <= packet.pos < start or packet.pos + packet.size > start
                        or packet.pts is None or not packet.time_base or not _independent(packet, video)):
                    return False
                anchor = max(0, min(estimate, int((packet.pts * packet.time_base - origin) * 1000)))
                break
            query = Gap(start, anchor, video_index, None, 10_000)
            resume = _landing(container, reader, query, begin, end, all_audio=True)
            reader.check()
        if resume is None:
            return False
        # If qB changed the gap while we demuxed, let the next poll reassess
        # it. Growth at the far end of the landing interval is harmless.
        current = source.gap(start, force=True)
        return bool(current and current[0] == begin and current[1] >= end and source.prefix() == start)
    except (NoIndex, av.FFmpegError, StopIteration, ValueError, OverflowError, Unavailable):
        return False


def _is_opening_gap(source: TorrentSource, offset_bytes: int, begin: int) -> bool:
    start = source.prefix()
    first = source.gap(start) if 0 < start <= offset_bytes else None
    return bool(first is not None and first[0] == begin and begin - start <= 8 * MIB)


def lookup(source: TorrentSource, query: Gap) -> dict:
    waiting = {"state": "waiting", "retry_after_s": 1}
    try:
        bounds = source.gap(query.offset_bytes, force=True)
        if bounds is None:
            source.read(query.offset_bytes, query.offset_bytes + 1)
            return {"state": "filled"}
        opening = query.playable_until_ms == 0
        if opening and not _is_opening_gap(source, query.offset_bytes, bounds[0]):
            return waiting
        reader = VerifiedIO(source)
        with reader.container() as container:
            if opening and (container.start_time is None or abs(container.start_time) >= av.time_base * 0.3):
                return waiting
            resume = _landing(container, reader, query, *bounds,
                              all_audio=opening and query.audio_stream_index is None)
            reader.check()
        if resume is None:
            return waiting
        current = source.gap(query.offset_bytes, force=True)
        if current is None:
            source.read(query.offset_bytes, query.offset_bytes + 1)
            return {"state": "filled"}
        if current[0] != bounds[0] or current[1] < bounds[1]:
            return waiting
        if opening and not _is_opening_gap(source, query.offset_bytes, bounds[0]):
            return waiting
        return {"state": "candidate", "resume_ms": resume, "offset_bytes": query.offset_bytes}
    except Unavailable as error:
        if error.state not in ("pending", "moving"):
            raise
    except (NoIndex, av.FFmpegError, ValueError, OverflowError):
        pass
    return waiting
