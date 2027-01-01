"""File lifetime, qB relocation and independent grants for a shared source."""

import hashlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from trialstream.control import Actor, Binding, Control, Entry, Target, control_routes
from trialstream.source import Mount, Snapshot, TorrentSource, Unavailable
from trialstream.stream import Session, data_routes


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ep.mp4.!qB"
        self.path.write_bytes(b"abcdefgh")
        digest = "1" * 40
        self.row = {
            "hash": digest,
            "infohash_v1": digest,
            "added_on": 1000,
            "total_size": 8,
            "state": "downloading",
            "save_path": "/qb",
            "content_path": "/qb/ep.mp4",
        }
        self.states = [2, 2]
        self.qb = qb = SimpleNamespace(
            torrents_info=lambda **_: [self.row],
            torrents_files=lambda **_: [
                {"index": 0, "name": "ep.mp4", "priority": 1, "size": 8, "piece_range": [0, 1]}
            ],
            torrents_properties=lambda **_: {
                "infohash_v1": digest,
                "total_size": 8,
                "piece_size": 4,
                "pieces_num": 2,
            },
            torrents_piece_hashes=lambda **_: [
                hashlib.sha1(block).hexdigest() for block in (b"abcd", b"efgh")
            ],
            torrents_piece_states=lambda **_: self.states,
        )
        self.source = TorrentSource(qb, digest, (Mount(PurePosixPath("/qb"), self.path.parent),))
        self.target = Target(
            history_id=1,
            subscription_id=1,
            created_at=1000,
            media_source="themoviedb",
            media_id="42",
            season=1,
            episode=1,
            downloader="qB",
        )
        actor = Actor(1, "owner")
        binding = Binding(actor, self.target, digest, 1000)
        self.control = Control(lambda: True, "qB", None, lambda *_: binding, None, lambda _: [])
        self.addCleanup(self.control.close)
        self.control.entries[binding] = Entry(Session("src", self.source, lambda: True), time.monotonic(), 0)
        startup = patch("trialstream.control.startup", return_value=0)
        startup.start()
        self.addCleanup(startup.stop)
        app = FastAPI()
        for route in control_routes(self.control, lambda: actor) + data_routes(self.control.tickets):
            route.pop("allow_anonymous", None)
            route.pop("auth", None)
            app.add_api_route(**route)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.request = {"target": self.target.model_dump(), "source_id": "src"}
        self.first = self.issue("first")

    def issue(self, request_id, **params):
        result = self.client.post("/open", json={**self.request, "request_id": request_id, **params})
        self.assertEqual(result.status_code, 200)
        return result.json()

    def read(self, grant):
        return self.client.get("/stream", headers={"X-Trial-Ticket": grant["ticket"], "Range": "bytes=4-7"})

    def test_missing_file_wins_over_recheck_and_real_hole_still_waits(self):
        self.assertEqual(self.read(self.first).content, b"efgh")
        self.states = [0, 0]
        self.source.prefix(force=True)
        pending = self.read(self.first)
        self.assertEqual(pending.headers["x-trial-state"], "pending")
        self.path.rename(self.path.parent / "organized.mp4")
        for elapsed in (0, 6, 35):
            with patch("trialstream.source.time") as clock:
                clock.monotonic.return_value = 2000 + elapsed
                reply = self.read(self.first)
                self.assertEqual(reply.headers["x-trial-state"], "moving")
                self.assertFalse(reply.content)

    def test_wrapped_file_matches_exact_root_and_never_follows_links(self):
        folder = self.path.parent / "Package"
        folder.mkdir()
        self.path.rename(folder / self.path.name)
        self.row.update(download_path="/partial", content_path="/partial/Package/ep.mp4.!qB")
        mount = Mount(PurePosixPath("/partial"), self.path.parent)
        original = self.qb.torrents_files()[0]
        def source(name):
            self.qb.torrents_files = lambda **_: [dict(original, name=name)]
            return TorrentSource(self.qb, self.row["hash"], (mount,))
        self.assertEqual(source("Package/ep.mp4").read(0, 8), b"abcdefgh")
        for name in ["../ep.mp4", "./ep.mp4", "a//ep.mp4", "/Package/ep.mp4", "a/../Package/ep.mp4",
                     "Other/ep.mp4", "Package/./ep.mp4", "ep.mp4"]:
            with self.subTest(name=name), self.assertRaises(Unavailable):
                source(name).read(0, 8)
        (self.path.parent / "Alias").symlink_to(folder)
        self.row["content_path"] = "/partial/Alias/ep.mp4"
        with self.assertRaises(Unavailable):
            source("Alias/ep.mp4").read(0, 8)

    def test_mount_lag_rechecks_without_holding_source_lock(self):
        self.path.write_bytes(b"abcdxxxx")
        delays = []
        def lag(delay):
            self.assertFalse(self.source._lock.locked())
            delays.append(delay)
            if len(delays) == 2:
                self.path.write_bytes(b"abcdefgh")
        with patch("trialstream.source.time.sleep", side_effect=lag):
            self.assertEqual(self.read(self.first).content, b"efgh")
        self.assertEqual(delays, [0.1, 0.2])

    def test_eviction_retires_sources_even_if_creation_fails_or_is_pending(self):
        binding = next(iter(self.control.entries))
        other = Binding(binding.actor, binding.target.model_copy(update={"history_id": 2}), binding.infohash, 1000)
        stale = Binding(binding.actor, binding.target.model_copy(update={"history_id": 3}), binding.infohash, 1000)
        for pending in (True, False):
            with self.subTest(pending=pending):
                old = Mock()
                old.retire.side_effect = lambda: self.assertFalse(self.control.lock.locked())
                self.control.entries[stale] = Entry(Session("stale", old, lambda: True), time.monotonic() - 91)
                if pending:
                    self.control.creating.add(other)
                with patch.object(self.control, "_create", side_effect=Unavailable("moving")) as create:
                    with self.assertRaises(Unavailable) as error:
                        with self.control._entry(other, create=True):
                            self.fail("unexpected entry")
                self.assertEqual(error.exception.state, "pending" if pending else "moving")
                self.assertEqual(create.call_count, int(not pending))
                self.assertEqual(other in self.control.creating, pending)
                self.control.creating.discard(other)
                old.retire.assert_called_once_with()
                self.assertNotIn(stale, self.control.entries)
                self.assertNotIn(other, self.control.entries)
                self.assertEqual(self.read(self.first).status_code, 206)

    def test_close_during_creation_retires_unpublished_source_outside_lock(self):
        binding = next(iter(self.control.entries))
        other = Binding(binding.actor, binding.target.model_copy(update={"history_id": 2}), binding.infohash, 1000)
        fresh = Mock()
        fresh.retire.side_effect = lambda: self.assertFalse(self.control.lock.locked())

        def create(_):
            self.control.close()
            return Entry(Session("new", fresh, lambda: True), time.monotonic())

        with patch.object(self.control, "_create", side_effect=create):
            with self.assertRaises(HTTPException) as error:
                with self.control._entry(other, create=True):
                    self.fail("closed control published a source")
        self.assertEqual(error.exception.status_code, 403)
        fresh.retire.assert_called_once_with()
        self.assertFalse(self.control.creating)
        self.assertFalse(self.control.entries)

    def test_slow_creation_does_not_delay_another_sources_renewal(self):
        original = next(iter(self.control.entries))
        second = original.target.model_copy(update={"history_id": 2})
        self.control.resolve_binding = lambda actor, target: Binding(actor, target, original.infohash, 1000)
        started, release = threading.Event(), threading.Event()
        def slow_create(binding):
            started.set()
            release.wait(3)
            raise Unavailable("pending")
        with patch.object(self.control, "_create", side_effect=slow_create):
            worker = threading.Thread(target=lambda: self.client.post("/status", json=second.model_dump()))
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertFalse(self.control.lock.locked())
                self.issue("renew", session_id=self.first["session_id"])
                self.assertTrue(worker.is_alive())
            finally:
                release.set()
                worker.join(3)
        self.assertFalse(self.control.creating)

    def test_pending_and_completed_reads_close_the_video_handle(self):
        for state in (0, 2):
            self.states[1] = state
            self.source.prefix(force=True)
            fd = os.open(self.path, os.O_RDONLY)
            with patch.object(self.source, "_open", return_value=fd):
                if state == 0:
                    with self.assertRaisesRegex(Unavailable, "pending"):
                        self.source.read(4, 8)
                else:
                    self.assertEqual(self.source.read(4, 8), b"efgh")
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_only_existing_players_can_renew_during_a_verified_qb_move(self):
        self.row["state"] = "moving"
        body = {**self.request, "request_id": "during"}
        self.assertEqual(self.client.post("/open", json=body).status_code, 409)
        wait = self.read(self.first)
        self.assertEqual(wait.status_code, 503)
        self.assertEqual(wait.headers["x-trial-state"], "moving")
        self.assertEqual(wait.headers.get("x-trial-move"), "qb")
        with patch("trialstream.stream.time", time=lambda: self.first["expires_at"] - 10):
            renewed = self.issue("during", session_id=self.first["session_id"])
            self.assertEqual(renewed, self.issue("during", session_id=self.first["session_id"]))
            self.assertGreater(renewed["expires_at"], self.first["expires_at"])
        with patch("trialstream.stream.time", time=lambda: self.first["expires_at"] + 10):
            self.row["state"] = "uploading"
            self.assertEqual(self.read(renewed).content, b"efgh")
        self.row.update(state="moving", added_on=2000)
        body.update(session_id=renewed["session_id"], request_id="next")
        self.assertEqual(self.client.post("/open", json=body).status_code, 409)
        self.assertEqual(self.read(renewed).status_code, 410)

    def test_missing_path_never_claims_qb_is_moving(self):
        self.path.rename(self.path.parent / "in-transit")
        reply = self.read(self.first)
        self.assertEqual(reply.headers["x-trial-state"], "moving")
        self.assertNotIn("x-trial-move", reply.headers)

    def test_status_and_fresh_open_wait_but_renewal_survives_a_stall(self):
        entry = next(iter(self.control.entries.values()))
        entry.duration = 2400
        payload = self.client.post("/status", json=self.request["target"]).json()
        self.assertEqual(payload["state"], "startable")
        self.assertEqual(payload["minimum_duration_s"], 0)
        self.states[1] = 1
        self.row["dlspeed"] = 0
        self.source.progress(force=True)
        waiting = self.client.post("/status", json=self.request["target"]).json()
        self.assertEqual(waiting["state"], "waiting")
        self.assertEqual(waiting["reason"], "stalled")
        start = self.client.post("/open", json={**self.request, "request_id": "late"})
        self.assertEqual(start.status_code, 409)
        self.assertEqual(start.headers["Retry-After"], "1")
        renewal = self.issue("renew", session_id=self.first["session_id"])
        self.assertEqual(renewal["session_id"], self.first["session_id"])
        self.states[1] = 2
        self.assertNotEqual(self.issue("later")["session_id"], self.first["session_id"])

    def test_fresh_open_rechecks_client_runtime_after_speed_drops(self):
        entry = next(iter(self.control.entries.values()))
        entry.duration = 2400
        mb = 1_000_000
        meta = SimpleNamespace(size=2400 * mb, piece_size=mb)

        def progress(t, count, speed):
            states = bytes([2] * count + [0] * (2400 - count))
            return Snapshot(states, (), t, True, True, True, int(speed * mb))

        for t in range(0, 31, 3):
            forecast = entry.history.assess(progress(t, 60 + 2*t, 2), meta, 2400)
        self.assertLess(forecast.minimum_duration_s, 1800)
        slower = progress(31, 121, 1.5)
        with patch.object(self.source, "meta", meta), patch.object(self.source, "progress", return_value=slower):
            body = {**self.request, "request_id": "late", "duration_limit_s": 1800}
            self.assertEqual(self.client.post("/open", json=body).status_code, 409)
            self.assertEqual(self.issue("renew", session_id=self.first["session_id"],
                                        duration_limit_s=1800)["session_id"], self.first["session_id"])
            self.assertTrue(self.issue("no-limit")["session_id"])
            entry.duration = 1800
            self.assertEqual(self.client.post("/open", json={**body, "duration_limit_s": 2400}).status_code, 409)

    def test_probe_reports_contiguous_prefix_without_crossing_holes(self):
        headers = {"X-Trial-Ticket": self.first["ticket"], "Range": "bytes=3-3"}
        for state, length in [(0, 1), (1, 1), (2, 5)]:
            self.states[1] = state
            self.source.prefix(force=True)
            probe = self.client.get("/stream", headers=headers)
            self.assertEqual(probe.content, b"d")
            self.assertEqual(probe.headers.get("x-trial-contiguous-bytes"), str(length))
        self.assertNotIn("x-trial-contiguous-bytes", self.read(self.first).headers)
        self.path.write_bytes(b"bad!efgh")
        self.states[0] = 0
        self.source.prefix(force=True)
        self.states[0] = 2
        self.source.prefix(force=True)
        corrupt = self.client.get("/stream", headers=headers)
        self.assertEqual(corrupt.status_code, 502)
        self.assertEqual(corrupt.headers.get("x-trial-state"), "corrupt")

    def test_path_can_recover_after_five_seconds_but_recreated_task_cannot(self):
        self.assertEqual(self.read(self.first).content, b"efgh")
        moved = self.path.rename(self.path.parent / "in-transit")
        for instant in (2000, 2006):
            with patch("trialstream.source.time") as clock:
                clock.monotonic.return_value = instant
                self.assertEqual(self.read(self.first).headers["x-trial-state"], "moving")
        moved.rename(self.path.parent / "ep.mp4")
        self.assertEqual(self.read(self.first).content, b"efgh")
        self.row["added_on"] += 1
        self.assertEqual(
            self.client.post("/open", json={**self.request, "request_id": "bad"}).status_code, 409
        )
        self.row["added_on"] -= 1
        self.assertEqual(self.read(self.first).status_code, 410)

    def test_new_opens_have_independent_lifetimes_and_retry_identity(self):
        with patch("trialstream.stream.time", time=lambda: self.first["expires_at"] - 2):
            other = self.issue("other")
            self.assertNotEqual(self.first["session_id"], other["session_id"])
            self.assertGreater(other["expires_at"], self.first["expires_at"] + 290)
            self.assertEqual(other, self.issue("other"))
            renewed = self.issue("renew", session_id=other["session_id"])
            self.assertEqual(renewed, self.issue("renew", session_id=other["session_id"]))
            self.assertEqual(renewed["session_id"], other["session_id"])
            self.assertEqual(self.read(other).status_code, 401)
            for grant in (self.first, renewed):
                self.assertEqual(self.read(grant).content, b"efgh")
                response = self.client.post(
                    "/handoff", json={**self.request, "session_id": grant["session_id"]}
                )
                self.assertEqual(response.json(), {"state": "waiting"})
            for i in range(5):
                self.issue(f"reopen-{i}")
            self.assertEqual(self.read(renewed).content, b"efgh")
        with patch("trialstream.stream.time", time=lambda: self.first["expires_at"] + 5):
            self.assertEqual(self.read(self.first).status_code, 401)
            self.assertEqual(self.read(renewed).content, b"efgh")
            entry = next(iter(self.control.entries.values()))
            entry.touched -= 120
            response = self.client.post("/status", json=self.request["target"])
            self.assertEqual(response.json()["source_id"], "src")

    def test_sessions_cannot_be_used_to_renew_or_handoff_another_source(self):
        foreign = Session("another", self.source, lambda: True)
        grant = self.control.tickets.issue(foreign, "first")
        self.assertNotEqual(grant["session_id"], self.first["session_id"])
        body = {**self.request, "session_id": grant["session_id"]}
        self.assertEqual(self.client.post("/handoff", json=body).status_code, 403)
        self.assertEqual(self.client.post("/open", json={**body, "request_id": "r"}).status_code, 403)
        self.assertEqual(self.read(self.first).content, b"efgh")

    def test_handoff_retention_does_not_extend_renewal_or_limit_fresh_opens(self):
        owner = next(iter(self.control.entries.values())).session
        tickets = self.control.tickets
        deadline = self.first["expires_at"]
        for i in range(31):
            tickets.issue(owner, str(i))
        with patch("trialstream.stream.time", time=lambda: deadline + 1):
            with self.assertRaises(HTTPException) as refused:
                tickets.issue(owner, "expired", self.first["session_id"])
            self.assertEqual(refused.exception.status_code, 401)
            replacement = tickets.issue(owner, "first")
            self.assertNotEqual(replacement["ticket"], self.first["ticket"])
            self.assertEqual(len(tickets.sessions), 32)

    def test_grant_limit_does_not_displace_clients_or_duplicate_reader_limits(self):
        owner = next(iter(self.control.entries.values())).session
        tickets = self.control.tickets
        for i in range(31):
            grant = tickets.issue(owner, str(i))
            player = tickets.player(owner, grant["session_id"])
            self.assertIs(owner.reads, player.reads)
            self.assertIs(owner.probes, player.probes)
        with self.assertRaises(HTTPException) as failure:
            tickets.issue(owner, "excess")
        self.assertEqual(failure.exception.status_code, 429)
        self.assertEqual(self.issue("first"), self.first)
        renewed = self.issue("renew", session_id=self.first["session_id"])
        self.assertEqual(self.read(renewed).content, b"efgh")
