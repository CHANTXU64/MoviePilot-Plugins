"""Exercise the MP adapter, including the shared gate used by anonymous reads."""

import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException, Request
from trialstream.stream import Session

# Offline tests replace only the host imports. Keep the actual plugin and ticket lifecycle.
with patch.dict(sys.modules, {name: Mock() for name in (
    "app.adapters.web.security.access",
    "app.api.context",
    "app.application.directory",
    "app.application.downloader",
    "app.runtime.version",
    "app.sdk.queries",
)}):
    from trialstream import mp341


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.conf = SimpleNamespace(
            name="qb", type="qbittorrent", enabled=True, default=True,
            config={"sequentail": True, "first_last_piece": True},
            path_mapping=[("/data", "/qb")],
        )
        self.qb = Mock()
        self.qb.app_preferences.return_value = {"incomplete_files_ext": True}
        self.plugin = mp341.Plugin()
        self.plugin.is_clone = False
        self.config = {"enabled": True, "downloader": "qb"}
        self.user = SimpleNamespace(
            id=1, is_active=True, is_superuser=True, authorization_id=None,
            account_type="local", notification_identity="owner",
        )
        self.token = SimpleNamespace(purpose="authentication", agent_authorization_id=None, sub=1)
        self.request = Request({"type": "http", "headers": [(b"authorization", b"Bearer test")]})
        self.users = Mock()
        self.users.get_by_id.side_effect = lambda uid: self.user if uid == self.user.id else None
        self.runtime = Mock()
        self.runtime.authentication.standalone_user.return_value = self.users
        service = SimpleNamespace(instance=object(), config=self.conf)
        for name, value in [
            ("get_app_version", "v3.4.1"), ("_downloaders", {"qb": self.conf}), ("_local_dirs", []),
            ("_service", service), ("client", self.qb), ("get_host_runtime", self.runtime),
        ]:
            stub = patch.object(mp341, name, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)
        self.plugin.init_plugin(self.config)
        self.addCleanup(self.plugin.stop_service)

    def current(self):
        return self.plugin._current(self.request, self.token)

    def status(self, expected, action, *args):
        with self.assertRaises(HTTPException) as error:
            action(*args)
        self.assertEqual(error.exception.status_code, expected)

    def test_previous_history_scans_by_id_past_current_and_skips_other_clients(self):
        def record(number, client="qb"):
            return SimpleNamespace(id=number, downloader=client, download_hash="a" * 40)

        history = record(300)
        records = [record(i) for i in range(699, 299, -1)] + [record(299, "other"), record(295)]

        def page(filters, request):
            self.assertEqual(filters, {"download_hash": history.download_hash})
            self.assertEqual(request["sort"], {"field": "id", "direction": "desc"})
            start = (request["page"] - 1) * 200
            return SimpleNamespace(items=records[start:start + 200], total=len(records),
                                   has_next=start + 200 < len(records))

        with patch.object(mp341, "list_download_history", side_effect=page):
            self.assertEqual(mp341._previous_history(history).id, 295)
            records.remove(history)
            self.assertIsNone(mp341._previous_history(history))

    def test_history_change_between_pages_does_not_revoke_ticket(self):
        self.current()
        tickets = self.plugin._control.tickets
        source = SimpleNamespace(meta=SimpleNamespace(size=8))
        current = SimpleNamespace(id=9, downloader="qb", download_hash="a" * 40)
        older = SimpleNamespace(id=2, downloader="qb", download_hash=current.download_hash)
        first = SimpleNamespace(items=[current], total=201, has_next=True)
        shifted = SimpleNamespace(items=[older], total=202, has_next=False)
        last = SimpleNamespace(items=[older], total=201, has_next=False)
        session = Session("sample", source, lambda: mp341._previous_history(current) == older)
        with patch.object(mp341, "list_download_history", side_effect=[first, last, first, shifted, first, last]):
            grant = tickets.issue(session, "first")
            read = Request({"type": "http", "headers": [(b"x-trial-ticket", grant["ticket"].encode())]})
            self.status(503, tickets.require, read)
            self.assertIs(tickets.require(read), session)

    def test_capability_distinguishes_disabled_configuration_and_available(self):
        def capability():
            route = next(r for r in self.plugin.get_api() if r["path"] == "/capabilities")
            return json.loads(route["endpoint"](self.current()).body)

        ready = capability()
        self.assertTrue(ready["eligible"])
        self.assertEqual(ready["plugin_version"], "0.1.21")
        self.assertTrue(ready["episode_progress"])
        self.assertTrue(ready["season_packs"])
        self.assertIsNone(ready["reason"])
        self.conf.config["sequentail"] = False
        self.assertEqual(capability()["reason"], "configuration")
        self.conf.config["sequentail"] = True
        self.plugin.init_plugin(dict(self.config, enabled=False))
        self.assertEqual(capability()["reason"], "disabled")
        self.plugin.init_plugin({"enabled": True})
        self.assertEqual(capability()["reason"], "configuration")
        for version in ("v3.4.1", "v3.4.2", "v3.4.2-1", "v3.4.10", "v3.5.0", "v4.0.0"):
            with patch.object(mp341, "get_app_version", return_value=version):
                self.plugin.init_plugin(self.config)
                status = capability()
                self.assertTrue(status["eligible"], version)
                self.assertIsNone(status["reason"], version)
        for version in ("v3.4.0", "v3.4.1-beta.1", "v2.9.0", "", "dev", None):
            with patch.object(mp341, "get_app_version", return_value=version):
                self.plugin.init_plugin(self.config)
                status = capability()
                self.assertFalse(status["eligible"], repr(version))
                self.assertEqual(status["reason"], "unsupported", repr(version))
        self.plugin.is_clone = True
        self.plugin.init_plugin(self.config)
        self.assertEqual(capability()["reason"], "unsupported")
        self.plugin.is_clone = False
        from pathlib import Path
        manifest = json.loads((Path(__file__).resolve().parents[1] / "package.v3.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["TrialStream"]["system_version"], ">=3.4.1")
        self.assertEqual(manifest["TrialStream"]["version"], mp341.VERSION)
        self.assertEqual(manifest["TrialStream"]["icon"], mp341.Plugin.plugin_icon)
        self.assertEqual(
            manifest["TrialStream"]["plugin_readme"],
            "https://github.com/CHANTXU64/MoviePilot-Plugins/blob/main/README.md",
        )
        self.assertTrue((Path(__file__).resolve().parents[1] / "icons" / "trialstream.png").is_file())

    def test_auto_panel_and_reader_cover_existing_tasks_under_local_download_root(self):
        root = "/data/volume/downloads"
        self.qb.app_preferences.return_value = {
            "incomplete_files_ext": True, "save_path": root + "/category", "temp_path_enabled": False,
        }
        directory = SimpleNamespace(storage="local", download_path=root)
        with patch.object(mp341, "_local_dirs", return_value=[directory]):
            panel = json.loads(self.plugin._panel(mp341.PanelRequest(refresh=True), self.request, self.token).body)
            self.assertTrue(panel["active"])
            self.assertEqual(panel["model"]["mapping_mode"], "auto")
            self.assertEqual(panel["coverage"][-1]["status"], "映射已覆盖")
            expected = ["/qb → /data", f"{root} → {root}"]
            self.assertEqual([row["title"] for row in panel["paths"]], expected)
            _, mounts = self.plugin._control.connection()
            self.assertEqual([f"{m.remote} → {m.local}" for m in mounts], expected)

    def test_unavailable_library_configuration_leaves_handoff_waiting(self):
        with patch.object(mp341, "DirectoryHelper") as helper:
            for failure in (RuntimeError(), ValueError()):
                helper.return_value.get_local_library_dirs.side_effect = failure
                self.assertEqual(self.plugin._control.library_mounts(), ())

    def test_temporary_preferences_timeout_does_not_revoke_existing_tickets(self):
        self.current()
        tickets = self.plugin._control.tickets
        source = SimpleNamespace(meta=SimpleNamespace(size=8))
        session = Session("sample", source, lambda: True)
        grant = tickets.issue(session, "first")
        read = Request({"type": "http", "headers": [(b"x-trial-ticket", grant["ticket"].encode())]})
        self.qb.app_preferences.side_effect = TimeoutError()
        self.plugin._probe_cache = None
        self.status(503, self.current)
        self.assertIs(tickets.require(read), session)
        self.assertFalse(self.plugin.get_state())
        panel = self.plugin._panel(mp341.PanelRequest(refresh=True), self.request, self.token)
        self.assertFalse(json.loads(panel.body)["active"])
        self.status(503, self.current)
        self.assertIs(tickets.require(read), session)
        self.user.is_active = False
        self.status(401, self.current)
        self.status(401, self.plugin._panel, mp341.PanelRequest(refresh=False), self.request, self.token)
        self.user.is_active = True
        self.user.is_superuser = False
        self.status(403, self.current)
        self.status(403, self.plugin._panel, mp341.PanelRequest(refresh=False), self.request, self.token)
        self.user.is_superuser = True
        self.qb.app_preferences.side_effect = None
        self.plugin._probe_cache = None
        self.current()
        self.assertIs(tickets.require(read), session)
        self.conf.config["first_last_piece"] = False
        self.assertFalse(self.plugin.get_state())
        self.status(403, tickets.require, read)

    def test_no_initial_enable_on_timeout_or_after_stop(self):
        self.qb.app_preferences.side_effect = TimeoutError()
        self.plugin.init_plugin(self.config)
        self.assertFalse(self.plugin.get_state())
        self.assertFalse(self.plugin._control.tickets.enabled())
        self.plugin.stop_service()
        self.qb.app_preferences.side_effect = None
        self.assertFalse(self.plugin.get_state())
        self.assertFalse(self.plugin._control.tickets.enabled())

    def test_control_auth_uses_short_session_and_closes_qb_http_sessions(self):
        import inspect
        from trialstream.source import TorrentSource, Unavailable, close_client

        # Neither _current nor _panel may pull a request-scoped DB session dependency.
        self.assertEqual(list(inspect.signature(mp341.Plugin._current).parameters), ["self", "request", "token"])
        self.assertEqual(list(inspect.signature(mp341.Plugin._panel).parameters), ["self", "body", "request", "token"])
        # Reuses one probe client per downloader instance and closes it on stop/failure.
        session = Mock()
        self.qb._http_session = session
        self.plugin._probe_cache = None
        self.assertTrue(self.plugin.get_state())
        self.plugin.stop_service()
        session.close.assert_called_once()
        self.assertIsNone(self.qb._http_session)
        # A failed TorrentSource initialization must also release its qB HTTP session immediately.
        failing_qb = Mock()
        failing_session = Mock()
        failing_qb._http_session = failing_session
        failing_qb.torrents_info.return_value = []
        with self.assertRaises(Unavailable):
            TorrentSource(failing_qb, "a" * 40, (object(),))
        failing_session.close.assert_called_once()
        self.assertIsNone(failing_qb._http_session)
        # close_client is idempotent.
        close_client(failing_qb)
        failing_session.close.assert_called_once()
