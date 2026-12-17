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
