"""B5 一键备份/还原测试。"""
import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db
import backup
from handler import Handler

_TMP = Path(__file__).resolve().parent / ".tmp"
_TMP.mkdir(exist_ok=True)


class TestBackup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory(prefix="backup_", dir=_TMP)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls.temp_dir.name) / "backup_test.db"
        db.DB_PATH = config.DB_PATH
        cls._orig_app = config.APP_DIR
        config.APP_DIR = Path(cls.temp_dir.name) / "app"
        config.APP_DIR.mkdir(parents=True, exist_ok=True)
        backup.APP_DIR = config.APP_DIR
        db.init_db()
        with db.db() as conn:
            from db import now
            conn.execute(
                "INSERT INTO problems(title, course, topic, content, mastery, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("备份题", "光学", "光的折射", "内容", 3, now(), now()),
            )
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        db.close_all_connections()  # 释放备份库句柄，否则 Windows cleanup 被文件锁挡住
        db.DB_PATH = cls._orig_db
        config.DB_PATH = cls._orig_db
        config.APP_DIR = cls._orig_app
        cls.temp_dir.cleanup()

    def request(self, path, method="GET", payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "X-Requested-With": "LearnOS"},
        )
        with urllib.request.urlopen(req, timeout=8) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def _challenge_token(self):
        """R1：经真实 HTTP 向 /api/export/challenge 取一次性令牌（同源 CSRF 已带）。"""
        status, r = self.request("/api/export/challenge", method="POST")
        assert status == 200, f"challenge 签发失败: {status}"
        return r["token"]

    def test_export_contains_all_tables(self):
        status, r = self.request(f"/api/export/backup?token={self._challenge_token()}")
        self.assertEqual(status, 200)
        self.assertIn("problems", r["tables"])
        self.assertIn("exam_papers", r["tables"])
        self.assertIn("settings", r["tables"])
        self.assertEqual(len(r["tables"]["problems"]), 1)
        self.assertEqual(r["tables"]["problems"][0]["title"], "备份题")

    def test_restore_roundtrip(self):
        # 再增一条，导出
        with db.db() as conn:
            from db import now
            conn.execute(
                "INSERT INTO problems(title, course, topic, content, mastery, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("第二条", "力学", "动能定理", "内容", 2, now(), now()),
            )
        status, r = self.request(f"/api/export/backup?token={self._challenge_token()}")
        raw = json.dumps(r)

        # 清空库再还原
        backup.restore_backup(raw)
        with db.db() as conn:
            count = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]
            titles = [x[0] for x in conn.execute("SELECT title FROM problems ORDER BY id")]
        self.assertEqual(count, 2)
        self.assertEqual(titles, ["备份题", "第二条"])
        # 工作区内生成 .bak
        baks = list(Path(self.temp_dir.name).glob("*.bak"))
        self.assertEqual(len(baks), 1)
        self.assertIn("restore", baks[0].name)

    def test_restore_invalid(self):
        with self.assertRaises(ValueError):
            backup.restore_backup("not json")
        with self.assertRaises(ValueError):
            backup.restore_backup(json.dumps({"version": 99}))

    def _baks(self):
        return set(Path(self.temp_dir.name).glob("*.bak"))

    def _cleanup_new_baks(self, before):
        # 本类多个用例共用同一临时库目录；恢复会留下 .bak，计数型断言
        # （roundtrip 恰好 1 份）靠同秒同名覆盖才成立——新增用例恢复后
        # 必须清掉自己产生的 .bak，避免把时序脆弱性放大成假失败。
        for b in self._baks() - before:
            b.unlink(missing_ok=True)

    def test_restore_preserves_autoincrement_sequence(self):
        """R2-14：删行后导出→恢复，新插入不得复用已删行的 id。"""
        from db import now

        _baks_before = self._baks()

        with db.db() as conn:
            cur = conn.execute(
                "INSERT INTO problems(title, course, topic, content, mastery, created_at, updated_at) "
                "VALUES ('序列题', '力学', '动量', '内容', 1, ?, ?)", (now(), now()))
            first_id = int(cur.lastrowid)
            conn.execute("DELETE FROM problems WHERE id = ?", (first_id,))
        payload = backup.export_backup()
        self.assertGreaterEqual(payload["sequences"].get("problems", 0), first_id)
        backup.restore_backup(json.dumps(payload))
        with db.db() as conn:
            cur = conn.execute(
                "INSERT INTO problems(title, course, topic, content, mastery, created_at, updated_at) "
                "VALUES ('序列题二', '力学', '动量', '内容', 1, ?, ?)", (now(), now()))
            second_id = int(cur.lastrowid)
        self.assertGreater(second_id, first_id, "恢复后新行复用了已删行 id")
        with db.db() as conn:  # 清理本用例留下的行，避免污染同类后续用例
            conn.execute("DELETE FROM problems WHERE id = ?", (second_id,))
        self._cleanup_new_baks(_baks_before)

    def test_restore_reports_absent_tables(self):
        """R2-14：备份缺整表时结果须明示 tables_absent，不再与空表混淆。"""
        _baks_before = self._baks()
        payload = backup.export_backup()
        payload["tables"].pop("settings", None)
        payload.pop("sha256", None)  # 改动 tables 后校验和失效，走旧格式路径
        result = backup.restore_backup(json.dumps(payload))
        self.assertIn("settings", result["tables_absent"])
        self._cleanup_new_baks(_baks_before)

    def test_merge_rejects_bad_payloads(self):
        """R2-13：merge 与 restore 共用的 _parse_payload 拒绝分支。"""
        with self.assertRaises(ValueError):
            backup.merge_backup("not json")
        with self.assertRaises(ValueError):
            backup.merge_backup(json.dumps({"version": 99, "tables": {}}))
        with self.assertRaises(ValueError):
            backup.merge_backup(json.dumps({"version": 1}))
        tampered = backup.export_backup()
        tampered["tables"]["problems"] = [{"id": 999999, "title": "篡改"}]
        with self.assertRaises(ValueError):
            backup.merge_backup(json.dumps(tampered))

    def test_restore_reenables_foreign_keys(self):
        """B1 回归：还原后同线程连接的 FK 必须恢复为 ON（事务内 PRAGMA 是静默 no-op）。"""
        status, r = self.request(f"/api/export/backup?token={self._challenge_token()}")
        raw = json.dumps(r)
        backup.restore_backup(raw)
        try:
            with db.db() as conn:
                fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            self.assertEqual(fk, 1, "还原完成后当前线程连接的外键约束必须为 ON")
        finally:
            # 清理本次还原生成的 .bak，避免影响 test_restore_roundtrip 的 .bak 计数断言
            for b in Path(self.temp_dir.name).glob("*.bak"):
                b.unlink(missing_ok=True)

    def test_auto_backup_idempotent_and_prune(self):
        """C7：自动备份每天一次幂等，且最多保留 7 份。"""
        from datetime import date as _date
        from config import APP_DIR
        backups_dir = APP_DIR / "backups"
        # 清掉当日已有备份，避免幂等跳过导致环境依赖失败
        for f in backups_dir.glob(f"auto_{_date.today().isoformat()}_*.db"):
            f.unlink()
        # 预置 8 个陈旧备份模拟累积
        backups_dir.mkdir(parents=True, exist_ok=True)
        for i in range(8):
            (backups_dir / f"auto_2026-01-{(i % 28) + 1:02d}_{i:06d}.db").write_bytes(b"x")
        first = backup.auto_backup_if_due()
        self.assertIsNotNone(first)
        self.assertTrue(first.exists())
        # 当日再调 → 幂等跳过
        self.assertIsNone(backup.auto_backup_if_due())
        # 陈旧备份被裁剪到 7 份以内
        remaining = list(backups_dir.glob("auto_*.db"))
        self.assertLessEqual(len(remaining), 7)
        for f in remaining:
            if f != first:
                f.unlink()
        first.unlink()


