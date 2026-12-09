"""审计 H2/H3 回归测试：暴露模式读鉴权 + /api/rag/open 迁 POST。

- H2：暴露模式（HOST 非回环）下 GET /api/*（health 豁免）与 /media/*
  必须携带有效 Bearer 令牌；回环模式保持零摩擦。
- H3：/api/rag/open 有本机副作用，只允许 POST（走写鉴权闸门），
  GET 不再可达，杜绝跨站 <img> 触发打开本机文件。
"""
import json
import os
import sys
import tempfile
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auth
import config
import db
from handler import Handler

_TEST_TMP_DIR = Path(__file__).resolve().parent / ".tmp"
_TEST_TMP_DIR.mkdir(exist_ok=True)

_TOKEN = "test-exposed-token"


class TestExposedMode(unittest.TestCase):
    server: ThreadingHTTPServer
    thread: Thread

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="exposed_", dir=_TEST_TMP_DIR)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / "exposed_test.db"
        db.DB_PATH = config.DB_PATH
        db.init_db()
        # 切换为暴露模式（auth 按模块全局读取 HOST/API_TOKEN）
        cls._orig_host, cls._orig_token = auth.HOST, auth.API_TOKEN
        auth.HOST = "0.0.0.0"
        auth.API_TOKEN = _TOKEN
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        auth.HOST, auth.API_TOKEN = cls._orig_host, cls._orig_token
        cls._tmp.cleanup()
        db.DB_PATH = cls._orig_db
        config.DB_PATH = cls._orig_db

    def _request(self, method, path, body=None, token=None, csrf=True):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        data = json.dumps(body) if body is not None else None
        headers = {"Content-Type": "application/json"}
        if csrf:
            headers["X-Requested-With"] = "LearnOS"
        if token:
            headers["Authorization"] = "Bearer " + token
        conn.request(method, path, data, headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        conn.close()
        try:
            return resp.status, json.loads(raw)
        except json.JSONDecodeError:
            return resp.status, {}

    # ── H2 ──────────────────────────────────────────────
    def test_get_api_without_token_401(self):
        status, _ = self._request("GET", "/api/settings")
        self.assertEqual(status, 401)

    def test_get_api_with_wrong_token_401(self):
        status, _ = self._request("GET", "/api/settings", token="wrong")
        self.assertEqual(status, 401)

    def test_get_api_with_token_200(self):
        status, data = self._request("GET", "/api/settings", token=_TOKEN)
        self.assertEqual(status, 200)
        self.assertIsInstance(data, dict)

    def test_health_exempt(self):
        status, data = self._request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

    def test_media_without_token_401(self):
        status, _ = self._request("GET", "/media/whatever.png")
        self.assertEqual(status, 401)

    # ── H3 ──────────────────────────────────────────────
    def test_rag_open_get_not_routed(self):
        # 带合法令牌 GET 也不能再触达打开文件的处理（落到静态 404）
        status, _ = self._request("GET", "/api/rag/open?path=x", token=_TOKEN)
        self.assertEqual(status, 404)

    def test_rag_open_post_requires_csrf(self):
        status, _ = self._request(
            "POST", "/api/rag/open", {"path": "nope.md"}, token=_TOKEN, csrf=False
        )
        self.assertEqual(status, 403)

    def test_rag_open_post_unregistered_path_400(self):
        status, data = self._request(
            "POST", "/api/rag/open", {"path": "nope.md"}, token=_TOKEN
        )
        self.assertEqual(status, 400)
        self.assertIn("未登记", data.get("error", ""))


if __name__ == "__main__":
    unittest.main()
