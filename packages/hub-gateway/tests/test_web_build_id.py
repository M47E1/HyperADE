import json
import tempfile
import unittest
from pathlib import Path

from hyperade_hub_gateway.assets import AssetCache
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.server import GatewayServer
from test_hub_gateway import TOKEN, request, running


class WebBuildIdTests(unittest.TestCase):
    def test_build_tracks_the_cached_index_etag(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            self.assertEqual(AssetCache(root).build_id, "")
            index = root / "index.html"
            index.write_bytes(b"first")
            cache = AssetCache(root)
            self.assertRegex(cache.build_id, r"^[0-9a-f]{32}$")
            self.assertEqual(cache.get("/", {})[1]["ETag"], f'W/"{cache.build_id}"')
            (root / "app.js").write_bytes(b"other")
            self.assertEqual(AssetCache(root).build_id, cache.build_id)
            index.write_bytes(b"second")
            self.assertNotEqual(AssetCache(root).build_id, cache.build_id)

    def test_only_mesh_advertises_web_build(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            web = root / "web"
            web.mkdir()
            (web / "index.html").write_bytes(b"demo")
            hub = Gateway(data_dir=root / "data", web_dist=web, demo=True)
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                port = server.server_port
                mesh = json.loads(request(port, "GET", "/api/mesh/state")[2])
                self.assertTrue(hub.assets.build_id)
                self.assertEqual(mesh["web_build_id"], hub.assets.build_id)
                health = json.loads(request(port, "GET", "/api/health", auth=False)[2])
                self.assertEqual(set(health), {"ok", "service", "version", "shell_protocol", "demo_mode"})
