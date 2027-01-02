"""Advisory admission only. Never substitute a forecast for verified reads or authorization."""

import math
import re
from collections import deque
from dataclasses import dataclass
from itertools import pairwise

# Runs of absent/in-flight pieces. Already downloaded islands cost no further download time.
_MISSING = re.compile(b"[^\x02]+")


@dataclass(frozen=True)
class Forecast:
    ready: bool
    reason: str | None
    minimum_duration_s: int | None = None


def completed_bytes(states, meta):
    """Only complete pieces, clipped at the two file boundaries."""
    piece, size = meta.piece_size, meta.size
    offset = getattr(meta, "piece_offset", 0)
    done = states.count(2) * piece
    if states[0] == 2:
        done -= offset
    if states[-1] == 2:
        done -= len(states) * piece - offset - size
    return done


class DownloadHistory:
    """One torrent incarnation, monotonic time. Includes stalls, never extrapolates a lone burst."""

    def __init__(self):
        self.samples = deque(maxlen=128)
        self.last_prefix_change = 0
        self.last_frontier_change = 0

    def assess(self, snap, meta, duration, *, can_skip=None):
        states = snap.states
        piece, size, now = meta.piece_size, meta.size, snap.updated
        offset = getattr(meta, "piece_offset", 0)
        done = completed_bytes(states, meta)
        gap = _MISSING.search(states)
        prefix = gap.start() if gap else len(states)
        # Only the first isolated hole can be discounted. Keep the actual
        # prefix and completed-byte samples unchanged for every consumer.
        bridge = bool(prefix and gap and gap.end() < len(states)
                      and (gap.end() - prefix) * piece <= (8 << 20))
        next_gap = _MISSING.search(states, gap.end()) if bridge else None
        frontier = (next_gap.start() if next_gap else len(states)) if bridge else prefix
        samples = self.samples
        if samples:
            t, completed, head, old_frontier = samples[-1]
            if now < t or now - t > 20 or completed > done or head > prefix or old_frontier > frontier:
                samples.clear()
        if not samples or prefix != samples[-1][2]:
            self.last_prefix_change = now
        if not samples or frontier != samples[-1][3]:
            self.last_frontier_change = now
        if not samples or now - samples[-1][0] >= 1:
            samples.append((now, done, prefix, frontier))
        while samples and now - samples[0][0] > 180:
            samples.popleft()

        if done == size:
            return Forecast(True, None, 0)
        if not duration or not math.isfinite(duration) or not 0 < duration <= 86400:
            return Forecast(False, "duration")

        def verified():
            return can_skip(prefix * piece - offset, gap.end() * piece - offset,
                            min(size, frontier * piece - offset))

        # With only one bounded gap left the verified landing needs no
        # throughput prediction. Missing bytes are never marked complete.
        if bridge and can_skip and not next_gap and snap.sequential is True and verified():
            return Forecast(True, None, 0)
        if not snap.downloading or snap.sequential is not True or snap.speed == 0:
            return Forecast(False, "stalled")
        if snap.availability is not None and 0 <= snap.availability < 1:
            return Forecast(False, "availability")
        if not prefix or now - samples[0][0] < 12 or len(samples) < 4:
            return Forecast(False, "sampling")

        # Short and sustained throughput measured in *finished* pieces. The two intervals
        # overlap intentionally. Requiring recent progress guards against a fast start
        # followed by a dead swarm. Allow time for large pieces on a slow connection.
        elapsed = now - samples[0][0]
        long_rate = (done - samples[0][1]) / elapsed
        if long_rate <= 0:
            return Forecast(False, "stalled")
        window = min(90, max(15, 3 * piece / long_rate))
        first = next((s for s in reversed(samples) if now - s[0] >= window), samples[0])
        recent = (done - first[1]) / (now - first[0])
        rates = [long_rate, recent]
        if snap.speed is not None:
            rates.append(snap.speed)
        if snap.active:
            rates.append(done / snap.active)
        if snap.eta and snap.eta < 8640000:
            rates.append((size - done) / snap.eta)
        if min(rates) <= 0:
            return Forecast(False, "stalled")

        # Charge extra for observed stops and variability. These are initial engineering
        # margins, not a statistical confidence or a measured probability of completion.
        last_gain = samples[0][0]
        longest = 0
        gains = 0
        for before, after in pairwise(samples):
            longest = max(longest, after[0] - last_gain)
            if after[1] > before[1]:
                last_gain = after[0]
                gains += 1
        if gains < 2:
            return Forecast(False, "sampling")
        spread = min(recent, long_rate) / max(recent, long_rate)
        rate = min(rates) * (0.60 + 0.20 * spread)
        # After a verified skip it is the contiguous run immediately beyond
        # that gap that must grow. Scattered downloads still cannot qualify.
        grace = max(15, 3 * piece / rate)
        blocked = prefix == samples[0][2] or now - self.last_prefix_change > grace
        may_skip = (bridge and can_skip and next_gap and frontier > samples[0][3]
                    and now - self.last_frontier_change <= grace)
        if blocked and not may_skip:
            return Forecast(False, "blocked")
        reserve = max(4, 2 * longest, 2 * piece / rate)
        # At each missing piece, all absent bytes through its end must arrive before
        # playback reaches its start. Within a run of equal-sized pieces the worst
        # ratio is at an endpoint. A short final piece has its own deadline.
        # Use earlier deadlines for variable bitrate and the slow end of a torrent.
        missing = 0
        required = after_skip = 0
        for number, run in enumerate(_MISSING.finditer(states)):
            # This path runs under the per-torrent lock. A highly fragmented
            # torrent does not support a credible sequential delivery forecast.
            if number >= 4096:
                return Forecast(False, "fragmented")
            start = run.start() * piece - offset
            endpoints = (run.start(), run.end() - 1)
            if run.end() * piece - offset > size and run.end() - run.start() > 2:
                endpoints += (run.end() - 2,)
            for index in endpoints:
                end = min(size, (index + 1) * piece - offset)
                arrival = reserve + (missing + end - start) / rate
                fraction = (index * piece - offset) / size
                required = max(required, arrival / (0.90 * fraction))
                if number and may_skip:
                    # Even after jumping, qB may spend time filling the first
                    # hole. Charge those bytes and the full 10 s skip budget.
                    after_skip = max(after_skip, (arrival + 10) / (0.90 * fraction))
            missing += min(size, run.end() * piece - offset) - start
        seconds = math.ceil(required)
        if not blocked and seconds <= duration:
            return Forecast(True, None, seconds)
        if may_skip and math.ceil(after_skip) <= duration and verified():
            return Forecast(True, None, math.ceil(after_skip))
        return Forecast(False, "blocked") if blocked else Forecast(False, "buffering", seconds)
