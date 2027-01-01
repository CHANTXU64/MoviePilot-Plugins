"""Exercise the authenticated transfer lookup after the qB source has vanished."""

import base64
import hashlib
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from trialstream.control import Actor, Binding, Control, Entry, Target, control_routes
from trialstream.source import Metadata
from trialstream.stream import Session, data_routes


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.actor = Actor(1, "owner")
        self.allowed = True
        self.enabled = True
        self.now = int(time.time())
        target = Target(
            history_id=3,
            subscription_id=7,
            created_at=self.now,
            media_source="themoviedb",
            media_id="42",
            season=1,
            episode=4,
            downloader="qB",
        )
        self.binding = Binding(self.actor, target, "a" * 40, self.now)
        self.item = {
            "storage": "local",
            "type": "file",
            "name": "剧 S01E04.mp4",
            "path": "/库/剧 S01E04.mp4",
            "size": 6,
        }
        self.record = SimpleNamespace(
            origin=None,
            downloader="qB",
            download_hash="a" * 40,
            status=True,
            type="电视剧",
            media_source="themoviedb",
            media_id="42",
            seasons="S01",
            episodes="E04",
            episode_group=None,
            date=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.now)),
            dest_storage="local",
            dest=self.item["path"],
            dest_fileitem=self.item,
        )
        self.records = [self.record]
        self.hashes = tuple(hashlib.sha1(block).digest() for block in (b"abcd", b"ef"))
        source = SimpleNamespace(meta=Metadata("a" * 40, self.now, "ep.mp4", 6, 4, self.hashes))
        self.session = Session("test-source", source, lambda: self.allowed)
        control = self.control = Control(
            lambda: self.enabled,
            "qB",
            None,
            lambda a, t: Binding(a, t, "a" * 40, self.now),
            None,
            lambda h: self.records if h == "a" * 40 else [],
        )
        control.entries[self.binding] = Entry(self.session, time.monotonic(), 0)
        control.tickets.issue(self.session, "open")
        app = FastAPI()
        for route in control_routes(control, lambda: self.actor) + data_routes(control.tickets):
            if not route.pop("allow_anonymous", False):
                self.assertEqual(route.pop("auth"), "bear")
            app.add_api_route(**route)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.query = {
            "target": target.model_dump(),
            "source_id": "test-source",
            "session_id": self.session.session_id,
        }

    def post(self, **changes):
        return self.client.post("/handoff", json=self.query | changes)

    def test_wait_then_handoff_without_any_qb_or_file_access(self):
        self.records.clear()
        self.assertEqual(self.post().json(), {"state": "waiting"})
        self.records.append(self.record)
        result = self.post()
        self.assertIn("no-store", result.headers["cache-control"])
        reply = result.json()
        self.assertEqual(reply["state"], "ready")
        self.assertEqual(reply["file"], self.item)
        self.assertEqual(reply["piece_size"], 4)
        self.assertEqual(base64.b64decode(reply["piece_hashes"]), b"".join(self.hashes))
        self.assertNotIn("ticket", reply)

    def test_expired_ticket_is_only_retained_for_authenticated_handoff(self):
        expired = self.session.expires
        with patch("trialstream.stream.time", time=lambda: expired + 1):
            self.control.tickets.issue(self.session, "second")
            self.assertEqual(self.post().json()["state"], "ready")
            self.assertFalse(self.control.tickets.active(self.session))
            self.assertEqual(self.client.get("/stream", headers={"X-Trial-Ticket": self.session.ticket}).status_code, 401)
            self.allowed = False
            self.assertEqual(self.post().status_code, 403)
            self.allowed = True
        with patch("trialstream.stream.time", time=lambda: expired + 45):
            self.assertEqual(self.post().status_code, 403)

    def test_requires_same_live_session_and_owner(self):
        self.assertEqual(self.post(source_id="other").status_code, 403)
        self.assertEqual(self.post(session_id="other").status_code, 403)
        self.assertEqual(self.post(path="/user-input").status_code, 422)
        self.assertEqual(self.post(target=self.query["target"] | {"episode": 5}).status_code, 409)
        self.actor = Actor(2, "other")
        self.assertEqual(self.post().status_code, 409)
        self.actor = self.binding.actor
        self.allowed = False
        self.assertEqual(self.post().status_code, 403)
        self.allowed = True
        self.enabled = False
        self.assertEqual(self.post().status_code, 403)
        self.enabled = True
        self.session.expires = 0
        self.assertEqual(self.post().status_code, 403)

    def test_rejects_unrelated_transfers_and_ambiguous_files(self):
        for key, value in {
            "status": False,
            "origin": "external",
            "media_id": "43",
            "media_source": "douban",
            "type": "电影",
            "seasons": "S02",
            "episodes": "E04-E05",
            "episode_group": "other",
            "date": "2000-01-01 00:00:00",
            "downloader": "other",
            "download_hash": "b" * 40,
            "dest_storage": "webdav",
            "dest": "/other",
            "dest_fileitem": None,
        }.items():
            with self.subTest(key=key):
                self.records[:] = [SimpleNamespace(**(vars(self.record) | {key: value}))]
                self.assertEqual(self.post().json(), {"state": "waiting"})
        for key, value in {
            "size": 5,
            "name": "other.mp4",
            "type": "dir",
            "storage": "remote",
            "path": "/other",
        }.items():
            with self.subTest(item=key):
                self.records[:] = [
                    SimpleNamespace(**(vars(self.record) | {"dest_fileitem": self.item | {key: value}}))
                ]
                self.assertEqual(self.post().json(), {"state": "waiting"})
        second = self.item | {"path": "/库/另一个.mp4", "name": "另一个.mp4"}
        self.records[:] = [
            self.record,
            SimpleNamespace(
                **(
                    vars(self.record)
                    | {
                        "dest_fileitem": second,
                        "dest": second["path"],
                    }
                )
            ),
        ]
        self.assertEqual(self.post().json(), {"state": "waiting"})

    def test_recheck_permissions_after_history_lookup(self):
        def revoke(_):
            self.allowed = False
            return self.records

        self.control.transfers = revoke
        result = self.post()
        self.assertEqual(result.status_code, 403)
        self.assertNotIn(self.item["path"], result.text)

    def test_rejects_bad_dates_and_noncanonical_local_paths(self):
        self.record.date = "unknown"
        self.assertEqual(self.post().json(), {"state": "waiting"})
        self.record.date = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.now))
        for root in ("//library", "/library/..", "relative", "/library\n"):
            with self.subTest(root=root):
                self.item["path"] = self.record.dest = root + "/" + self.item["name"]
                self.assertEqual(self.post().json(), {"state": "waiting"})
