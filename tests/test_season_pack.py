"""A single MP-selected episode inside an unaligned, multi-file v1 torrent."""

import base64
import hashlib
import struct
import tempfile
import time
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from trialstream.control import Actor, Control, Target, control_routes, resolve
from trialstream.forecast import DownloadHistory
from trialstream.index import VerifiedIO
from trialstream.source import Mount, TorrentSource, Unavailable
from trialstream.stream import data_routes


def digest(data):
    return hashlib.sha1(data).digest()


class SeasonPackTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "pack").mkdir()
        self.video = self.root / "pack" / "ep05.mkv.!qB"
        self.video.write_bytes(b"abcdefgh")
        self.infohash = "a" * 40
        self.parts = self.root / f".{self.infohash}.parts"
        # The slot table may not yet be flushed. The tail arrived first.
        self.parts.write_bytes(bytes(1024) + b"\0\0YYXX\0\0")
        self.mounts = (Mount(PurePosixPath("/downloads"), self.root),)
        self.row = {
            "hash": self.infohash,
            "infohash_v1": self.infohash,
            "state": "downloading",
            "added_on": int(time.time()),
            "total_size": 20,
            "save_path": "/downloads",
            "content_path": "/downloads/pack",
            "seq_dl": True,
            "availability": 0.1,
        }
        self.files = [
            {"index": 0, "name": "pack/ep04.mkv", "priority": 0, "size": 6, "piece_range": [0, 1]},
            {
                "index": 1,
                "name": "pack/ep05.mkv",
                "priority": 1,
                "size": 8,
                "piece_range": [1, 3],
                "availability": 2,
            },
            {"index": 2, "name": "pack/ep06.mkv", "priority": 0, "size": 6, "piece_range": [3, 4]},
        ]
        self.states = [0, 2, 2, 2, 0]
        self.hashes = [digest(block).hex() for block in (b"XXXX", b"XXab", b"cdef", b"ghYY", b"YYYY")]
        self.qb = SimpleNamespace(
            torrents_info=lambda **_: [self.row],
            torrents_files=lambda **_: self.files,
            torrents_properties=lambda **_: {
                "infohash_v1": self.infohash,
                "total_size": 20,
                "piece_size": 4,
                "pieces_num": 5,
            },
            torrents_piece_hashes=lambda **_: self.hashes,
            torrents_piece_states=lambda **_: self.states,
        )
        self.actor = Actor(4, "local-owner")
        self.target = Target(
            history_id=8,
            subscription_id=9,
            created_at=self.row["added_on"],
            media_source="tmdb",
            media_id="6",
            season=1,
            episode=5,
            downloader="qb",
            season_packs=True,
        )
        self.selection = {"qb": [[1, 1]]}
        self.record = SimpleNamespace(
            id=8,
            type="电视剧",
            media_source="tmdb",
            media_id="6",
            seasons="S01",
            episodes="E05",
            episode_group=None,
            downloader="qb",
            download_hash=self.infohash,
            date=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.row["added_on"])),
            note={
                "subscription_download": {
                    "subscription_id": 9,
                    "submission_type": "initial",
                    "initial_episodes": [5],
                },
                "confirmed_selection": {"version": 3, "downloaders": self.selection},
            },
        )

    def binding(self, actor, target):
        def owned(owner, keys):
            return {keys[0]: getattr(self, "created", self.record)} if owner == self.actor.owner else {}

        return resolve(actor, target, lambda _: self.record, owned, lambda _: getattr(self, "previous", None))

    def source(self, **kw):
        return TorrentSource(self.qb, self.infohash, self.mounts, selected=1, **kw)

    def prepare_append(self):
        self.actor = Actor(4, "local-owner", "viewer")
        self.record.username = self.actor.name
        self.selection["qb"] = [[0, 1]]
        self.files[0]["priority"] = 1
        self.row.update(time_active=86400, eta=99999)
        (self.root / "pack/ep04.mkv").write_bytes(b"XXXXXX")
        original = SimpleNamespace(**vars(self.record))
        original.id = self.record.id - 1
        original.episodes = "E04"
        original.episode_group = "previous-group"
        original.note = {"confirmed_selection": {"version": 3, "downloaders": {"qb": [[0, 0]]}}}
        self.created = original
        self.record.date = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        self.row["added_on"] = int(time.time()) - 3600
        original.date = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.row["added_on"]))

    def test_append_counts_only_new_episode_and_verifies_neighbor_without_parts(self):
        self.prepare_append()
        self.parts.unlink()
        self.states[:] = [2, 2, 0, 0, 0]
        source = TorrentSource(self.qb, self.infohash, self.mounts, selected=1, season_packs=True,
                               previous=frozenset({0}))
        snap = source.progress()
        self.assertIsNone(snap.active)
        self.assertIsNone(snap.eta)
        self.assertEqual(source.read(0, 8), b"ab")
        client, _ = self.client_for_episode()
        target = self.target.model_dump()
        with patch("trialstream.control.inspect_startup", return_value=(0, 90)):
            status = client.post("/status", json=target).json()
            self.assertEqual(status["state"], "waiting")
            self.assertEqual(status["completed_bytes"], 2)
            self.assertEqual(status["size_bytes"], 8)
            self.assertEqual(status["candidate_prefix_bytes"], 2)
        self.states[2:4] = [2, 2]
        self.parts.write_bytes(bytes(1024) + b"\0\0YY")
        query = {"target": target, "source_id": status["source_id"], "request_id": "append"}
        with patch("trialstream.control.startup", return_value=0):
            grant = client.post("/open", json=query)
            self.assertEqual(grant.status_code, 200)
        headers = {"X-Trial-Ticket": grant.json()["ticket"], "Range": "bytes=0-100"}
        self.assertEqual(client.get("/stream", headers=headers).content, b"abcdefgh")
        self.created.id += 10
        self.assertEqual(client.get("/stream", headers=headers).status_code, 403)

    def test_new_neighbor_after_open_verifies_uncached_tail_and_handoff(self):
        self.states[3] = 0
        stream = self.source(season_packs=True)
        moved = self.source(season_packs=True)
        for source in (stream, moved):
            source.progress()
        self.files[2]["priority"] = 1
        self.states[3] = 2
        self.parts.unlink()
        (self.root / "pack/ep06.mkv.!qB").write_bytes(b"YY")
        stream.progress(force=True, renewing=True)
        self.assertEqual(stream.read(6, 8), b"gh")
        self.video.rename(self.root / "organized.mkv")
        self.assertEqual(
            moved.handoff_hashes({"path": "/downloads/organized.mkv"}, lambda: self.mounts),
            tuple(map(digest, (b"ab", b"cdef", b"gh"))),
        )

    def test_shared_piece_combines_both_directories_and_skipped_subtitles(self):
        self.prepare_append()
        self.row.update(download_path="/downloads", save_path="/downloads/final")
        (self.root / "final/pack").mkdir(parents=True)
        (self.root / "pack/ep04.mkv").unlink()
        (self.root / "final/pack/ep04.mkv").write_bytes(b"XXXXX")
        (self.root / "pack/ep06.mkv.!qB").write_bytes(b"YYYYY")
        self.files[0]["size"] = self.files[2]["size"] = 5
        self.files.insert(1, dict(name="pack/ep04.ass", size=1, priority=0, piece_range=[1, 1]))
        self.files.insert(3, dict(name="pack/ep05.ass", size=1, priority=0, piece_range=[3, 3]))
        for i, item in enumerate(self.files):
            item["index"] = i

        def source():
            return TorrentSource(self.qb, self.infohash, self.mounts, selected=2, season_packs=True,
                                 previous=frozenset({0}))

        # Left is X from disk + X from slot 1. Right is Y from slot 0 + Y from disk.
        self.parts.write_bytes(bytes(1024) + b"\0\0Y\0\0X\0\0")
        self.assertEqual(source().read(0, 8), b"abcdefgh")
        self.parts.write_bytes(bytes(1024) + b"\0\0Y\0\0Z\0\0")
        with patch("trialstream.source.time.sleep"), self.assertRaisesRegex(Unavailable, "corrupt"):
            source().read(0, 2)

    def test_late_slot_table_and_newly_selected_neighbor_share_the_tail(self):
        # The next video starts partway through the piece after a skipped subtitle.
        self.files[2]["size"] = 5
        self.files[2]["index"] = 3
        self.files.insert(2, dict(index=2, name="pack/ep05.ass", size=1, priority=0, piece_range=[3, 3]))
        self.states[3] = 0
        source = self.source(season_packs=True)
        moved = self.source(season_packs=True)
        source.progress()
        moved.progress()
        self.states[3] = 2
        self.files[3]["priority"] = 1
        (self.root / "pack/ep06.mkv.!qB").write_bytes(b"Y")
        (self.root / "pack/ep05.ass").write_bytes(b"\0")
        header = struct.pack(">IIiiiii", 5, 4, 0, 1, -1, -1, -1)
        self.parts.write_bytes(header.ljust(1024, b"\0") + bytes(8) + b"\0\0Y")
        source.progress(force=True, renewing=True)
        self.assertEqual(source.read(6, 8), b"gh")

        # qB is removed before the other player can refresh file priorities.
        self.video.rename(self.root / "organized.mkv")
        self.assertEqual(
            moved.handoff_hashes({"path": "/downloads/organized.mkv"}, lambda: self.mounts),
            tuple(map(digest, (b"ab", b"cdef", b"gh"))),
        )

    def test_unmapped_slot_outside_scan_budget_waits_then_verifies_after_flush(self):
        self.files[2].update(size=386, piece_range=[3, 99])
        self.row["total_size"] = 400
        self.states[3] = 0
        self.states.extend([0] * 95)
        self.hashes.extend(["0" * 40] * 95)
        self.qb.torrents_properties = lambda **_: {
            "infohash_v1": self.infohash, "total_size": 400, "piece_size": 4, "pieces_num": 100,
        }
        # 100 slots, but the table does not identify slot 50 until the next flush.
        slots = bytearray(400)
        slots[200:202] = b"XX"
        header = bytearray(struct.pack(">II", 100, 4) + b"\xff" * 1016)
        self.parts.write_bytes(header + slots)
        source = self.source(season_packs=True)
        with self.assertRaisesRegex(Unavailable, "pending"):
            source.read(0, 2)
        struct.pack_into(">I", header, 12, 50)
        self.parts.write_bytes(header + slots)
        self.assertEqual(source.read(0, 2), b"ab")

    def test_stale_temporary_video_and_unselected_placeholder_cannot_mask_valid_slices(self):
        self.prepare_append()
        self.row.update(download_path="/downloads", save_path="/downloads/final")
        (self.root / "final/pack").mkdir(parents=True)
        (self.root / "final/pack/ep04.mkv").write_bytes(b"XXXXX")
        (self.root / "pack/ep04.mkv").write_bytes(b"ZZZZZ")
        (self.root / "pack/ep04.ass").write_bytes(b"\0")
        self.files[0]["size"] = 5
        self.files.insert(1, dict(name="pack/ep04.ass", size=1, priority=0, piece_range=[1, 1]))
        for i, item in enumerate(self.files):
            item["index"] = i
        self.parts.write_bytes(bytes(1024) + b"\0\0YY\0X\0\0")
        source = TorrentSource(self.qb, self.infohash, self.mounts, selected=2, season_packs=True,
                               previous=frozenset({0}))
        self.assertEqual(source.read(0, 2), b"ab")

    def test_append_allows_metadata_delay_but_rejects_readded_or_old_task(self):
        self.prepare_append()
        for lag in (11, 60, -10, 61, -11):
            self.created.date = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.row["added_on"] + lag))
            client, _ = self.client_for_episode()
            with self.subTest(lag=lag), patch("trialstream.control.inspect_startup", return_value=(0, 90)):
                reply = client.post("/status", json=self.target.model_dump()).json()
                if -10 <= lag <= 60:
                    self.assertEqual(reply["state"], "startable")
                else:
                    self.assertEqual(reply["reason"], "task_time")
                    self.assertFalse(reply["retryable"])

    def test_append_never_uses_an_unverified_neighbor(self):
        self.prepare_append()
        self.parts.unlink()
        adjacent = self.root / "pack/ep04.mkv"
        adjacent.write_bytes(b"XXXXZZ")
        for symlink in (False, True):
            if symlink:
                adjacent.unlink()
                real = self.root / "outside"
                real.write_bytes(b"XXXXXX")
                adjacent.symlink_to(real)
            source = TorrentSource(self.qb, self.infohash, self.mounts, selected=1, season_packs=True,
                                   previous=frozenset({0}))
            with patch("trialstream.source.time.sleep"), self.assertRaisesRegex(Unavailable, "corrupt"):
                source.read(0, 2)

    def test_append_requires_owner_same_user_and_exactly_one_new_index(self):
        self.prepare_append()
        self.assertEqual(self.binding(self.actor, self.target).file_index, 1)
        for actor in (Actor(1, "another", "viewer"), Actor(4, "local-owner", "other")):
            with self.assertRaises(Unavailable):
                self.binding(actor, self.target)
        for selection in ([[0, 2]], [[0, 0]], [[1, 1]], [[0, 1], [1, 2]], [[0, 2**40]]):
            self.selection["qb"] = selection
            with self.assertRaises(Unavailable):
                self.binding(self.actor, self.target)
        self.selection["qb"] = [[0, 1]]
        self.created.media_id = "other"
        with self.assertRaises(Unavailable):
            self.binding(self.actor, self.target)

    def test_append_uses_previous_receipt_even_with_interleaved_history_and_nonsequential_files(self):
        self.prepare_append()
        self.created.id -= 4
        previous = SimpleNamespace(**vars(self.created))
        previous.id += 2
        previous.note = {"confirmed_selection": {"version": 3, "downloaders": {"qb": [[0, 0], [2, 2]]}}}
        self.selection["qb"] = [[0, 2]]
        with self.assertRaises(Unavailable):
            self.binding(self.actor, self.target)
        self.previous = previous
        self.assertEqual(self.binding(self.actor, self.target).file_index, 1)
        previous.download_hash = "b" * 40
        with self.assertRaises(Unavailable):
            self.binding(self.actor, self.target)

    def test_status_reason_and_retry_policy_are_distinct_and_do_not_leak_paths(self):
        client, _ = self.client_for_episode()
        target = self.target.model_dump()

        def check(reason, retry):
            reply = client.post("/status", json=target).json()
            self.assertEqual(reply["reason"], reason)
            self.assertEqual(reply["retryable"], retry)
            self.assertNotIn(self.infohash, str(reply))
            self.assertNotIn("ep05", str(reply))

        for reason in ("piece_size", "piece_count", "hash_count", "piece_hashes", "torrent_size", "task_time"):
            with patch.object(TorrentSource, "__init__", side_effect=Unavailable("unsupported", reason)):
                check(reason, False)
        with patch.dict(self.files[1], priority=0):
            check("file_priority", True)
        with patch.dict(self.files[1], name="pack/ep05.avi"):
            check("container", False)
        with patch.dict(self.files[2], piece_range=[0, 4]):
            check("piece_layout", True)
        with patch.dict(self.row, content_path="/other"):
            check("content_root", True)
        with patch("trialstream.control.inspect_startup", return_value=(0, 90)):
            check(None, True)

    def test_first_and_last_episode_use_only_the_selected_side_of_a_shared_piece(self):
        for index, data, states, slot, pieces in (
            (0, b"XXXXXX", [2, 2, 0, 0, 0], b"\0\0ab", (b"XXXX", b"XX")),
            (2, b"YYYYYY", [0, 0, 0, 2, 2], b"gh\0\0", (b"YY", b"YYYY")),
        ):
            with self.subTest(index=index):
                self.selection["qb"] = [[index, index]]
                for f in self.files:
                    f["priority"] = int(f["index"] == index)
                self.states[:] = states
                self.parts.write_bytes(bytes(1024) + slot)
                (self.root / self.files[index]["name"]).write_bytes(data)
                chosen = self.binding(self.actor, self.target).file_index
                self.assertEqual(chosen, index)
                source = TorrentSource(self.qb, self.infohash, self.mounts, selected=chosen, season_packs=True)
                self.assertEqual(source.read(0, len(data)), data)
                self.assertEqual(source.handoff_hashes({}, tuple), tuple(map(digest, pieces)))

    def test_whole_piece_authentication_and_file_relative_offsets(self):
        source = self.source(season_packs=True)
        self.states[2] = 0
        snap = source.progress()
        self.assertEqual(snap.states, bytes([2, 0, 2]))
        self.assertEqual(snap.availability, 2)
        self.assertEqual(source.prefix(), 2)
        self.assertEqual(source.read(0, 8), b"ab")
        self.assertEqual(source.read(1, 8), b"b")
        self.assertEqual(source.contiguous_bytes(1), 1)
        self.assertEqual(source.gap(2), (6, 8))
        self.assertEqual(source.read(6, 8), b"gh")
        with self.assertRaisesRegex(Unavailable, "pending"):
            source.read(2, 8)
        with self.assertRaisesRegex(Unavailable, "unsatisfiable"):
            source.read(0, 9)
        history = DownloadHistory()
        self.assertFalse(history.assess(snap, source.meta, 100).ready)
        self.assertEqual(history.samples[0][1], 4)
        self.states[2] = 2
        self.assertTrue(history.assess(source.progress(force=True), source.meta, 100).ready)
        self.assertEqual(source.read(0, 8), b"abcdefgh")
        self.assertEqual(source.prefix(), 8)

    def test_receipt_and_live_selection_must_authorize_exactly_one_matching_file(self):
        self.assertEqual(self.binding(self.actor, self.target).file_index, 1)
        with self.assertRaisesRegex(Unavailable, "unsupported"):
            self.source(season_packs=False)
        with self.assertRaisesRegex(Unavailable, "unsupported"):
            TorrentSource(self.qb, self.infohash, self.mounts, selected=0, season_packs=True)
        for value in [[], [[0, 1]], [[1, 1], [2, 2]], [[True, 1]], [[-1, -1]], [[0]], "1"]:
            self.selection["qb"] = value
            with self.assertRaisesRegex(Unavailable, "unsupported"):
                self.binding(self.actor, self.target)
        self.selection["other"] = [[0, 2]]
        del self.selection["qb"]
        with self.assertRaisesRegex(Unavailable, "unsupported"):
            self.binding(self.actor, self.target)
        self.selection["qb"] = [[1, 1]]
        self.assertEqual(self.binding(self.actor, self.target).file_index, 1)
        source = self.source(season_packs=True)
        self.assertEqual(source.read(0, 8), b"abcdefgh")
        self.files[0]["priority"] = 1
        with self.assertRaisesRegex(Unavailable, "unsupported"):
            self.source(season_packs=True)
        with self.assertRaisesRegex(Unavailable, "unsupported"):
            source.progress(force=True)
        self.assertEqual(source.read(0, 8), b"abcdefgh")
        self.files[1]["priority"] = 0
        with self.assertRaisesRegex(Unavailable, "gone"):
            source.progress(force=True)
        with self.assertRaisesRegex(Unavailable, "gone"):
            source.read(0, 8)

    def test_unsafe_paths_and_changed_geometry_fail_closed(self):
        for key, value in [("index", 0), ("name", "../escape.mkv"), ("size", 9), ("piece_range", [1, 4])]:
            with patch.dict(self.files[1], {key: value}), self.assertRaisesRegex(Unavailable, "unsupported"):
                self.source(season_packs=True)
        self.row["content_path"] = "/downloads/another"
        with self.assertRaisesRegex(Unavailable, "unsupported"):
            self.source(season_packs=True).progress()

    def test_part_table_and_missing_or_corrupted_neighbor_bytes(self):
        header = struct.pack(">IIiiiii", 5, 4, -1, 3, -1, 2, -1)
        self.parts.write_bytes(header.ljust(1024, b"\0") + bytes(8) + b"\0\0YYXX\0\0")
        self.assertEqual(self.source(season_packs=True).read(0, 8), b"abcdefgh")
        self.parts.write_bytes(bytes(1024) + b"\0\0YYZZ\0\0")
        with patch("trialstream.source.time.sleep"), self.assertRaisesRegex(Unavailable, "corrupt"):
            self.source(season_packs=True).read(0, 2)
        self.parts.unlink()
        self.parts.symlink_to(self.video)
        source = self.source(season_packs=True)
        source.progress()
        with patch("trialstream.source.time.sleep"), self.assertRaisesRegex(Unavailable, "corrupt"):
            source.read(0, 2)

    def test_reading_middle_saves_newly_complete_tail_before_both_files_disappear(self):
        source = self.source(season_packs=True)
        self.states[3] = 0
        with patch("trialstream.source.time.monotonic", return_value=10):
            source.progress()
        self.states[3] = 2
        with (
            patch("trialstream.source.time.monotonic", return_value=11),
            patch.object(source, "_open", wraps=source._open) as opened,
        ):
            self.assertEqual(source.read(2, 6), b"cdef")
            opened.assert_called_once()
        self.video.unlink()
        self.parts.unlink()
        self.assertEqual(
            source.handoff_hashes({"path": "/moved/ep05.mkv"}, tuple), tuple(map(digest, (b"ab", b"cdef", b"gh")))
        )

    def test_edge_prefetch_retries_without_blocking_progress_or_other_ranges(self):
        source = self.source(season_packs=True)
        self.states[3] = 0
        source.progress()
        self.states[3] = 2
        data = self.parts.read_bytes()
        self.parts.unlink()
        with (
            patch("trialstream.source.time.monotonic", return_value=10) as now,
            patch.object(source, "_verify_edge", wraps=source._verify_edge) as verify,
        ):
            for _ in range(30):
                self.assertEqual(source.progress(force=True).states, bytes([2, 2, 2]))
                self.assertEqual(source.read(2, 6), b"cdef")
            verify.assert_called_once()
            self.assertIsNone(source.handoff_hashes({"path": "/moved/ep05.mkv"}, tuple))
            self.parts.write_bytes(data)
            now.return_value += 1
            self.assertEqual(source.read(2, 6), b"cdef")
            self.assertEqual(verify.call_count, 2)
            self.assertIsNotNone(source.handoff_hashes({"path": "/moved/ep05.mkv"}, tuple))

    def test_handoff_can_finish_unread_shared_tail_after_move(self):
        source = self.source(season_packs=True)
        self.states[3] = 0
        source.progress()
        dest = self.root / "organized.mkv"
        self.video.rename(dest)
        item = {"path": str(dest)}

        def roots():
            return [Mount(PurePosixPath(self.root), self.root)]

        self.assertIsNone(source.handoff_hashes(item, tuple))
        dest.write_bytes(b"abcdefXX")
        self.assertIsNone(source.handoff_hashes(item, roots))
        dest.write_bytes(b"abcdefgh")
        self.assertEqual(source.handoff_hashes(item, roots), tuple(map(digest, (b"ab", b"cdef", b"gh"))))

    def client_for_episode(self):
        transfers = []
        control = Control(
            lambda: True,
            "qb",
            lambda: (self.qb, self.mounts),
            self.binding,
            lambda _: self.qb,
            lambda _: transfers,
        )
        self.addCleanup(control.close)
        app = FastAPI()
        for route in control_routes(control, lambda: self.actor) + data_routes(control.tickets):
            route.pop("allow_anonymous", None)
            route.pop("auth", None)
            app.add_api_route(**route)
        client = TestClient(app)
        self.addCleanup(client.close)
        return client, transfers

    def test_temporarily_missing_video_does_not_reject_renewal_progress(self):
        source = self.source(season_packs=True)
        self.video.rename(self.root / "in-transit")
        self.assertEqual(source.progress(force=True, renewing=True).states, bytes([2, 2, 2]))
        with self.assertRaisesRegex(Unavailable, "moving"):
            source.read(2, 6)

    def test_startup_probe_waits_for_delayed_parts_and_recovers_on_the_same_source(self):
        source = self.source(season_packs=True)
        data = self.parts.read_bytes()
        self.parts.unlink()
        with (
            patch("trialstream.source.time.monotonic", return_value=10) as now,
            patch("trialstream.source.time.sleep") as sleep,
        ):
            source.progress()
            with self.assertRaisesRegex(Unavailable, "pending"):
                VerifiedIO(source).read(2)
            sleep.assert_not_called()
            self.parts.write_bytes(data)
            now.return_value += 1
            self.assertEqual(VerifiedIO(source).read(2), b"ab")

    def test_missing_edge_data_does_not_revoke_lease_or_authorize_unverified_reads(self):
        client, _ = self.client_for_episode()
        target = self.target.model_dump()
        self.states[3] = 0
        with (
            patch("trialstream.control.inspect_startup", return_value=(0, 90)),
            patch("trialstream.control.startup", return_value=0),
        ):
            status = client.post("/status", json=target).json()
            query = {"target": target, "source_id": status["source_id"]}
            self.states[3] = 2
            self.parts.unlink()
            # An actual probe needing the unverified tail must wait. A probe
            # satisfied by the verified header can still start the same source.
            with patch("trialstream.control.startup", side_effect=lambda source: VerifiedIO(source).read(8)):
                wait = client.post("/open", json=dict(query, request_id="one"))
                self.assertEqual(wait.status_code, 409)
                self.assertEqual(wait.headers["Retry-After"], "1")
            grant = client.post("/open", json=dict(query, request_id="one"))
            self.assertEqual(grant.status_code, 200)
            self.video.rename(self.root / "in-transit")
            renewal = client.post("/open", json=dict(query, session_id=grant.json()["session_id"], request_id="two"))
            self.assertEqual(renewal.status_code, 200)
        (self.root / "in-transit").rename(self.video)
        headers = {"X-Trial-Ticket": renewal.json()["ticket"], "Range": "bytes=2-5"}
        self.assertEqual(client.get("/stream", headers=headers).content, b"cdef")
        with patch("trialstream.source.time.sleep"):
            headers["Range"] = "bytes=6-7"
            self.assertEqual(client.get("/stream", headers=headers).status_code, 502)

    def test_appending_an_episode_preserves_only_the_original_player_and_file(self):
        client, _ = self.client_for_episode()
        target = self.target.model_dump()
        with (
            patch("trialstream.control.inspect_startup", return_value=(0, 90)),
            patch("trialstream.control.startup", return_value=0),
        ):
            status = client.post("/status", json=target).json()
            query = {"target": target, "source_id": status["source_id"]}
            grant = client.post("/open", json=dict(query, request_id="one")).json()
            self.files[2]["priority"] = 1
            self.parts.unlink()
            self.assertEqual(client.post("/open", json=dict(query, request_id="new")).status_code, 409)
            self.assertEqual(client.post("/status", json=target).json()["state"], "unsupported")
            request = dict(query, session_id=grant["session_id"], request_id="renew")
            renewal = client.post("/open", json=request)
            self.assertEqual(renewal.status_code, 200)
        headers = {"X-Trial-Ticket": renewal.json()["ticket"], "Range": "bytes=0-100"}
        self.assertEqual(client.get("/stream", headers=headers).content, b"abcdefgh")
        self.files[2]["name"] = "pack/renamed.mkv"
        self.assertEqual(client.post("/open", json=dict(request, request_id="again")).status_code, 409)
        self.assertEqual(client.get("/stream", headers=headers).status_code, 410)

    def test_status_open_stream_and_handoff_are_bound_to_the_same_episode(self):
        client, transfers = self.client_for_episode()
        target = self.target.model_dump()
        legacy = self.target.model_dump(exclude={"season_packs"})
        self.assertEqual(client.post("/status", json=legacy).json()["state"], "unsupported")
        with (
            patch("trialstream.control.inspect_startup", return_value=(0, 90)),
            patch("trialstream.control.startup", return_value=0),
        ):
            status = client.post("/status", json=target).json()
            self.assertEqual(status["state"], "startable")
            self.assertEqual(status["size_bytes"], 8)
            query = {"target": target, "source_id": status["source_id"]}
            grant = client.post("/open", json=dict(query, request_id="one")).json()
        headers = {"X-Trial-Ticket": grant["ticket"], "Range": "bytes=1-7"}
        reply = client.get("/stream", headers=headers)
        self.assertEqual(reply.headers["content-range"], "bytes 1-7/8")
        self.assertEqual(reply.content, b"bcdefgh")
        self.video.unlink()
        self.parts.unlink()
        path = "/library/organized.mkv"
        item = {"path": path, "name": "organized.mkv", "storage": "local", "size": 8, "type": "file"}
        transfers.append(
            SimpleNamespace(
                **vars(self.record),
                status=True,
                origin=None,
                dest_storage="local",
                dest=path,
                dest_fileitem=item,
            )
        )
        reply = client.post("/handoff", json=dict(query, session_id=grant["session_id"])).json()
        self.assertEqual(reply["piece_offset"], 2)
        self.assertEqual(
            base64.b64decode(reply["piece_hashes"]), b"".join(map(digest, (b"ab", b"cdef", b"gh")))
        )
        self.selection["qb"] = [[0, 0]]
        self.assertEqual(client.get("/stream", headers=headers).status_code, 403)