class TestBackupNewTablesRoundtrip(unittest.TestCase):
    """体检 P0-2 回归：v16+ 新增的 7 张业务表必须参与导出/还原往返。

    背景：BACKUP_TABLES 曾漏掉 subjects/bank_problems 等表，导致一键还原后
    学科注册、题库错题建档等数据清零。本测试向每张表插哨兵行，
    导出→清空→还原→逐表断言哨兵仍在。
    """

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory(prefix="backup_nt_", dir=_TMP)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls.temp_dir.name) / "nt.db"
        db.DB_PATH = config.DB_PATH
        cls._orig_app = config.APP_DIR
        config.APP_DIR = Path(cls.temp_dir.name) / "app"
        config.APP_DIR.mkdir(parents=True, exist_ok=True)
        backup.APP_DIR = config.APP_DIR
        db.init_db()
        from db import now
        ts = now()
        with db.db() as conn:
            conn.execute("INSERT INTO subjects(id, title, builtin, created_at) VALUES (?,?,?,?)",
                         ("chem2", "自建化学", 0, ts))
            conn.execute("INSERT INTO study_checkins(check_date, subject, minutes, note, created_at) "
                         "VALUES (?,?,?,?,?)", ("2026-08-18", "physics", 45, "哨兵打卡", ts))
            conn.execute("INSERT INTO bank_scores(qid, subject, score, comment, against, mode, needs_review, created_at) "
                         "VALUES (?,?,?,?,?,?,?,?)", ("q1", "physics", 80, "哨兵评分", "", "ai", 0, ts))
            conn.execute("INSERT INTO bank_attempts(qid, correct, attempted_at) VALUES (?,?,?)",
                         ("q1", 1, ts))
            conn.execute("INSERT INTO bank_problems(qid, problem_id, updated_at) VALUES (?,?,?)",
                         ("q1", 7, ts))
            conn.execute("INSERT INTO mastery_log(day, avg_mastery, count) VALUES (?,?,?)",
                         ("2026-08-18", 3.5, 12))
            conn.execute("INSERT INTO gamification(date, reviews, xp) VALUES (?,?,?)",
                         ("2026-08-18", 5, 250))

    @classmethod
    def tearDownClass(cls):
        db.close_all_connections()  # 释放 nt.db 句柄，否则 Windows cleanup 被文件锁挡住
        db.DB_PATH = cls._orig_db
        config.DB_PATH = cls._orig_db
        config.APP_DIR = cls._orig_app
        cls.temp_dir.cleanup()

    def test_new_tables_roundtrip(self):
        raw = json.dumps(backup.export_backup())
        backup.restore_backup(raw)
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT title FROM subjects WHERE id='chem2'").fetchone()[0], "自建化学")
            self.assertEqual(conn.execute("SELECT note FROM study_checkins").fetchone()[0], "哨兵打卡")
            self.assertEqual(conn.execute("SELECT score FROM bank_scores WHERE qid='q1'").fetchone()[0], 80)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM bank_attempts").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT problem_id FROM bank_problems WHERE qid='q1'").fetchone()[0], 7)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mastery_log").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT xp FROM gamification").fetchone()[0], 250)


