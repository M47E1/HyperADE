import errno
import os
import ssl
import subprocess
import sys
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request

from hyperade_notify import proxy

_PUBLIC = "https://api.github.com/repos/M47E1/HyperADE/releases/latest"


def _clear_proxy_env():
    return {
        k: "" for k in (
            "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
            "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
        )
    }


class ProxyResolutionTests(unittest.TestCase):
    def setUp(self):
        env_patch = patch.dict(os.environ, _clear_proxy_env(), clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        reg_patch = patch.object(proxy, "_read_windows_registry", return_value=(None, ""))
        reg_patch.start()
        self.addCleanup(reg_patch.stop)

    def test_env_and_registry_normalization(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7897"}):
            self.assertEqual(proxy.resolve_proxy(_PUBLIC), "http://127.0.0.1:7897")
        with patch.dict(os.environ, {"https_proxy": "https://proxy.example:8443"}):
            self.assertEqual(proxy.resolve_proxy(_PUBLIC), "https://proxy.example:8443")
        with patch.dict(os.environ, {"ALL_PROXY": "127.0.0.1:7897"}):
            self.assertEqual(proxy.resolve_proxy(_PUBLIC), "http://127.0.0.1:7897")
            self.assertEqual(proxy.resolve_proxy("http://example.com/a"), "http://127.0.0.1:7897")

        # Empty env falls back to registry settings (bare host:port and split protocols).
        with patch.object(proxy, "winreg", object()):
            with patch.object(proxy, "_read_windows_registry", return_value=("127.0.0.1:7897", "")):
                self.assertEqual(proxy.resolve_proxy(_PUBLIC), "http://127.0.0.1:7897")
            with patch.object(proxy, "_read_windows_registry", return_value=("[::1]:7897", "")):
                self.assertEqual(proxy.resolve_proxy(_PUBLIC), "http://[::1]:7897")
            split = "http=127.0.0.1:7897; https=127.0.0.1:7898; socks=127.0.0.1:7899;"
            with patch.object(proxy, "_read_windows_registry", return_value=(split, "")):
                self.assertEqual(proxy.resolve_proxy(_PUBLIC), "http://127.0.0.1:7898")
                self.assertEqual(proxy.resolve_proxy("http://example.com/"), "http://127.0.0.1:7897")
            # Env takes precedence over registry when not in -I mode.
            with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9000"}), \
                    patch.object(proxy, "_read_windows_registry", return_value=("127.0.0.1:7897", "")):
                self.assertEqual(proxy.resolve_proxy(_PUBLIC), "http://127.0.0.1:9000")

    def test_adversarial_proxy_urls_are_rejected(self):
        bad_proxies = (
            "http://user:pass@127.0.0.1:7897",
            "http://user@127.0.0.1:7897",
            "user:pass@127.0.0.1:7897",
            "http://127.0.0.1:7897\r\nX-Inject: 1",
            "http://127.0.0.1:7897\n",
            "http://127.0.0.1:7897\x00",
            "http://127.0.0.1:7897\t",
            "http://127.0.0.1: 7897",
            "http://127.0.0.1:7897\\evil",
            "socks5://127.0.0.1:1080",
            "socks4://127.0.0.1:1080",
            "file:///etc/passwd",
            "ftp://127.0.0.1:21",
            "http://:7897",
            "http://127.0.0.1:0",
            "http://127.0.0.1:65536",
            "http://127.0.0.1:",
            "http://127.0.0.1:7897/path",
            "http://127.0.0.1:7897?q=1",
            "http://127.0.0.1:7897#frag",
            "http://[::1]garbage",
        )
        for bad in bad_proxies:
            with self.subTest(bad=bad):
                with patch.dict(os.environ, {"HTTPS_PROXY": bad, "ALL_PROXY": "http://127.0.0.1:7897"}):
                    self.assertIsNone(proxy.resolve_proxy(_PUBLIC))
        with patch.object(proxy, "winreg", object()), \
                patch.object(proxy, "_read_windows_registry", return_value=("socks=127.0.0.1:1080", "")):
            self.assertIsNone(proxy.resolve_proxy(_PUBLIC))

    def test_direct_targets_and_bypass_never_call_proxy_bypass_registry(self):
        direct_urls = (
            "http://localhost:8080/a",
            "https://sub.localhost/a",
            "https://printer.local/a",
            "http://127.0.0.1:9000/a",
            "https://127.9.8.7/a",
            "http://[::1]:8080/a",
            "https://[::ffff:127.0.0.1]/a",
            "https://10.0.0.5/a",
            "https://172.16.0.1/a",
            "https://172.31.255.254/a",
            "https://192.168.1.1/a",
            "https://169.254.169.254/latest",
            "https://[fe80::1]/a",
            "https://100.64.0.1/a",
            "https://100.100.100.100/a",
            "https://[fc00::1]/a",
            "https://[fd7a:115c:a1e0::1]/a",
            "https://0.0.0.0/a",
            "https://[::]/a",
        )
        public_urls = (
            _PUBLIC,
            "https://1.1.1.1/a",
            "https://172.32.0.1/a",
            "https://100.128.0.1/a",
        )
        boom = Mock(side_effect=AssertionError("proxy_bypass must never be called"))
        patches = [patch.object(urllib.request, "proxy_bypass", boom)]
        if hasattr(urllib.request, "proxy_bypass_registry"):
            patches.append(patch.object(urllib.request, "proxy_bypass_registry", boom))
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7897", "HTTP_PROXY": "http://127.0.0.1:7897"}):
            for p in patches:
                p.start()
            try:
                for url in direct_urls:
                    with self.subTest(direct=url):
                        self.assertTrue(proxy.is_direct_target(url, override=""))
                        self.assertIsNone(proxy.resolve_proxy(url))
                for url in public_urls:
                    with self.subTest(public=url):
                        self.assertFalse(proxy.is_direct_target(url, override=""))
                        self.assertEqual(proxy.resolve_proxy(url), "http://127.0.0.1:7897")
            finally:
                for p in patches:
                    p.stop()
        boom.assert_not_called()

    def test_proxy_override_and_no_proxy_matching(self):
        override = "<local>;*.internal;198.51.100.0/24;exact.example.test"
        self.assertTrue(proxy.is_direct_target("http://intranet/path", override=override))
        self.assertTrue(proxy.is_direct_target("https://svc.internal/path", override=override))
        self.assertTrue(proxy.is_direct_target("https://198.51.100.42/path", override=override))
        self.assertTrue(proxy.is_direct_target("https://exact.example.test/path", override=override))
        self.assertTrue(proxy.is_direct_target("https://sub.exact.example.test/path", override=override))
        self.assertFalse(proxy.is_direct_target("https://evilinternal.com/path", override=override))
        self.assertFalse(proxy.is_direct_target("https://evilinternal/path", override="*.internal"))
        self.assertFalse(proxy.is_direct_target(_PUBLIC, override=override))

        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7897", "NO_PROXY": ".github.com,203.0.113.0/24"}):
            self.assertIsNone(proxy.resolve_proxy(_PUBLIC))
            self.assertIsNone(proxy.resolve_proxy("https://github.com/"))
            self.assertIsNone(proxy.resolve_proxy("https://203.0.113.9/"))
            self.assertEqual(proxy.resolve_proxy("https://evilgithub.com/"), "http://127.0.0.1:7897")

        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7897", "NO_PROXY": "*"}):
            self.assertIsNone(proxy.resolve_proxy(_PUBLIC))

        with patch.object(proxy, "winreg", object()), \
                patch.object(proxy, "_read_windows_registry", return_value=("127.0.0.1:7897", "<local>;*.internal")):
            self.assertIsNone(proxy.resolve_proxy("https://intranet/x"))
            self.assertIsNone(proxy.resolve_proxy("https://api.internal/x"))
            self.assertEqual(proxy.resolve_proxy(_PUBLIC), "http://127.0.0.1:7897")

    def test_isolated_mode_ignores_env_and_uses_registry(self):
        fake_flags = SimpleNamespace(ignore_environment=1)
        with patch.object(proxy.sys, "flags", fake_flags), \
                patch.object(proxy, "winreg", object()), \
                patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "*"}), \
                patch.object(proxy, "_read_windows_registry", return_value=("127.0.0.1:7897", "")):
            self.assertEqual(proxy.resolve_proxy(_PUBLIC), "http://127.0.0.1:7897")

        # Verify actual `python -I -S` invocation imports cleanly and ignores env proxy vars.
        notify_pkg = str(Path(__file__).resolve().parents[1])
        code = "\n".join((
            f"import sys; sys.path.insert(0, {notify_pkg!r})",
            "from unittest.mock import patch",
            "from hyperade_notify import proxy",
            "assert sys.flags.ignore_environment",
            "with patch.object(proxy, 'winreg', object()), patch.object(proxy, '_read_windows_registry', return_value=('127.0.0.1:7897', '')):",
            f"    assert proxy.resolve_proxy({_PUBLIC!r}) == 'http://127.0.0.1:7897'",
        ))
        env = dict(os.environ, HTTPS_PROXY="http://127.0.0.1:9999", NO_PROXY="*")
        proc = subprocess.run([sys.executable, "-I", "-S", "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class OpenOutboundTests(unittest.TestCase):
    def test_fallback_on_proxy_connect_errors_preserves_clean_request(self):
        errors = (
            URLError(ConnectionRefusedError("refused")),
            URLError(ConnectionResetError("reset")),
            URLError(ConnectionAbortedError("aborted")),
            URLError(TimeoutError("timed out")),
            URLError(OSError(errno.ECONNREFUSED, "refused")),
            TimeoutError("direct timeout"),
        )
        for err in errors:
            with self.subTest(err=repr(err)):
                calls = []
                sentinel = object()

                def fake_build(*handlers):
                    ph = next(h for h in handlers if isinstance(h, ProxyHandler))
                    opener = Mock()

                    def fake_open(req, timeout=None):
                        calls.append((dict(ph.proxies), req.host, getattr(req, "_tunnel_host", None), timeout, req.get_method()))
                        if ph.proxies:
                            # Simulate urllib ProxyHandler mutating req on the failed proxy attempt.
                            req.set_proxy("127.0.0.1:7897", "http")
                            raise err
                        return sentinel

                    opener.open.side_effect = fake_open
                    return opener

                req = Request(_PUBLIC, headers={"User-Agent": "Test"}, method="GET")
                with patch.object(proxy, "resolve_proxy", return_value="http://127.0.0.1:7897"), \
                        patch.object(urllib.request, "build_opener", side_effect=fake_build):
                    result = proxy.open_outbound(req, timeout=15)
                self.assertIs(result, sentinel)
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0][0], {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"})
                self.assertEqual(calls[1][0], {})
                # Fallback request must not retain mutated proxy host / tunnel host.
                self.assertEqual(calls[1][1], "api.github.com")
                self.assertIsNone(calls[1][2])
                self.assertGreaterEqual(calls[1][3], 1.0)
                self.assertLessEqual(calls[1][3], 15.0)

    def test_http_errors_and_tls_errors_do_not_fallback(self):
        for exc in (
            HTTPError(_PUBLIC, 429, "Too Many Requests", {}, None),
            HTTPError(_PUBLIC, 403, "Forbidden", {}, None),
            HTTPError(_PUBLIC, 500, "Server Error", {}, None),
            URLError(ssl.SSLError("certificate verify failed")),
        ):
            with self.subTest(exc=repr(exc)):
                opener = Mock()
                opener.open.side_effect = exc
                with patch.object(proxy, "resolve_proxy", return_value="http://127.0.0.1:7897"), \
                        patch.object(urllib.request, "build_opener", return_value=opener) as build:
                    with self.assertRaises(type(exc)):
                        proxy.open_outbound(Request(_PUBLIC), timeout=15)
                self.assertEqual(build.call_count, 1)

    def test_allow_proxy_false_forces_direct(self):
        opener = Mock()
        opener.open.return_value = "ok"
        seen = []

        def fake_build(*handlers):
            seen.append(dict(next(h for h in handlers if isinstance(h, ProxyHandler)).proxies))
            return opener

        with patch.object(proxy, "resolve_proxy", return_value="http://127.0.0.1:7897") as resolve, \
                patch.object(urllib.request, "build_opener", side_effect=fake_build):
            self.assertEqual(proxy.open_outbound(Request(_PUBLIC), timeout=5, allow_proxy=False), "ok")
        resolve.assert_not_called()
        self.assertEqual(seen, [{}])

    def test_explicit_proxy_handler_never_calls_proxy_bypass(self):
        seen = []

        sentinel = SimpleNamespace(code=200, msg="OK", info=lambda: {})

        class _CaptureHTTPSHandler(urllib.request.BaseHandler):
            handler_order = 200

            def https_open(self, req):
                seen.append((req.host, getattr(req, "_tunnel_host", None)))
                return sentinel

        boom = Mock(side_effect=AssertionError("must not call proxy_bypass"))
        patches = [
            patch.object(proxy, "resolve_proxy", return_value="http://127.0.0.1:7897"),
            patch.object(proxy, "_read_windows_registry", return_value=(None, "")),
            patch.dict(os.environ, _clear_proxy_env(), clear=False),
            patch.object(urllib.request, "proxy_bypass", boom),
        ]
        if hasattr(urllib.request, "proxy_bypass_registry"):
            patches.append(patch.object(urllib.request, "proxy_bypass_registry", boom))
        for p in patches:
            p.start()
        try:
            res = proxy.open_outbound(Request(_PUBLIC), opener_handlers=(_CaptureHTTPSHandler(),), timeout=5)
        finally:
            for p in patches:
                p.stop()
        self.assertIs(res, sentinel)
        self.assertEqual(seen, [("127.0.0.1:7897", "api.github.com")])
        boom.assert_not_called()

    def test_explicit_proxy_handler_skips_direct_redirect_targets(self):
        handler = proxy._ExplicitProxyHandler({"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"})
        for direct_url, expected_host in (
            ("http://127.0.0.1:8080/x", "127.0.0.1:8080"),
            ("https://10.0.0.5/internal", "10.0.0.5"),
        ):
            with self.subTest(url=direct_url):
                req = Request(direct_url)
                self.assertIsNone(handler.proxy_open(req, "http://127.0.0.1:7897", req.type))
                self.assertEqual(req.host, expected_host)
                self.assertIsNone(getattr(req, "_tunnel_host", None))


if __name__ == "__main__":
    unittest.main()
