import hashlib
from io import BytesIO
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from threading import Event
from time import time
from urllib.request import Request
from unittest.mock import patch

from hyperade_hub_gateway.gateway import EventLog
from hyperade_hub_gateway import updater


def windows_zip(variant, *, commercial=False):
    channel = "commercial-" if commercial else ""
    return f"HyperADE-v1.2.3-win-x64-{channel}{variant.lower()}.zip"


class UpdateTests(unittest.TestCase):
    def test_semver_precedence_and_invalid_inputs(self):
        chain = ("1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta",
                 "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0")
        self.assertTrue(all(updater.is_newer_version(b, a) for a, b in zip(chain, chain[1:])))
        self.assertTrue(updater.is_newer_version("v0.10.0", "0.9.4"))
        self.assertFalse(updater.is_newer_version("1.0.0+other", "1.0.0+build"))
        for bad in ("1.2", "01.2.3", "1.2.3-01", "1.2.3-a..b", "1.2.3+b.", "1.2.3\n", "1.2.٣", None):
            self.assertIsNone(updater.parse_semver(bad))

    def test_download_allowlist_and_every_redirect(self):
        url = updater.RELEASES + "/download/v1.2.3/HyperADE-v1.2.3-win-x64-full.zip"
        redirect = updater.Redirect(updater.DOWNLOAD_HOSTS, True)
        good = "https://objects.githubusercontent.com/asset"
        self.assertEqual(redirect.redirect_request(Request(url), None, 302, "", {}, good).full_url, good)
        release_asset = "https://release-assets.githubusercontent.com/github-production-release-asset/example"
        hop = redirect.redirect_request(Request(url), None, 302, "", {}, release_asset)
        self.assertEqual(hop.full_url, release_asset)
        self.assertEqual(redirect.redirect_request(hop, None, 302, "", {}, good).full_url, good)
        for bad in ("http://github.com/file", "https://github.com.example.test/a", "https://me@github.com/a",
                    "https://github.com:443/a", "https://objects.githubusercontent.com/a#part",
                    "http://release-assets.githubusercontent.com/asset",
                    "https://release-assets.githubusercontent.com.example.test/asset", "https://evil.example/a"):
            with self.subTest(url=bad), self.assertRaisesRegex(ValueError, "update_origin_denied"):
                redirect.redirect_request(Request(url), None, 302, "", {}, bad)
            with self.subTest(second_redirect=bad), self.assertRaisesRegex(ValueError, "update_origin_denied"):
                redirect.redirect_request(hop, None, 302, "", {}, bad)
        with self.assertRaises(ValueError):
            updater.Redirect({"api.github.com"}, False).redirect_request(
                Request(updater.LATEST), None, 302, "", {}, updater.LATEST)

    def _manager(self, base):
        data, local = base / "hub-data-fixture", base / "local"
        data.mkdir()
        local.mkdir()
        (data / "keep.txt").write_text("untouched")
        manager = updater.UpdateManager(data, root=base / "app", stage=local / "HyperADE" / "updates")
        sprites = manager.root / "web-dist/theme/sprites"
        sprites.mkdir(parents=True)
        (sprites / "sample.webp").write_bytes(b"fixture only")
        return manager

    def _release(self, data=b"example", artifact="HyperADE-v1.2.3-win-x64-full.zip"):
        raw = f'{hashlib.sha256(data).hexdigest()}  {artifact}\n'.encode("ascii")
        url = updater.RELEASES + "/download/v1.2.3/"
        metadata = dict(tag_name="v1.2.3", prerelease=False, draft=False, body="Example notes",
                        assets=[dict(name=n, browser_download_url=url + n, size=len(content)) for n, content in
                                ((updater.MANIFEST, raw), (artifact, data))])
        return metadata, raw, artifact

    def test_check_caches_and_announces_without_downloading_assets(self):
        with tempfile.TemporaryDirectory() as temp:
            manager = self._manager(Path(temp).resolve())
            metadata, _, _ = self._release()
            events = []
            with patch.object(manager, "_deployment", return_value=("portable", "Full")), patch.object(
                updater, "_fetch", return_value=json.dumps(metadata).encode()
            ) as fetch, patch.object(updater, "monotonic", return_value=10) as clock:
                announce = lambda kind, data: events.append((kind, data))
                self.assertTrue(manager.check(announce=announce)["update_available"])
                self.assertTrue(manager.check(announce=announce)["cached"])
                clock.return_value += updater.CACHE_TTL - 1
                self.assertTrue(manager.check(announce=announce)["cached"])
                self.assertEqual(fetch.call_count, 1)
                clock.return_value += 1
                self.assertFalse(manager.check(announce=announce)["cached"])
                self.assertEqual(fetch.call_count, 2)
            self.assertEqual(events, [("system.update_available", {"latest_version": "1.2.3"})])
            self.assertFalse(manager.stage.exists())

    def test_installer_updates_select_only_matching_release_exe(self):
        metadata, _, _ = self._release()
        for variant in ("Full", "Lite"):
            name = f"HyperADE-1.2.3-win-x64-{variant}-Setup.exe"
            metadata["assets"].append(dict(name=name, size=100, browser_download_url=(
                f"{updater.RELEASES}/download/v1.2.3/{name}")))
        for variant in ("Full", "Lite"):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as temp:
                manager = self._manager(Path(temp).resolve())
                with patch.object(manager, "_deployment", return_value=("installer", variant)), \
                        patch.object(updater, "_fetch", return_value=json.dumps(metadata).encode()):
                    checks = manager.check()
                    self.assertEqual(checks["asset"]["name"], f"HyperADE-1.2.3-win-x64-{variant}-Setup.exe")
                    self.assertEqual(checks["sha256_status"], "manifest_available")

    def test_commercial_channel_and_markerless_fallback_never_offer_standard(self):
        for variant in ("Lite", "Full"):
            for mode in ("portable", "installer"):
                for marker in (True, False):
                    with self.subTest(variant=variant, mode=mode, marker=marker), tempfile.TemporaryDirectory() as temp:
                        manager = self._manager(Path(temp).resolve())
                        if marker:
                            # The marker wins even if old UI files are still present.
                            (manager.root / "edition.txt").write_bytes(b"commercial\r\n")
                        else:
                            (manager.root / "web-dist/theme/sprites/sample.webp").unlink()
                        name = windows_zip(variant, commercial=True)
                        metadata, _, standard = self._release(artifact=windows_zip(variant))
                        assets = metadata["assets"]
                        other = f"HyperADE-1.2.3-win-x64-{variant}-Setup.exe"
                        wrong = windows_zip("Lite" if variant == "Full" else "Full", commercial=True)
                        for asset in (other, wrong):
                            assets.append(dict(name=asset, size=100, browser_download_url=f"{updater.RELEASES}/download/v1.2.3/{asset}"))
                        with patch.object(manager, "_deployment", return_value=(mode, variant)), \
                                patch.object(updater, "_fetch", side_effect=lambda *_a, **_k: json.dumps(metadata).encode()), \
                                patch.object(updater, "monotonic", return_value=10) as clock:
                            result = manager.check()
                            self.assertEqual(result["edition"], "commercial")
                            self.assertIsNone(result["asset"], standard)
                            self.assertEqual(result["sha256_status"], "manual_update_required")
                            self.assertIn("手动升级", result["release_notes"])
                            with self.assertRaisesRegex(ValueError, "manual_update_required"):
                                manager.prepare("1.2.3")
                            assets.append(dict(name=name, size=100, browser_download_url=f"{updater.RELEASES}/download/v1.2.3/{name}"))
                            clock.return_value += 5
                            result = manager.check(force=True)
                            if mode == "portable":
                                self.assertEqual(result["asset"]["name"], name)
                            else:
                                self.assertIsNone(result["asset"])
                                self.assertEqual(result["sha256_status"], "manual_update_required")

    def test_manifest_boolean_takes_precedence_over_legacy_signals(self):
        for manifest, sprite, marker, expected in (
                (b'{"commercial": false}', False, False, "standard"),
                (b'{"commercial": false}', False, True, "standard"),
                (b'{"commercial": true}', True, False, "commercial"),
                (b'{}', True, False, "standard"),
                (b'{"commercial": "false"}', False, False, "commercial"),
                (b'{"commercial": 1}', True, False, "standard"),
                (b'{', True, False, "standard")):
            with self.subTest(manifest=manifest, sprite=sprite, marker=marker), tempfile.TemporaryDirectory() as temp:
                manager = self._manager(Path(temp).resolve())
                (manager.root / "manifest.json").write_bytes(manifest)
                if not sprite:
                    (manager.root / "web-dist/theme/sprites/sample.webp").unlink()
                if marker:
                    (manager.root / "edition.txt").write_bytes(b"commercial\n")
                self.assertEqual(updater._distribution(manager.root), expected)

    def test_cached_standard_offer_is_invalid_after_edition_change(self):
        with tempfile.TemporaryDirectory() as temp:
            manager = self._manager(Path(temp).resolve())
            metadata, _, artifact = self._release()
            with patch.object(manager, "_deployment", return_value=("portable", "Full")), \
                    patch.object(updater, "_fetch", return_value=json.dumps(metadata).encode()):
                self.assertEqual(manager.check()["asset"]["name"], artifact)
                (manager.root / "edition.txt").write_bytes(b"commercial\n")
                with self.assertRaisesRegex(ValueError, "manual_update_required"):
                    manager.prepare("1.2.3")
                self.assertIsNone(manager.check()["asset"])
                (manager.root / "edition.txt").write_bytes(b"invalid\n")
                self.assertEqual(manager.check()["edition"], "unknown")
                self.assertIsNone(manager.check()["asset"])

    def test_commercial_zip_payload_must_match_edition_and_have_no_sprite_webps(self):
        artifact = windows_zip("Full", commercial=True)
        root = "HyperADE-win-x64-commercial-full"
        for marker, extra, expected in (
                (b"commercial\n", None, None),
                (None, None, "commercial_update_edition_missing_or_invalid"),
                (b"standard", None, "commercial_update_edition_missing_or_invalid"),
                (b"commercial\n", (f"{root}/Edition.txt", b"fixture"), "commercial_update_edition_missing_or_invalid"),
                (b"commercial\n", (f"{root}/web-dist/Theme/Sprites/nested/SAMPLE.WEBP", b"fixture"), "commercial_update_contains_sprites"),
                (b"commercial\n", (root + r"\web-dist\theme\sprites\SAMPLE.webp", b"fixture"), "commercial_update_contains_sprites"),
                (b"commercial\n", (f"{root}/manifest.json", b'{"commercial": true}'), None),
                (b"commercial\n", (f"{root}/manifest.json", b'{"commercial": false}'), "commercial_update_manifest_conflict")):
            with self.subTest(marker=marker, extra=extra), tempfile.TemporaryDirectory() as temp:
                manager = self._manager(Path(temp).resolve())
                (manager.root / "edition.txt").write_bytes(b"commercial\n")
                payload = BytesIO()
                with zipfile.ZipFile(payload, "w") as archive:
                    archive.writestr(f"{root}/web-dist/index.html", "fixture")
                    if marker:
                        archive.writestr(f"{root}/edition.txt", marker)
                    if extra:
                        archive.writestr(*extra)
                data = payload.getvalue()
                metadata, raw, _ = self._release(data, artifact)

                def fetch(url, _limit, *, asset=False, output=None, **_):
                    if not asset:
                        return json.dumps(metadata).encode()
                    if url.endswith(updater.MANIFEST):
                        return raw
                    output.write(data)
                    return hashlib.sha256(data).hexdigest()

                with patch.object(manager, "_deployment", return_value=("portable", "Full")), \
                        patch.object(updater, "_fetch", side_effect=fetch):
                    self.assertEqual(manager.check()["asset"]["name"], artifact)
                    if expected:
                        with self.assertRaisesRegex(ValueError, expected):
                            manager.prepare("1.2.3")
                        self.assertEqual(list(manager.stage.iterdir()), [])
                    else:
                        offer = manager.prepare("1.2.3")
                        self.assertEqual(offer["artifact_name"], artifact)
                self.assertEqual((manager.root / "edition.txt").read_bytes(), b"commercial\n")

    def test_staging_verifies_sha_and_cleans_only_failed_download(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            manager = self._manager(base)
            metadata, raw, artifact = self._release()
            contents = b"example"

            def fetch(url, limit, *, asset=False, output=None, **_):
                if not asset:
                    return json.dumps(metadata).encode()
                if url.endswith(updater.MANIFEST):
                    return raw
                output.write(contents)
                return hashlib.sha256(contents).hexdigest()

            with patch.object(manager, "_deployment", return_value=("portable", "Full")), patch.object(
                updater, "_fetch", side_effect=fetch
            ):
                self.assertEqual(manager.check()["sha256_status"], "manifest_available")
                offer = manager.prepare("1.2.3")
                folder = manager.stage / offer["stage"]
                self.assertEqual((folder / artifact).read_bytes(), contents)
                self.assertNotIn("artifact_path", offer)
                contents = b"changed"
                with self.assertRaisesRegex(ValueError, "update_checksum_mismatch"):
                    manager.prepare("1.2.3")
                self.assertEqual(list(manager.stage.iterdir()), [folder])
                manager.stage = manager.hub_data / "updates"
                with self.assertRaisesRegex(ValueError, "unsafe_update_directory"):
                    manager.prepare("1.2.3")
            self.assertEqual((manager.hub_data / "keep.txt").read_text(), "untouched")
            self.assertFalse((manager.hub_data / "updates").exists())

    def test_duplicate_checksums_and_source_worktree_never_stage(self):
        _, raw, artifact = self._release()
        with self.assertRaisesRegex(ValueError, "update_checksum_missing_or_duplicate"):
            updater.checksum(raw + raw, artifact)
        with tempfile.TemporaryDirectory() as temp:
            manager = self._manager(Path(temp).resolve())
            (manager.root / ".git").write_text("gitdir: missing-worktree-metadata")
            with self.assertRaisesRegex(ValueError, "source_update_manual_only"):
                manager.prepare("1.2.3")
            self.assertFalse(manager.stage.exists())

    def test_replay_filters_private_updates_without_losing_public_frames(self):
        log, stop = EventLog(), Event()
        log.add({"type": "system.update_available", "payload": {"latest_version": "1.2.3"}}, local_only=True)
        log.add({"type": "mesh.updated", "payload": {}})
        stream = log.read(0, stop, deadline=time() + 1)
        self.assertIn(b'"type":"mesh.updated"', next(stream))
        local = log.read(0, stop, deadline=time() + 1, allow_local=True)
        self.assertIn(b'"type":"system.update_available"', next(local))
