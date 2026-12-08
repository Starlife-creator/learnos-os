"""审计修复回归测试（P2-2 等批次）：M3 训练竞态、M5 设置被拒字段回传、
M4 上传同名唯一化、M6 还原全行键并集。"""
import importlib.util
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


class TestEmbedSsrf(unittest.TestCase):
    """L1：embed() 必须先过 _check_ai_target，私网目标在未允许本地端点时拒绝。"""

    def test_embed_private_target_rejected(self):
        import ai_client

        orig = ai_client.get_cached_settings
        ai_client.get_cached_settings = lambda: {
            "embedding_model": "m", "model": "m",
            "api_base": "http://169.254.169.254/v1",
            "api_key": "k", "allow_local_ai": "0",
        }
        try:
            with self.assertRaises(ValueError):
                ai_client.embed(["hello"])
        finally:
            ai_client.get_cached_settings = orig


@unittest.skipUnless(__import__("keystore").crypto_available(),
                     "cryptography 未安装，跳过")
class TestPbkdf2Upgrade(unittest.TestCase):
    """L7：新存 600k 迭代；旧 310k 文件可解密且解锁后自动升级重存。"""

    def setUp(self):
        import keystore

        self.ks = keystore
        self._tmp = tempfile.TemporaryDirectory(prefix="ks_", dir=_TEST_TMP_DIR)
        self._orig_file = keystore.KEY_FILE
        keystore.KEY_FILE = Path(self._tmp.name) / "keys.enc"

    def tearDown(self):
        self.ks.KEY_FILE = self._orig_file
        self._tmp.cleanup()

    def test_new_save_uses_600k(self):
        self.assertTrue(self.ks.save_key("sk-secret", "pw"))
        blob = json.loads(self.ks.KEY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(blob["iter"], 600_000)
        self.assertEqual(self.ks.load_key("pw"), "sk-secret")
        self.assertIsNone(self.ks.load_key("wrong"))

    def test_legacy_310k_upgraded_on_unlock(self):
        import base64
        import secrets as _secrets

        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

        salt = _secrets.token_bytes(16)
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32,
                         salt=salt, iterations=310_000)
        key = kdf.derive(b"pw")
        iv = _secrets.token_bytes(12)
        enc = Cipher(algorithms.AES(key), modes.GCM(iv)).encryptor()
        ct = enc.update(b"sk-legacy") + enc.finalize()
        b64 = lambda b: base64.b64encode(b).decode("ascii")
        self.ks.KEY_FILE.write_text(json.dumps({
            "v": 1, "salt": b64(salt), "iv": b64(iv),
            "tag": b64(enc.tag), "ct": b64(ct),
        }), encoding="utf-8")
        self.assertEqual(self.ks.load_key("pw"), "sk-legacy")
        blob = json.loads(self.ks.KEY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(blob["iter"], 600_000)
        self.assertEqual(self.ks.load_key("pw"), "sk-legacy")


class TestPinnedEgress(unittest.TestCase):
    """L2：出站解析+校验+连接收成一步，连接只落到已校验 IP。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="pinned_", dir=_TEST_TMP_DIR)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / "pinned_test.db"
        db.DB_PATH = config.DB_PATH
        db.init_db()

        from http.server import BaseHTTPRequestHandler

        class Echo(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.dumps({"echo": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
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

    def test_ip_literal_pinned_to_itself(self):
        import ai_client

        self.assertEqual(
            ai_client._resolve_pinned_ips("http://127.0.0.1:9/x"), ["127.0.0.1"])

    def test_post_json_over_hostname_pinned(self):
        import ai_client

        # 经 localhost 主机名走 getaddrinfo 钉 IP 路径，端到端可用
        data = ai_client._post_json(
            f"http://localhost:{self.port}/v1/chat/completions",
            b"{}", {"Content-Type": "application/json"}, timeout=10)
        self.assertEqual(data, {"echo": True})


def _make_text_pdf(path: Path, text: str) -> None:
    """生成一个带文本层的最小合法 PDF（供 pdfminer 提取）。"""
    stream = f"BT /F1 24 Tf 100 700 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    for i, body in enumerate(objs, 1):
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    out += b"trailer << /Root 1 0 R >>\n%%EOF"
    path.write_bytes(bytes(out))


class TestPdfFirstClass(unittest.TestCase):
    """P1-1：PDF 成为资料导入一等入口（文本层提取 + 扫描版 OCR 降级链）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pdf_", dir=_TEST_TMP_DIR)
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_picker_accepts_pdf(self):
        html = (Path(__file__).resolve().parent.parent / "static" / "index.html"
                ).read_text(encoding="utf-8")
        self.assertIn('id="matFile" accept=".md,.txt,.pdf"', html)

    @unittest.skipUnless(importlib.util.find_spec("pdfminer"),
                         "pdfminer 未安装，跳过")
    def test_text_layer_pdf_extracted(self):
        import rag

        pdf = self.dir / "book.pdf"
        _make_text_pdf(pdf, "HelloLearnOS")
        pages = rag._extract_pdf(pdf)
        self.assertTrue(any("HelloLearnOS" in p for p in pages))

    def test_scanned_pdf_falls_back_to_ocr_chain(self):
        import types

        import ocr
        import rag

        pdf = self.dir / "scan.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        fake_mod = types.ModuleType("pdfminer.high_level")
        fake_mod.extract_text = lambda p: ""  # type: ignore[attr-defined]
        saved = {k: sys.modules.get(k) for k in ("pdfminer", "pdfminer.high_level")}
        sys.modules["pdfminer"] = types.ModuleType("pdfminer")
        sys.modules["pdfminer.high_level"] = fake_mod
        orig_extract = ocr.extract_pdf
        ocr.extract_pdf = lambda fp: {  # type: ignore[assignment]
            "pages": [{"page": 1, "text": "扫描识别文本", "confidence": 0.9}],
            "engine": "paddleocr", "source": "fake"}
        try:
            pages = rag._extract_pdf(pdf)
        finally:
            ocr.extract_pdf = orig_extract
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        self.assertEqual(pages, ["扫描识别文本"])


class TestRetentionSimulation(unittest.TestCase):
    """P1-2：保持率↔工作量事前模拟（核查既有 optimal_retention 并固化）：
    保持率越高，每日复习量与预计分钟数单调不减。"""

    def test_minutes_monotonic_in_retention(self):
        result = fsrs_bridge.optimal_retention([10.0] * 30, 120)
        points = result["points"]
        self.assertGreaterEqual(len(points), 4)
        minutes = [p["minutes"] for p in points]
        self.assertEqual(minutes, sorted(minutes))
        self.assertGreater(minutes[-1], minutes[0])
        self.assertIn(result["recommended"], [p["retention"] for p in points])


class TestStdlibOptimizer(unittest.TestCase):
    """P1-4：纯标准库 FSRS 参数拟合——合成历史下损失下降且可落盘。"""

    def _synthetic_reviews(self):
        import random
        from datetime import datetime, timedelta, timezone

        rng = random.Random(20261208)
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        reviews = []
        for card_id in range(1, 25):
            day = 0.0
            for gap in (0.0, 1.0, 3.0, 7.0, 16.0, 35.0):
                day += gap
                p_forget = min(0.85, gap / 45.0)
                if gap == 0.0:
                    rating = 3
                elif rng.random() < p_forget:
                    rating = 1
                else:
                    rating = rng.choice((2, 3, 3, 4))
                reviews.append((card_id, rating,
                                (base + timedelta(days=day)).isoformat()))
        return reviews

    def test_fit_reduces_log_loss(self):
        ok, payload = fsrs_bridge._optimize_parameters_stdlib(
            self._synthetic_reviews())
        self.assertTrue(ok, payload)
        self.assertLess(payload["loss_after"], payload["loss_before"])
        self.assertEqual(len(payload["parameters"]), 21)

    def test_train_parameters_stdlib_end_to_end(self):
        import fsrs_bridge as fb

        tmp = tempfile.TemporaryDirectory(prefix="train_", dir=_TEST_TMP_DIR)
        orig_file, orig_cache = fb._PARAM_FILE, fb._PARAM_CACHE
        fb._PARAM_FILE = Path(tmp.name) / "fsrs_params.json"
        fb._PARAM_CACHE = None
        try:
            ok, payload = fb.train_parameters(self._synthetic_reviews())
            self.assertTrue(ok, payload)
            self.assertEqual(payload["engine"], "stdlib")
            self.assertTrue(fb._PARAM_FILE.is_file())
            loaded = fb._load_params()
            self.assertIsNotNone(loaded)
        finally:
            fb._PARAM_FILE, fb._PARAM_CACHE = orig_file, orig_cache
            tmp.cleanup()


def _make_apkg(path: Path) -> None:
    """构造最小 .apkg：2 张 Basic 笔记（含 HTML）+ 1 张 Cloze 笔记。"""
    import sqlite3 as _sq
    import zipfile as _zf

    db_path = path.parent / "collection.anki21"
    conn = _sq.connect(db_path)
    models = {
        "1600": {"name": "Basic", "flds": [{"name": "Front"}, {"name": "Back"}]},
        "1700": {"name": "Cloze", "flds": [{"name": "Text"}]},
    }
    conn.execute("CREATE TABLE col (id INTEGER PRIMARY KEY, crt INTEGER, "
                 "mod INTEGER, scm INTEGER, ver INTEGER, dty INTEGER, "
                 "usn INTEGER, ls INTEGER, conf TEXT, models TEXT, "
                 "decks TEXT, dconf TEXT, tags TEXT)")
    conn.execute("INSERT INTO col VALUES (1,0,0,0,11,0,0,0,'{}',?, '{}','{}','{}')",
                 (json.dumps(models),))
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, guid TEXT, "
                 "mid INTEGER, mod INTEGER, usn INTEGER, tags TEXT, "
                 "flds TEXT, sfld TEXT, csum INTEGER, flags INTEGER, data TEXT)")
    sep = "\x1f"
    conn.executemany("INSERT INTO notes VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
        (11, "g1", 1600, 0, 0, " geo ", f"法国的首都是哪里？{sep}巴黎<br>（欧洲）", "", 0, 0, ""),
        (12, "g2", 1600, 0, 0, "", f"光速约等于？{sep}3×10^8 m/s &amp; 真空中", "", 0, 0, ""),
        (13, "g3", 1700, 0, 0, "", "水的化学式是 {{c1::H2O}}", "", 0, 0, ""),
    ])
    conn.commit()
    conn.close()
    with _zf.ZipFile(path, "w") as zf:
        zf.write(db_path, "collection.anki21")
    db_path.unlink()


