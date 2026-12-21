import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import Event
from time import time
from urllib.request import Request
from unittest.mock import patch

from hyperade_hub_gateway.gateway import EventLog
from hyperade_hub_gateway import server, updater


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
        url = updater.RELEASES + "/download/v1.5.0/HyperADE-v1.5.0-win-x64-full.zip"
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
        return updater.UpdateManager(data, root=base / "app", stage=local / "HyperADE" / "updates")

    def _release(self, data=b"example"):
        artifact = "HyperADE-v1.5.0-win-x64-full.zip"
        raw = f'{hashlib.sha256(data).hexdigest()}  {artifact}\n'.encode("ascii")
        url = updater.RELEASES + "/download/v1.5.0/"
        metadata = dict(tag_name="v1.5.0", prerelease=False, draft=False, body="Example notes",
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
            self.assertEqual(events, [("system.update_available", {"latest_version": "1.5.0"})])
            self.assertFalse(manager.stage.exists())

    def test_cache_lifetime_and_force_throttle_by_status(self):
        release = json.dumps(self._release()[0]).encode()
        for status, first, ttl, throttle in (
            ("offline", OSError(), 60, 0), ("error", b"invalid", 60, 0),
            ("rate_limited", updater.HTTPError(updater.LATEST, 429, "limit", {}, None), 300, 5),
            ("ok", release, 1800, 5),
        ):
            for force, delay in ((False, ttl), (True, throttle)):
                with (self.subTest(status=status, force=force), tempfile.TemporaryDirectory() as temp,
                      patch.object(updater, "_fetch", side_effect=[first, release]) as fetch,
                      patch.object(updater, "monotonic", return_value=100) as clock):
                    manager = self._manager(Path(temp).resolve())
                    self.assertEqual(manager.check()["status"], status)
                    if delay:
                        clock.return_value = 100 + delay - 1
                        self.assertTrue(manager.check(force=force)["cached"])
                        self.assertEqual(fetch.call_count, 1)
                    clock.return_value = 100 + delay
                    result = manager.check(force=force)
                    self.assertFalse(result["cached"])
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(fetch.call_count, 2)

    def test_installer_updates_select_only_matching_release_exe(self):
        metadata, _, _ = self._release()
        for variant in ("Full", "Lite"):
            name = f"HyperADE-1.5.0-win-x64-{variant}-Setup.exe"
            metadata["assets"].append(dict(name=name, size=100, browser_download_url=(
                f"{updater.RELEASES}/download/v1.5.0/{name}")))
        for variant in ("Full", "Lite"):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as temp:
                manager = self._manager(Path(temp).resolve())
                with patch.object(manager, "_deployment", return_value=("installer", variant)), \
                        patch.object(updater, "_fetch", return_value=json.dumps(metadata).encode()):
                    checks = manager.check()
                    self.assertEqual(checks["asset"]["name"], f"HyperADE-1.5.0-win-x64-{variant}-Setup.exe")
                    self.assertEqual(checks["sha256_status"], "manifest_available")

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
                offer = manager.prepare("1.5.0")
                folder = manager.stage / offer["stage"]
                self.assertEqual((folder / artifact).read_bytes(), contents)
                self.assertNotIn("artifact_path", offer)
                contents = b"changed"
                with self.assertRaisesRegex(ValueError, "update_checksum_mismatch"):
                    manager.prepare("1.5.0")
                self.assertEqual(list(manager.stage.iterdir()), [folder])
                manager.stage = manager.hub_data / "updates"
                with self.assertRaisesRegex(ValueError, "unsafe_update_directory"):
                    manager.prepare("1.5.0")
            self.assertEqual((manager.hub_data / "keep.txt").read_text(), "untouched")
            self.assertFalse((manager.hub_data / "updates").exists())

    def test_duplicate_checksums_and_source_worktree_never_stage(self):
        _, raw, artifact = self._release()
        with self.assertRaisesRegex(ValueError, "update_checksum_missing_or_duplicate"):
            updater.checksum(raw + raw, artifact)
        with tempfile.TemporaryDirectory() as temp:
            manager = self._manager(Path(temp).resolve())
            manager.root.mkdir()
            (manager.root / ".git").write_text("gitdir: missing-worktree-metadata")
            with self.assertRaisesRegex(ValueError, "source_update_manual_only"):
                manager.prepare("1.5.0")
            self.assertFalse(manager.stage.exists())

    def test_replay_filters_private_updates_without_losing_public_frames(self):
        log, stop = EventLog(), Event()
        log.add({"type": "system.update_available", "payload": {"latest_version": "1.5.0"}}, local_only=True)
        log.add({"type": "mesh.updated", "payload": {}})
        stream = log.read(0, stop, deadline=time() + 1)
        self.assertIn(b'"type":"mesh.updated"', next(stream))
        local = log.read(0, stop, deadline=time() + 1, allow_local=True)
        self.assertIn(b'"type":"system.update_available"', next(local))

    def test_timeouts_and_open_outbound_integration(self):
        self.assertEqual(updater.TIMEOUT, 15)
        self.assertEqual(server._UPDATE_CHECK_TIMEOUT, 18.0)
        with patch.object(updater, "open_outbound", return_value="resp") as opened:
            self.assertEqual(updater._open(updater.LATEST, asset=False), "resp")
        req = opened.call_args.args[0]
        self.assertEqual(req.full_url, updater.LATEST)
        self.assertEqual(opened.call_args.kwargs["timeout"], 15)
        handlers = opened.call_args.kwargs["opener_handlers"]
        self.assertEqual(len(handlers), 1)
        self.assertIsInstance(handlers[0], updater.Redirect)
        self.assertFalse(handlers[0].allow)

        # Asset download deadline remains 120s (distinct from 15s metadata check timeout).
        class _Stream:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def geturl(self): return updater.RELEASES + "/download/v1.5.0/HyperADE-v1.5.0-win-x64-full.zip"
            def read1(self, _n):
                if not hasattr(self, "_done"):
                    self._done = True
                    return b"abc"
                return b""

        ticks = iter([100.0, 219.0, 219.5])
        with tempfile.TemporaryFile() as out, \
                patch.object(updater, "_open", return_value=_Stream()), \
                patch.object(updater, "monotonic", side_effect=lambda: next(ticks)):
            digest = updater._fetch(updater.RELEASES + "/download/v1.5.0/HyperADE-v1.5.0-win-x64-full.zip",
                                    1024, asset=True, output=out)
            self.assertEqual(digest, hashlib.sha256(b"abc").hexdigest())

    def test_deployment_git_status_uses_devnull_and_no_window(self):
        with tempfile.TemporaryDirectory() as temp:
            manager = self._manager(Path(temp).resolve())
            manager.root.mkdir()
            (manager.root / ".git").mkdir()
            fake = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
            with patch.object(updater.subprocess, "run", return_value=fake) as run_mock:
                self.assertEqual(manager._deployment(), ("source_clean", None))
            kwargs = run_mock.call_args.kwargs
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                self.assertEqual(kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
            else:
                self.assertNotIn("creationflags", kwargs)
