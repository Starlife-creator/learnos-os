"""审计修复回归测试（P2-2 等批次）：M3 训练竞态、M5 设置被拒字段回传、
M4 上传同名唯一化、M6 还原全行键并集。"""
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db
import fsrs_bridge
import handler as handler_mod
from handler import Handler

_TEST_TMP_DIR = Path(__file__).resolve().parent / ".tmp"
_TEST_TMP_DIR.mkdir(exist_ok=True)


class TestTrainRace(unittest.TestCase):
    """M3：并发 train_async 只允许一个成功启动，其余返回 False。"""

    def setUp(self):
        self._orig_train = fsrs_bridge.train_parameters

        def slow_train(reviews):
            time.sleep(0.4)
            return True, {"sample_count": len(reviews)}

        fsrs_bridge.train_parameters = slow_train
        with fsrs_bridge._TRAIN_LOCK:
            fsrs_bridge._TRAIN_STATE.update({"running": False, "result": None, "error": None})

    def tearDown(self):
        fsrs_bridge.train_parameters = self._orig_train
        # 等后台线程收尾，避免污染其他用例
        for _ in range(50):
            if not fsrs_bridge._TRAIN_STATE["running"]:
                break
            time.sleep(0.1)

    def test_concurrent_train_async_single_start(self):
        results: list[bool] = []
        barrier = threading.Barrier(8)

        def call():
            barrier.wait()
            results.append(fsrs_bridge.train_async([(1, 3, "2026-01-01T00:00:00")]))

        threads = [threading.Thread(target=call) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)


class TestSettingsRejected(unittest.TestCase):
    """M5：设置更新中被拒字段必须出现在响应 rejected 中，不得假报全成功。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="settings_", dir=_TEST_TMP_DIR)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / "settings_test.db"
        db.DB_PATH = config.DB_PATH
        db.init_db()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls._tmp.cleanup()
        db.DB_PATH = cls._orig_db
        config.DB_PATH = cls._orig_db

    def test_rejected_field_reported(self):
        orig = handler_mod.coerce_setting

        def raising(key, raw, valid_subject_fn=None):
            if key == "model":
                raise ValueError("模型名不合法")
            return orig(key, raw, valid_subject_fn=valid_subject_fn)

        handler_mod.coerce_setting = raising
        try:
            conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
            body = json.dumps({"model": "x", "temperature": "0.5"})
            conn.request("PUT", "/api/settings", body,
                         {"Content-Type": "application/json",
                          "X-Requested-With": "LearnOS"})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
        finally:
            handler_mod.coerce_setting = orig
        self.assertEqual(resp.status, 200)
        self.assertTrue(data["ok"])
        rejected_keys = [r["key"] for r in data.get("rejected", [])]
        self.assertEqual(rejected_keys, ["model"])
        # 合法字段照常落库
        self.assertEqual(db.settings_dict().get("temperature"), "0.5")


class TestUploadUniquify(unittest.TestCase):
    """M4：同名上传不得覆盖既有文件，自动唯一化并保留两份内容。"""

    def test_same_name_uploads_kept(self):
        import material
        from config import APP_DIR

        created: list[Path] = []
        try:
            p1 = material.save_upload("audit_m4_dup.md", io.BytesIO(b"first"), 5)
            p2 = material.save_upload("audit_m4_dup.md", io.BytesIO(b"second"), 6)
            created = [APP_DIR / p1, APP_DIR / p2]
            self.assertNotEqual(p1, p2)
            self.assertEqual((APP_DIR / p1).read_bytes(), b"first")
            self.assertEqual((APP_DIR / p2).read_bytes(), b"second")
        finally:
            for p in created:
                p.unlink(missing_ok=True)


class TestRestoreUnionCols(unittest.TestCase):
    """M6：还原时列集合取全行并集；异构行的独有列不得被静默丢弃，
    结构不存在的列要出现在 dropped_columns 中。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="restore_", dir=_TEST_TMP_DIR)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / "restore_test.db"
        db.DB_PATH = config.DB_PATH
        db.init_db()

    @classmethod
    def tearDownClass(cls):
        db.close_all_connections()
        cls._tmp.cleanup()
        db.DB_PATH = cls._orig_db
        config.DB_PATH = cls._orig_db

    def test_heterogeneous_rows_keep_columns(self):
        import backup

        payload = {
            "version": 1,
            "tables": {
                "subjects": [
                    # 首行缺 builtin；次行带 builtin 与结构外列 ghost
                    {"id": "subj_a", "title": "A", "created_at": "2026-01-01"},
                    {"id": "subj_b", "title": "B", "created_at": "2026-01-01",
                     "builtin": 1, "ghost": "x"},
                ]
            },
        }
        result = backup.restore_backup(json.dumps(payload))
        self.assertEqual(result["dropped_columns"].get("subjects"), ["ghost"])
        with db.db() as conn:
            row = conn.execute(
                "SELECT builtin FROM subjects WHERE id = 'subj_b'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["builtin"], 1)


if __name__ == "__main__":
    unittest.main()
