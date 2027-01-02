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
    "app.api.dependencies.auth",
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
        service = SimpleNamespace(instance=object(), config=self.conf)
        for name, value in [
            ("get_app_version", "v3.4.1"), ("_downloaders", {"qb": self.conf}),
            ("_service", service), ("client", self.qb), ("get_host_runtime", Mock()),
        ]:
            stub = patch.object(mp341, name, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)
        self.plugin.init_plugin(self.config)
        self.addCleanup(self.plugin.stop_service)

    def current(self):
        return self.plugin._current(self.request, self.user, self.token)

    def status(self, expected, action, *args):
        with self.assertRaises(HTTPException) as error:
            action(*args)
        self.assertEqual(error.exception.status_code, expected)

    def test_capability_distinguishes_disabled_configuration_and_available(self):
        def capability():
            route = next(r for r in self.plugin.get_api() if r["path"] == "/capabilities")
            return json.loads(route["endpoint"](self.current()).body)

        ready = capability()
        self.assertTrue(ready["eligible"])
        self.assertEqual(ready["plugin_version"], "0.1.13")
        self.assertTrue(ready["episode_progress"])
        self.assertTrue(ready["season_packs"])
        self.assertIsNone(ready["reason"])
        self.conf.config["sequentail"] = False
        self.assertEqual(capability()["reason"], "configuration")
        self.plugin.init_plugin(dict(self.config, enabled=False))
        self.assertEqual(capability()["reason"], "disabled")
        self.plugin.init_plugin({"enabled": True})
        self.assertEqual(capability()["reason"], "configuration")
        with patch.object(mp341, "get_app_version", return_value="v3.5.0"):
            self.plugin.init_plugin(self.config)
            self.assertEqual(capability()["reason"], "unsupported")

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
        panel = self.plugin._panel(mp341.PanelRequest(refresh=True))
        self.assertFalse(json.loads(panel.body)["active"])
        self.status(503, self.current)
        self.assertIs(tickets.require(read), session)
        self.user.is_active = False
        self.status(403, self.current)
        self.user.is_active = True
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
