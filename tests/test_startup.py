"""Use a generated MKV with Cues and a font larger than the entire probe allowance."""

import io
import random
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import av
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trialstream.control import Actor, Binding, Control, Entry, Target, control_routes
from trialstream.index import Gap, NoIndex, VerifiedIO, can_skip_startup_gap, inspect_startup, lookup
from trialstream.source import Snapshot, Unavailable
from trialstream.stream import Session

MIB = 1 << 20
PIECE = 64 << 10


def mkv():
    data = io.BytesIO()
    rng = random.Random(7)
    with av.open(data, "w", format="matroska") as container:
        video = container.add_stream("mpeg4", rate=12)
        codec = video.codec_context
        codec.width, codec.height = 320, 180
        codec.pix_fmt = "yuv420p"
        codec.gop_size = 12
        codec.bit_rate = 6_000_000
        container.add_attachment("fixture.ttf", "application/x-truetype-font", b"Y" * (17 * MIB))
        for i in range(120):
            frame = av.VideoFrame(320, 180, "yuv420p")
            for plane in frame.planes:
                plane.update(rng.randbytes(plane.buffer_size))
            frame.pts = i
            container.mux(video.encode(frame))
        container.mux(video.encode(None))
    return data.getvalue()


class PartialFile:
    def __init__(self, data):
        self.data = data
        self.meta = SimpleNamespace(size=len(data), name="trial.mkv", piece_size=PIECE,
                                    boundary=lambda i: min(i * PIECE, len(data)))
        self.hole = self.end = len(data)
        self.reads = []

    def read(self, start, stop, **flags):
        if self.hole <= start < self.end:
            raise Unavailable("pending")
        if start < self.hole:
            stop = min(stop, self.hole)
        self.reads.append((start, stop))
        return self.data[start:stop]

    def prefix(self):
        return self.hole

    def gap(self, offset, **flags):
        return (self.end, len(self.data)) if self.hole <= offset < self.end else None

    def progress(self, **flags):
        states = bytes(0 if self.hole <= i < self.end else 2 for i in range(0, len(self.data), PIECE))
        return Snapshot(states, (), time.monotonic(), True, True, True)

    def retire(self):
        pass


class StartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = mkv()
        with av.open(io.BytesIO(cls.data)) as container:
            cls.packet = next(p.pos for p in container.demux(container.streams.video[0])
                              if p.pts is not None and p.pts * p.time_base >= 3.5)

    def setUp(self):
        self.source = PartialFile(self.data)

    def test_font_and_unavailable_tail_do_not_block_the_inline_tracks(self):
        s = self.source
        s.hole = self.packet
        self.assertEqual(inspect_startup(s), (0, 10))
        self.assertLess(sum(end - start for start, end in s.reads), MIB)
        self.assertFalse(any(start >= self.packet for start, end in s.reads))
        self.assertEqual(s.read(MIB, MIB + 4), b"YYYY")
        with av.open(io.BytesIO(s.data)) as original:
            self.assertEqual(len(original.streams.attachments), 1)

    def test_gap_in_the_header_and_invalid_element_sizes_fail_closed(self):
        s = self.source
        s.hole, s.end = MIB, 2 * MIB
        with self.assertRaises(Unavailable):
            inspect_startup(s)
        for header in (b"\0", b"\x81", b"\x81\x80", b"\x81\xfe", b"\x81\xff"):
            with self.subTest(header=header), self.assertRaises(NoIndex):
                VerifiedIO(PartialFile(header))._matroska(True)

    def test_missing_video_block_keeps_cue_positions_and_checks_bounds(self):
        s = self.source
        s.hole = self.packet
        s.end = self.packet + 4096
        self.assertTrue(can_skip_startup_gap(s, 0, s.hole, s.end, len(self.data)))
        self.assertFalse(can_skip_startup_gap(s, 1, s.hole, s.end, len(self.data)))
        with patch.object(s, "gap", return_value=(s.end + 1, len(self.data))):
            self.assertFalse(can_skip_startup_gap(s, 0, s.hole, s.end, len(self.data)))
        self.assertFalse(can_skip_startup_gap(s, 0, s.hole, s.end, s.end + 8))
        reply = lookup(s, Gap(s.hole, 0, 0, None, 10000))
        self.assertEqual(reply["state"], "candidate")
        self.assertEqual(reply["offset_bytes"], self.packet)
        self.assertTrue(3500 < reply["resume_ms"] <= 10000)
        self.assertEqual(lookup(s, Gap(s.hole, 0, 0, None, 100))["state"], "waiting")
        # A demuxer may seek into the middle of the first missing run before the first frame.
        interior = lookup(s, Gap(s.hole + 128, 0, 0, None, 10000))
        self.assertEqual(interior["state"], "candidate")
        self.assertEqual(interior["offset_bytes"], self.packet + 128)
        # Never treat a second hole as the first startup gap, even if both fit within 8 MiB.
        second_hole = s.end + PIECE
        with patch.object(s, "gap", side_effect=lambda offset, **_: (
            (second_hole + 4096, len(self.data)) if offset >= second_hole else (s.end, second_hole)
        )):
            self.assertEqual(lookup(s, Gap(second_hole, 0, 0, None, 10000))["state"], "waiting")
        # Far-end growth of the landing island during demux must not discard a verified landing.
        with patch.object(s, "gap", side_effect=[(s.end, len(self.data) - PIECE), (s.end, len(self.data))]):
            self.assertEqual(lookup(s, Gap(s.hole, 2000, 0, None, 10000))["state"], "candidate")
        # Reject opening skips when media start_time is shifted away from zero.
        with patch.object(VerifiedIO, "container") as mock_container:
            mock_container.return_value.__enter__.return_value = SimpleNamespace(start_time=av.time_base)
            self.assertEqual(lookup(s, Gap(s.hole, 0, 0, None, 10000))["state"], "waiting")

    def test_status_open_and_legacy_client_with_one_missing_piece(self):
        s = self.source
        s.hole = self.packet // PIECE * PIECE
        s.end = s.hole + PIECE
        actor = Actor(1, "owner")
        target = Target(history_id=1, subscription_id=1, created_at=1000, media_source="themoviedb",
                        media_id="42", season=1, episode=1, downloader="qb")
        binding = Binding(actor, target, "a" * 40, 1000)
        control = Control(lambda: True, "qb", None, lambda *_: binding, None)
        self.addCleanup(control.close)
        control.entries[binding] = Entry(Session("src", s, lambda: True), time.monotonic())
        app = FastAPI()
        for route in control_routes(control, lambda: actor):
            route.pop("auth", None)
            app.add_api_route(**route)
        body = {"target": target.model_dump(), "source_id": "src", "request_id": "new"}
        enabled = {"startup_skip": "true"}
        with TestClient(app) as client:
            def status(**params):
                return client.post("/status", json=body["target"], params=params).json()
            self.assertEqual(status()["state"], "waiting")
            ready = status(**enabled)
            self.assertEqual(ready["state"], "startable")
            self.assertEqual(ready["candidate_prefix_bytes"], s.hole)
            self.assertEqual(ready["completed_bytes"], len(s.data) - PIECE)
            self.assertEqual(client.post("/open", json=body).status_code, 409)
            self.assertEqual(client.post("/open", params=enabled, json=body).status_code, 200)
            s.end = len(s.data)
            self.assertEqual(client.post("/open", params=enabled, json=dict(body, request_id="next")).status_code, 409)

    def test_opening_lookup_rejects_gap_split_during_demux(self):
        # Three missing pieces shrink into two disjoint gaps while _landing runs:
        # [p1] and [p3], with middle piece [p2] completed mid-probe.
        p1 = self.packet // PIECE * PIECE
        p2 = p1 + PIECE
        p3 = p2 + PIECE
        end = p3 + PIECE
        s = self.source
        s.hole, s.end = p1, end
        split = False

        def gap(offset, **flags):
            if split:
                if p1 <= offset < p2:
                    return (p2, p3)
                if p3 <= offset < end:
                    return (end, len(self.data))
                return None
            return (end, len(self.data)) if p1 <= offset < end else None

        original_read = s.read

        def read(start, stop, **flags):
            nonlocal split
            if start >= end:
                split = True
            return original_read(start, stop, **flags)

        with patch.object(s, "gap", side_effect=gap), patch.object(s, "read", side_effect=read):
            self.assertEqual(lookup(s, Gap(p3, 0, 0, None, 10000))["state"], "waiting")
            self.assertTrue(split)
            # Confirm the split state itself also stays waiting on a follow-up query.
            self.assertEqual(lookup(s, Gap(p3, 0, 0, None, 10000))["state"], "waiting")

    def test_control_retires_source_on_task_time_rejection_and_unauthorized_eviction(self):
        from unittest.mock import Mock

        actor = Actor(1, "owner")
        target = Target(history_id=1, subscription_id=1, created_at=1000, media_source="themoviedb",
                        media_id="42", season=1, episode=1, downloader="qb")
        binding = Binding(actor, target, "a" * 40, 1000)

        # 1) _create fails task_time check after TorrentSource construction.
        rejected_source = Mock(meta=SimpleNamespace(added=2000))
        control = Control(
            lambda: True, "qb", lambda: (object(), (object(),)),
            lambda *_: binding, lambda _instance: object(),
        )
        self.addCleanup(control.close)
        with patch("trialstream.control.TorrentSource", return_value=rejected_source):
            with self.assertRaises(Unavailable) as error:
                control.status(actor, target)
        self.assertEqual(error.exception.reason, "task_time")
        rejected_source.retire.assert_called_once()

        # 2) Existing cached entry becomes unauthorized during status():
        # must evict from entries, revoke live tickets, and retire the source.
        live_source = Mock(meta=SimpleNamespace(size=1024))
        allowed = [True]
        session = Session("src-auth", live_source, lambda: allowed[0])
        control.entries[binding] = Entry(session, time.monotonic())
        grant = control.tickets.issue(session, "req-1")
        self.assertTrue(control.tickets.has_players(session))
        self.assertIn(grant["session_id"], control.tickets.sessions)
        allowed[0] = False
        with self.assertRaises(Unavailable) as gone:
            control.status(actor, target)
        self.assertEqual(gone.exception.state, "gone")
        self.assertNotIn(binding, control.entries)
        self.assertFalse(control.tickets.has_players(session))
        self.assertNotIn(grant["session_id"], control.tickets.sessions)
        live_source.retire.assert_called_once()
