"""Run with PYTHONPATH=plugins.v3 python -m unittest discover -s tests."""

import json
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace as Record

from trialstream.settings import (
    mode_for,
    mp_mounts,
    option_id,
    panel_model,
    panel_options,
    parse_mounts,
    resolve_mounts,
    selection_key,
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

    def test_auto_does_not_include_unrelated_local_directories(self):
        self.assertEqual(resolve_mounts(self.config, self.conf, directories), (self.tmp, self.done))

    def test_auto_accepts_registered_local_destination_and_preserves_suffix(self):
        conf = qb(rows=[("local:/media", "/data")])
        root = "/media/volume/qb/downloads"

        def local():
            return [Record(storage="local", download_path=root), Record(storage="local", download_path="/other")]

        direct = mount(root, root)
        rules = resolve_mounts(self.config, conf, local)
        self.assertEqual(rules, (mount("/data", "/media"), direct))
        for path in ("/data/volume/qb/downloads/category/pack/e02.mkv", root + "/category/pack/e02.mkv"):
            source = PurePosixPath(path)
            matched = [m for m in rules if source.is_relative_to(m.remote)]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0].local / source.relative_to(matched[0].remote), Path(root + "/category/pack/e02.mkv"))
        for path in ("/data-old/pack", "/media/private", root + "-backup", "/other"):
            self.assertFalse(any(PurePosixPath(path).is_relative_to(m.remote) for m in rules))
        self.assertEqual(len(panel_options({"home": conf}, self.config, local)["paths"]), 2)
        config = dict(self.config, mapping_mode="select")
        config[self.key] = [option_id(rules[0])]
        self.assertEqual(resolve_mounts(config, conf, local), (rules[0],))
        config[self.key] = [option_id(direct)]
        self.assertEqual(resolve_mounts(config, conf, local), (direct,))
        self.assertEqual(resolve_mounts(config, conf, lambda: []), ())

    def test_auto_never_overrides_other_explicit_or_unsupported_rules(self):
        root = "/media/volume/downloads"

        def local():
            return [Record(storage="local", download_path=root)]

        for remote in ("/media", root, root + "/restricted"):
            for target in ("smb:/private", "/different"):
                with self.subTest(remote=remote, target=target):
                    conf = qb(rows=[("/media", "/data"), (target, remote)])
                    self.assertNotIn(mount(root, root), mp_mounts(conf, local))
        for storage in ("remote", "smb"):
            self.assertEqual(mp_mounts(qb(rows=[("/media", "/data")]),
                             lambda: [Record(storage=storage, download_path=root)]), (mount("/data", "/media"),))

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
        model = panel_model(services, {})
        self.assertEqual(model["downloader"], "home")
        options = panel_options(services, model, directories)
        self.assertNotIn("secret", json.dumps([options, model]))
        second = qb('qB "新"')
        services[second.name] = second
        model = panel_model(services, {})
        self.assertEqual(model["downloader"], "")
        self.assertEqual(panel_options(services, model, directories)["paths"], [])
        other = panel_options(services, dict(model, downloader=second.name), directories)
        self.assertNotEqual(options["selection_key"], other["selection_key"])
        self.assertEqual(other["downloaders"][1]["value"], second.name)
        self.assertEqual(options["paths"][0]["title"], "/in → /media/tmp")
        self.assertEqual(options["paths"][0]["value"], option_id(self.tmp))
        self.assertTrue(other["same_path"])

    def test_missing_downloader_and_unusable_directory_have_no_options(self):
        for services in [{}, {"home": qb(rows=[("smb:/share", "/dl")])}]:
            self.assertFalse(panel_options(services, panel_model(services, {}), directories)["paths"])

    def test_editor_preserves_legacy_mappings_but_drops_diagnostic_fields(self):
        config = dict(self.config, mounts="/q => /mp", password="secret", checks=["stale"])
        config[self.key] = [option_id(self.tmp)]
        model = panel_model({}, config)
        self.assertEqual(model["mapping_mode"], "manual")
        self.assertEqual(model["mounts"], config["mounts"])
        self.assertEqual(model[self.key], config[self.key])
        self.assertNotIn("password", model)
        self.assertNotIn("checks", model)
