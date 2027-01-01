"""Run with PYTHONPATH=plugins.v3 python -m unittest discover -s tests."""

import json
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace as Record

from trialstream.settings import (
    mode_for,
    mp_mounts,
    option_id,
    parse_mounts,
    resolve_mounts,
    selection_key,
    settings_form,
)
from trialstream.source import Mount


def qb(name="home", rows=None):
    return Record(
        name=name,
        enabled=True,
        default=True,
        type="qbittorrent",
        path_mapping=rows,
        config={"password": "secret"},
    )


def mount(remote, local):
    return Mount(PurePosixPath(remote), Path(local))


def directories():
    return [
        Record(storage="local", download_path="local:/downloads"),
        Record(storage=None, download_path="/incoming"),
        Record(storage="local", download_path="/downloads/"),
        Record(storage="smb", download_path="/network"),
        Record(storage="local", download_path="smb:/remote"),
        Record(storage="local", download_path="/"),
        Record(storage="local", download_path="../etc"),
    ]


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.conf = qb(rows=[("local:/media/tmp", "/in"), ("/media/done", "/out")])
        self.config = {"downloader": self.conf.name}
        self.tmp = mount("/in", "/media/tmp")
        self.done = mount("/out", "/media/done")
        self.key = selection_key(self.conf.name)

    def test_auto_reverses_mp_rules_without_scanning_other_dirs(self):
        self.assertEqual(resolve_mounts(self.config, self.conf, self.fail), (self.tmp, self.done))

    def test_no_mapping_uses_only_local_download_dirs(self):
        self.assertEqual(
            mp_mounts(qb(), directories), (mount("/downloads", "/downloads"), mount("/incoming", "/incoming"))
        )

    def test_unsupported_explicit_rules_never_grant_same_path_fallback(self):
        for pair in [
            ("smb:/remote", "/data"),
            ("/safe", "/"),
            ("relative", "/foo"),
            ("/", "/foo"),
            ("/x", "/d/../a"),
        ]:
            with self.subTest(pair=pair):
                self.assertEqual(mp_mounts(qb(rows=[pair]), directories), ())

    def test_conflicting_prefixes_and_unsupported_children(self):
        for child in [("/mp2", "/qb"), ("/mp2", "/qb/tmp"), ("smb:/remote", "/qb/tmp")]:
            with self.subTest(child=child):
                conf = qb(rows=[("/mp", "/qb"), child, ("/media/done", "/out")])
                self.assertEqual(mp_mounts(conf, directories), (self.done,))

    def test_equivalent_nested_rules_remain_individually_selectable(self):
        self.conf.path_mapping += [("/media/tmp/kids", "/in/kids")]
        self.assertEqual(resolve_mounts(self.config, self.conf, directories), (self.tmp, self.done))
        child = mount("/in/kids", "/media/tmp/kids")
        self.config.update(mapping_mode="select", **{self.key: [option_id(child)]})
        self.assertEqual(resolve_mounts(self.config, self.conf, directories), (child,))

    def test_selected_pairs_require_current_catalog_and_same_downloader(self):
        self.config.update(mapping_mode="select", **{self.key: [option_id(self.tmp)]})
        self.assertEqual(resolve_mounts(self.config, self.conf, directories), (self.tmp,))
        other = qb("office", self.conf.path_mapping)
        self.assertEqual(resolve_mounts(dict(self.config, downloader="office"), other, directories), ())
        self.conf.path_mapping[0] = ("/new", "/in")
        self.assertEqual(resolve_mounts(self.config, self.conf, directories), ())

    def test_empty_or_invalid_selection_cannot_fall_back_to_auto_or_manual(self):
        self.config.update(mapping_mode="select", mounts="/in => /manual")
        for item in (None, [], [42], option_id(self.done), [option_id(self.done), '["/in","/etc"]']):
            self.config[self.key] = item
            self.assertEqual(resolve_mounts(self.config, self.conf, directories), ())

    def test_old_form_keeps_manual_rules_even_if_empty(self):
        old = dict(self.config, mounts="/in => /custom")
        self.assertEqual(mode_for(old), "manual")
        self.assertEqual(resolve_mounts(old, self.conf, directories), (mount("/in", "/custom"),))
        self.assertEqual(resolve_mounts(dict(old, mounts=""), self.conf, directories), ())
        self.assertEqual(
            resolve_mounts(dict(old, mapping_mode="auto"), self.conf, directories), (self.tmp, self.done)
        )
        self.assertEqual(parse_mounts("/in => /a\n/in/tmp => /b"), ())

    def test_unavailable_downloader_cannot_serve_even_with_manual_paths(self):
        self.config.update(mapping_mode="manual", mounts="/in => /custom")
        for conf in [
            None,
            qb("other"),
            Record(name="home", enabled=False),
            Record(name="home", enabled=True, type="transmission"),
        ]:
            self.assertEqual(resolve_mounts(self.config, conf, directories), ())

    def test_form_preselects_only_one_and_never_serializes_credentials(self):
        services = {"home": self.conf}
        form, model = settings_form(services, directories, "auto", "")
        self.assertEqual(model["downloader"], "home")
        self.assertNotIn("secret", json.dumps([form, model]))
        second = qb('qB "新"')
        services[second.name] = second
        form, model = settings_form(services, directories, "auto", "")
        self.assertEqual(model["downloader"], "")
        picks = [f["props"] for f in form[0]["content"] if f["props"].get("multiple")]
        self.assertEqual(len(picks), 2)
        self.assertNotEqual(picks[0]["model"], picks[1]["model"])
        self.assertIn(json.dumps(second.name), picks[1]["show"])
        self.assertEqual(picks[0]["items"][0]["title"], "/in → /media/tmp")
        self.assertEqual(picks[0]["items"][0]["value"], option_id(self.tmp))

    def test_missing_downloader_and_unusable_directory_show_warning(self):
        for services in [{}, {"home": qb(rows=[("smb:/share", "/dl")])}]:
            form, _ = settings_form(services, directories, "auto", "")
            self.assertTrue(any(f["props"].get("type") == "warning" for f in form[0]["content"]))