class TestAnkiImport(unittest.TestCase):
    """P1-3：.apkg 基础导入——Basic 转卡片、Cloze 跳过、重复不重导。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="anki_", dir=_TEST_TMP_DIR)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / "anki_test.db"
        db.DB_PATH = config.DB_PATH
        db.init_db()
        cls.apkg = Path(cls._tmp.name) / "deck.apkg"
        _make_apkg(cls.apkg)

    @classmethod
    def tearDownClass(cls):
        db.close_all_connections()
        cls._tmp.cleanup()
        db.DB_PATH = cls._orig_db
        config.DB_PATH = cls._orig_db

    def test_import_basic_notes(self):
        import anki_import

        data = self.apkg.read_bytes()
        stats = anki_import.import_apkg(data, "physics")
        # 2 张 Basic + 1 张 Cloze 展开（P3-1 后 Cloze 不再跳过）
        self.assertEqual(stats["imported"], 3)
        self.assertEqual(stats["skipped"]["cloze"], 0)
        with db.db() as conn:
            cues = {r["cue"]: r["answer"] for r in conn.execute(
                "SELECT cue, answer FROM cards WHERE source = 'anki'")}
        self.assertEqual(cues["法国的首都是哪里？"], "巴黎\n（欧洲）")
        self.assertIn("3×10^8 m/s & 真空中", cues["光速约等于？"])
        self.assertEqual(cues["水的化学式是 ______"], "H2O")
        # 再次导入：全部判重复
        stats2 = anki_import.import_apkg(data, "physics")
        self.assertEqual(stats2["imported"], 0)
        self.assertEqual(stats2["duplicates"], 3)


class TestClozeSyntax(unittest.TestCase):
    """P3-1：{{cN::答案(::提示)?}} 语法解析与展开落库。"""

    def test_parse_multi_blank_and_hint(self):
        import cards

        items = cards.parse_cloze(
            "光合作用在{{c1::叶绿体}}中进行，产物有{{c2::氧气::气体}}。")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["answer"], "叶绿体")
        self.assertIn("______", items[0]["cue"])
        self.assertIn("氧气", items[0]["cue"])  # 其他编号显示内容
        self.assertEqual(items[1]["answer"], "氧气")
        self.assertIn("（气体）", items[1]["cue"])  # 提示附注

    def test_parse_no_cloze_returns_empty(self):
        import cards

        self.assertEqual(cards.parse_cloze("普通文本没有挖空"), [])


class TestBackupMerge(unittest.TestCase):
    """P2-1：增量合并——新行插入、同主键新者胜、旧者保留、坏校验和拒绝。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="merge_", dir=_TEST_TMP_DIR)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / "merge_test.db"
        db.DB_PATH = config.DB_PATH
        db.init_db()
        with db.db() as conn:
            conn.execute(
                "INSERT INTO subjects(id, title, builtin, created_at) "
                "VALUES ('chem', '旧标题', 0, '2026-01-01T00:00:00')")

    @classmethod
    def tearDownClass(cls):
        db.close_all_connections()
        cls._tmp.cleanup()
        db.DB_PATH = cls._orig_db
        config.DB_PATH = cls._orig_db

    def _payload(self, tables, sha=False):
        payload = {"version": 1, "tables": tables}
        if sha:
            import hashlib
            payload["sha256"] = hashlib.sha256(json.dumps(
                tables, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
        return json.dumps(payload)

    def test_merge_insert_and_newer_wins(self):
        import backup

        raw = self._payload({"subjects": [
            {"id": "chem", "title": "新标题", "builtin": 0,
             "created_at": "2026-06-01T00:00:00"},
            {"id": "geo", "title": "地理", "builtin": 0,
             "created_at": "2026-06-01T00:00:00"},
        ]})
        result = backup.merge_backup(raw)
        self.assertEqual(result["merged"]["subjects"]["inserted"], 1)
        self.assertEqual(result["merged"]["subjects"]["updated"], 1)
        with db.db() as conn:
            title = conn.execute(
                "SELECT title FROM subjects WHERE id = 'chem'").fetchone()[0]
        self.assertEqual(title, "新标题")
        # 旧时间戳再合并：保留现行（kept），不回退
        raw_old = self._payload({"subjects": [
            {"id": "chem", "title": "更旧标题", "builtin": 0,
             "created_at": "2025-01-01T00:00:00"},
        ]})
        result2 = backup.merge_backup(raw_old)
        self.assertEqual(result2["merged"]["subjects"]["kept"], 1)
        with db.db() as conn:
            title = conn.execute(
                "SELECT title FROM subjects WHERE id = 'chem'").fetchone()[0]
        self.assertEqual(title, "新标题")

    def test_merge_rejects_bad_sha(self):
        import backup

        raw = self._payload({"subjects": []}, sha=True)
        tampered = raw.replace('"subjects": []', '"subjects": [{"id": "x"}]')
        with self.assertRaises(ValueError):
            backup.merge_backup(tampered)


if __name__ == "__main__":
    unittest.main()
