"""Read-only downloader checks. All sample data is synthetic."""

import json
import time
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from trialstream.diagnostics import panel_checks, requirements
from trialstream.source import Mount, Snapshot, TorrentSource


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.conf = SimpleNamespace(
            name="home",
            config={"sequentail": True, "first_last_piece": True, "password": "redacted-password"},
        )
        self.prefs = {
            "incomplete_files_ext": True,
            "temp_path_enabled": True,
            "temp_path": "/qb/tmp",
            "save_path": "/qb/done",
            "web_ui_username": "redacted-user",
        }
        self.mounts = (Mount(PurePosixPath("/qb"), Path("/media")),)

    def page(self, recent=()):
        data = panel_checks("home", {"home": self.conf}, self.mounts, self.prefs, recent)
        text = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("redacted-", text)
        self.assertNotIn("VSwitch", text)
        self.assertNotIn("events", text)
        return text

    def test_each_missing_switch_blocks_and_explains(self):
        for key, label in [("sequentail", "顺序下载"), ("first_last_piece", "优先首尾文件")]:
            for value in [False, None, "true", 1]:
                with self.subTest(key=key, value=value):
                    self.conf.config[key] = value
                    self.assertTrue(requirements(self.conf, self.prefs))
                    self.assertIn("开启「" + label + "」", self.page())
            self.conf.config[key] = True

    def test_two_saves_are_specific_to_downloader_settings(self):
        for value in (False, True):
            self.conf.config["first_last_piece"] = value
            result = json.loads(self.page())
            self.assertEqual(result["needs_mp_change"], not value)
            hint = result["save_hint"]
            self.assertIn("MP 下载器", hint)
            self.assertIn("保存两次", hint)
            self.assertIn("本插件只需保存一次", hint)
            self.assertLess(hint.index("弹窗"), hint.index("绿色 ＋"))
            self.assertIn("下载器设置保存成功", hint)

    def test_missing_keys_use_mp_defaults(self):
        self.conf.config = {}
        self.assertIn("开启「顺序下载」、「优先首尾文件」", self.page())
        self.assertIn("MP 设置已开启", self.page())

    def test_suffix_is_advisory(self):
        for configured in [False, True]:
            for actual in [False, True, None]:
                self.conf.config["incomplete_files_ext"] = configured
                self.prefs["incomplete_files_ext"] = actual
                self.assertFalse(requirements(self.conf, self.prefs))
                text = self.page()
                self.assertFalse(json.loads(text)["fixes"])
                self.assertEqual("与 qB 实际值不一致" in text, actual is not None and actual != configured)

    def test_offline_is_not_an_off_switch(self):
        self.prefs = {}
        self.assertTrue(json.loads(self.page())["fixes"])
        self.assertIn("qB 未知", self.page())
        self.assertIn("登录权限", self.page())

    def test_no_selection_never_produces_an_empty_page(self):
        for downloaders in [{}, {"home": self.conf}]:
            self.assertTrue(panel_checks("", downloaders, (), {}, [])["fixes"])

    def test_mapping_coverage_is_component_aware(self):
        self.assertEqual(self.page().count("映射已覆盖"), 2)
        self.prefs["temp_path"] = "/qb-old/tmp"
        self.assertIn("映射未覆盖", self.page())
        self.prefs["temp_path_enabled"] = False
        self.assertNotIn("映射未覆盖", self.page())
        self.mounts = ()
        self.assertTrue(json.loads(self.page())["fixes"])

    def test_recent_flags_are_separate_from_configured_defaults(self):
        data = self.page([(True, False), (True, None)])
        self.assertIn("新任务已开启", data)
        self.assertIn("0 个开启，1 个未开启，1 个未知", data)
        self.assertFalse(json.loads(data)["fixes"])

    def test_ignores_completed_stale_and_retired_sources(self):
        source = object.__new__(TorrentSource)
        source._gone = False
        for states, age, expect in [
            (b"\x02\x00", 0, (True, False)),
            (b"\x02\x02", 0, None),
            (b"\x02\x00", 61, None),
        ]:
            source._snapshot = Snapshot(states, (), time.monotonic() - age, True, False)
            self.assertEqual(source.recent_scheduling(), expect)
        source._snapshot = Snapshot(b"\x00", (), time.monotonic(), True, True)
        source._gone = True
        self.assertIsNone(source.recent_scheduling())