class TestRestoreConcurrency(unittest.TestCase):
    """A1（P2）回归：并发还原必须被 DB_LOCK 串行化（swap+refill 全程持锁），
    不得出现 database is locked / 半替换状态，最终库完整等于单份备份。"""

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory(prefix="backup_conc_", dir=_TMP)
        cls._orig_db = config.DB_PATH
        config.DB_PATH = Path(cls.temp_dir.name) / "conc.db"
        db.DB_PATH = config.DB_PATH
        cls._orig_app = config.APP_DIR
        config.APP_DIR = Path(cls.temp_dir.name) / "app"
        config.APP_DIR.mkdir(parents=True, exist_ok=True)
        backup.APP_DIR = config.APP_DIR
        db.init_db()
        from db import now
        with db.db() as conn:
            for i in range(5):
                conn.execute(
                    "INSERT INTO problems(title, course, topic, content, mastery, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (f"并发题{i}", "力学", "动量", "内容", 1, now(), now()),
                )
        cls.payload = json.dumps(backup.export_backup())

    @classmethod
    def tearDownClass(cls):
        db.close_all_connections()  # 释放 conc.db 句柄，否则 Windows cleanup 被文件锁挡住
        db.DB_PATH = cls._orig_db
        config.DB_PATH = cls._orig_db
        config.APP_DIR = cls._orig_app
        cls.temp_dir.cleanup()

    def test_concurrent_restore_serialized(self):
        errors: list[Exception] = []
        barrier = threading.Barrier(4)

        def do_restore():
            try:
                barrier.wait(timeout=5)
                backup.restore_backup(self.payload)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=do_restore) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [], f"并发还原出现异常: {errors}")
        with db.db() as conn:
            count = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]
        self.assertEqual(count, 5)
        # 每次还原都会把旧库 rename 为 .bak —— 至少留下 1 份中间态备份
        self.assertGreaterEqual(len(list(Path(self.temp_dir.name).glob("*.bak"))), 1)


if __name__ == "__main__":
    unittest.main()