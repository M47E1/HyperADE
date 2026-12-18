import json
import tempfile
import unittest
from pathlib import Path

from hyperade_hub_gateway.theme import ThemeStore


class ThemeLocaleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = self.root / "config.json"

    def test_default_legacy_and_partial_updates(self):
        defaults = ThemeStore(self.root).preferences()
        self.assertEqual(defaults["locale"], "auto")
        self.assertIs(defaults["sprite_enabled"], True)
        self.config.write_text('{"preset":"slate","sprite_enabled":false}', encoding="utf-8")
        store = ThemeStore(self.root)
        self.assertEqual(store.preferences()["locale"], "auto")
        for locale in ("zh-CN", "en", "auto"):
            saved = store.preferences({"locale": locale})
            self.assertEqual((saved["locale"], saved["preset"], saved["sprite_enabled"]), (locale, "geek", False))
            store.preferences({"sprite_mood": "happy"})
            store = ThemeStore(self.root)
            self.assertEqual(store.preferences()["locale"], locale)

    def test_invalid_locale_rejected_on_read_and_write(self):
        store = ThemeStore(self.root)
        saved = store.preferences({"locale": "en"})
        for value in ("", "zh", "zh-cn", "en-US", "fr", None, True, 1, [], {}):
            with self.subTest(locale=value):
                with self.assertRaises(ValueError):
                    store.preferences({"locale": value, "sprite_enabled": False})
                self.assertEqual(ThemeStore(self.root).preferences(), saved)
        self.config.write_text(json.dumps({"locale": "invalid"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            ThemeStore(self.root).preferences()

    def test_start_tab_defaults_and_round_trips_without_changing_other_choices(self):
        self.config.write_text('{"preset":"slate","locale":"en","sprite_enabled":false,"minimal_ui":true}', encoding="utf-8")
        store = ThemeStore(self.root)
        before = store.preferences()
        self.assertEqual(before["start_tab"], "auto")
        self.assertTrue(before["minimal_ui"])
        for choice in ("commander", "topology", "auto"):
            saved = store.preferences({"start_tab": choice})
            self.assertEqual(saved, before | {"start_tab": choice})
            store.preferences({"locale": "en"})
            store = ThemeStore(self.root)
            self.assertEqual(store.preferences(), saved)

    def test_invalid_start_tab_never_replaces_saved_preferences(self):
        store = ThemeStore(self.root)
        saved = store.preferences({"start_tab": "commander"})
        for value in ("", "drop", "#topology", None, True, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                store.preferences({"start_tab": value, "preset": "light"})
        self.assertEqual(ThemeStore(self.root).preferences(), saved)
        self.config.write_text('{"start_tab":"unknown"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            ThemeStore(self.root).preferences()
