import json
import tempfile
import unittest
from pathlib import Path

from hyperade_hub_gateway.theme import ThemeStore, _normalize


class AgentDescriptionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = ThemeStore(self.root)

    def test_save_merge_clear_and_reload(self):
        self.assertEqual(self.store.preferences()["agent_descriptions"], {})
        self.store.preferences({"agent_descriptions": {"codex": "查款与维护", "peer:codex": "远端 🚀"}})
        updated = self.store.preferences({"agent_descriptions": {"custom-acp": "🧩" * 60}})
        self.assertEqual(updated["agent_descriptions"],
                         {"codex": "查款与维护", "peer:codex": "远端 🚀", "custom-acp": "🧩" * 60})
        updated["agent_descriptions"].clear()
        cleared = self.store.preferences({"agent_descriptions": {"peer:codex": ""}})
        self.assertEqual(cleared["agent_descriptions"], {"codex": "查款与维护", "custom-acp": "🧩" * 60})
        self.assertEqual(ThemeStore(self.root).preferences(), cleared)

    def test_invalid_description_payloads(self):
        for invalid in (
            None, [], {"": "text"}, {1: "text"}, {":codex": "text"}, {"peer:": "text"},
            {"peer:other:codex": "text"}, {"bad/adapter": "text"}, {"Uppercase:codex": "text"},
            {"codex": None}, {"codex": 123}, {"codex": "x" * 61}, {"codex": "bad\nline"},
            {"codex": "bad\tline"}, {"codex": "bad\u2028line"}, {"codex": "bad\u200bline"},
            {f"node{i}:codex": "valid" for i in range(65)},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _normalize({"agent_descriptions": invalid})

    def test_invalid_input_does_not_replace_saved_theme(self):
        saved = self.store.preferences({"agent_descriptions": {"codex": "有效描述"}})
        with self.assertRaises(ValueError):
            self.store.preferences({"agent_descriptions": {"codex": "bad\nline"}})
        self.assertEqual(ThemeStore(self.root).preferences(), saved)

    def test_limit_applies_after_merging_and_deleting(self):
        saved = self.store.preferences({"agent_descriptions": {f"node{i}:codex": "v" for i in range(64)}})
        with self.assertRaises(ValueError):
            self.store.preferences({"agent_descriptions": {"codex": "new"}})
        self.assertEqual(self.store.preferences(), saved)
        updated = self.store.preferences({"agent_descriptions": {"node0:codex": "", "codex": "new"}})
        self.assertEqual(len(updated["agent_descriptions"]), 64)
        self.assertEqual(updated["agent_descriptions"]["codex"], "new")

    def test_locale_persists_across_unrelated_patches_and_reloads(self):
        self.assertEqual(self.store.preferences()["locale"], "auto")
        for locale in ("zh-CN", "en", "auto"):
            with self.subTest(locale=locale):
                self.assertEqual(self.store.preferences({"locale": locale})["locale"], locale)
                self.store.preferences({"agent_descriptions": {"codex": "有效描述"}})
                saved = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
                if locale == "auto":
                    self.assertNotIn("locale", saved)
                else:
                    self.assertEqual(saved["locale"], locale)
                self.assertEqual(ThemeStore(self.root).preferences()["locale"], locale)

    def test_legacy_config_without_locale_defaults_to_auto(self):
        config = self.root / "config.json"
        for old in ({"preset": "light"}, {"preset": "light", "_wallpaper_schema": 1}):
            with self.subTest(old=old):
                config.write_text(json.dumps(old), encoding="utf-8")
                theme = ThemeStore(self.root).preferences()
                self.assertEqual((theme["locale"], theme["preset"]), ("auto", "light"))
                self.assertEqual(json.loads(config.read_text(encoding="utf-8")), old)
                self.assertEqual(ThemeStore(self.root).preferences({"preset": "geek"})["locale"], "auto")
                self.assertNotIn("locale", json.loads(config.read_text(encoding="utf-8")))
                reloaded = ThemeStore(self.root).preferences()
                self.assertEqual((reloaded["locale"], reloaded["preset"]), ("auto", "geek"))
