"""第三轮审计（R3）修复的回归测试。

覆盖：F2 completed_at 口径、F3 防重复完成、F4 学科删除级联、
F5 快照导入保真/范围、F6 卡片更新语义、F8 草稿卡不可评分、
F10 游戏化连续天数、F14 上传校验、F13 审计日志压平。
"""
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db

_TMP = Path(__file__).resolve().parent / ".tmp"
_TMP.mkdir(exist_ok=True)
NOW = date.today().isoformat() + "T09:00:00"


class R3Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="r3_", dir=_TMP)
        cls._orig = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / "r3.db"
        db.DB_PATH = config.DB_PATH
        db.init_db()

    @classmethod
    def tearDownClass(cls):
        db.close_all_connections()
        db.DB_PATH = cls._orig
        config.DB_PATH = cls._orig
        cls._tmp.cleanup()

    def setUp(self):
        with db.DB_LOCK, db.db() as conn:
            for t in ("reviews", "hints", "problems", "cards", "materials",
                      "mastery_events", "gamification"):
                conn.execute("DELETE FROM " + t)
            conn.execute("DELETE FROM subjects WHERE builtin = 0")

    def _problem(self, subject="physics", title="题"):
        with db.DB_LOCK, db.db() as conn:
            cur = conn.execute(
                "INSERT INTO problems(subject, title, content, created_at, updated_at) "
                "VALUES (?, ?, 'c', ?, ?)", (subject, title, NOW, NOW))
            return int(cur.lastrowid)

    def _review(self, pid, created="2020-01-01T00:00:00", due="2020-01-02"):
        with db.DB_LOCK, db.db() as conn:
            cur = conn.execute(
                "INSERT INTO reviews(problem_id, due_date, interval_days, created_at) "
                "VALUES (?, ?, 1, ?)", (pid, due, created))
            return int(cur.lastrowid)


class TestCompletedAt(R3Base):
    def test_completing_today_counts_in_today_summary(self):
        import review_session
        pid = self._problem()
        rid = self._review(pid)  # created_at 在 2020 年
        review_session.complete(rid, 3, "physics")
        summary = review_session.today_summary("physics")
        self.assertEqual(summary["done"], 1)

    def test_completed_at_written(self):
        import review_session
        pid = self._problem()
        rid = self._review(pid)
        review_session.complete(rid, 4, "physics")
        with db.DB_LOCK, db.db() as conn:
            r = conn.execute(
                "SELECT completed, completed_at FROM reviews WHERE id = ?", (rid,)).fetchone()
        self.assertEqual(r["completed"], 1)
        self.assertTrue(r["completed_at"])
        self.assertTrue(r["completed_at"].startswith(date.today().isoformat()))

    def test_backfill_from_successor(self):
        # 模拟 v40 之前的历史数据：已完成行 + 后继行，回填逻辑即迁移 SQL
        pid = self._problem()
        rid = self._review(pid, created="2024-03-01T08:00:00")
        nxt = self._review(pid, created="2024-03-05T08:00:00")
        with db.DB_LOCK, db.db() as conn:
            conn.execute("UPDATE reviews SET completed = 1 WHERE id = ?", (rid,))
            conn.execute("""
                UPDATE reviews SET completed_at = (
                    SELECT MIN(n.created_at) FROM reviews n
                    WHERE n.problem_id = reviews.problem_id AND n.id > reviews.id)
                WHERE completed = 1""")
            r = conn.execute("SELECT completed_at FROM reviews WHERE id = ?", (rid,)).fetchone()
            n = conn.execute("SELECT completed_at FROM reviews WHERE id = ?", (nxt,)).fetchone()
        self.assertEqual(r["completed_at"], "2024-03-05T08:00:00")
        self.assertIsNone(n["completed_at"])

    def test_review_log_view_uses_completed_at(self):
        pid = self._problem()
        rid = self._review(pid, created="2024-03-01T08:00:00")
        with db.DB_LOCK, db.db() as conn:
            conn.execute(
                "UPDATE reviews SET completed = 1, result = '3', "
                "completed_at = '2024-03-05T08:00:00' WHERE id = ?", (rid,))
            r = conn.execute(
                "SELECT created_at FROM review_log WHERE item_type='problem' AND item_id = ?",
                (pid,)).fetchone()
        self.assertEqual(r["created_at"], "2024-03-05T08:00:00")


class TestDoubleComplete(R3Base):
    def test_second_complete_rejected(self):
        import review_session
        pid = self._problem()
        rid = self._review(pid)
        review_session.complete(rid, 3, "physics")
        with self.assertRaises(review_session.ReviewError) as ctx:
            review_session.complete(rid, 3, "physics")
        self.assertEqual(ctx.exception.status, 409)
        with db.DB_LOCK, db.db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) AS c FROM reviews WHERE problem_id = ?", (pid,)).fetchone()["c"]
        self.assertEqual(n, 2)  # 原行 + 唯一后继


class TestSubjectDeleteCascade(R3Base):
    def test_full_delete_clears_cards_materials_reviews_hints(self):
        import subjects
        subjects.add("biox", "生物X")
        pid = self._problem(subject="biox")
        self._review(pid)
        with db.DB_LOCK, db.db() as conn:
            conn.execute("INSERT INTO hints(problem_id, level, content, created_at) VALUES (?, 1, 'h', ?)", (pid, NOW))
            conn.execute("INSERT INTO cards(subject, cue, answer, created_at) VALUES ('biox', 'f', 'b', ?)", (NOW,))
            conn.execute(
                "INSERT INTO materials(subject, title, path, fmt, created_at, updated_at) "
                "VALUES ('biox', 'm', 'uploads/x.md', 'md', ?, ?)", (NOW, NOW))
            conn.execute(
                "INSERT INTO mastery_events(subject, concept_id, created_at) VALUES ('biox', 1, ?)", (NOW,))
        subjects.delete("biox")
        with db.DB_LOCK, db.db() as conn:
            for sql in ("SELECT COUNT(*) c FROM cards WHERE subject='biox'",
                        "SELECT COUNT(*) c FROM materials WHERE subject='biox'",
                        "SELECT COUNT(*) c FROM mastery_events WHERE subject='biox'",
                        f"SELECT COUNT(*) c FROM reviews WHERE problem_id={pid}",
                        f"SELECT COUNT(*) c FROM hints WHERE problem_id={pid}"):
                self.assertEqual(conn.execute(sql).fetchone()["c"], 0, sql)


class TestImportData(R3Base):
    def test_subject_preserved_and_other_subjects_untouched(self):
        import problems as problems_mod
        keep = self._problem(subject="chemistry", title="保留")
        snap = {"problems": [{"id": 900, "title": "导入题", "content": "x",
                              "subject": "biology", "topic": "细胞",
                              "stability": 7.5, "starred": 1}],
                "reviews": [], "hints": []}
        got = problems_mod.import_data(snap)
        self.assertEqual(got["imported"], 1)
        with db.DB_LOCK, db.db() as conn:
            r = conn.execute("SELECT subject, stability, starred FROM problems WHERE id = 900").fetchone()
            k = conn.execute("SELECT COUNT(*) c FROM problems WHERE id = ?", (keep,)).fetchone()["c"]
        self.assertEqual((r["subject"], r["stability"], r["starred"]), ("biology", 7.5, 1))
        self.assertEqual(k, 1)

    def test_imported_count_excludes_skipped(self):
        import problems as problems_mod
        snap = {"problems": [{"title": "", "content": "x"},
                             {"id": 901, "title": "ok", "content": "y"}],
                "reviews": [], "hints": []}
        self.assertEqual(problems_mod.import_data(snap)["imported"], 1)

    def test_duplicate_id_is_400_not_500(self):
        import problems as problems_mod
        snap = {"problems": [{"id": 902, "title": "a", "content": "x"},
                             {"id": 902, "title": "b", "content": "y"}],
                "reviews": [], "hints": []}
        with self.assertRaises(problems_mod.ProblemsError) as ctx:
            problems_mod.import_data(snap)
        self.assertEqual(ctx.exception.status, 400)


class TestCards(R3Base):
    def test_update_missing_card_raises(self):
        import cards
        with self.assertRaises(ValueError):
            cards.create_card(424242, "physics", 0, "cue", "ans")

    def test_edit_active_card_keeps_due_date(self):
        import cards
        cid = cards.create_card(None, "physics", 0, "原始正面", "答案")
        with db.DB_LOCK, db.db() as conn:
            conn.execute("UPDATE cards SET due_date = '2030-01-01' WHERE id = ?", (cid,))
        cards.create_card(cid, "physics", 0, "改过的正面", "答案")
        with db.DB_LOCK, db.db() as conn:
            r = conn.execute("SELECT due_date FROM cards WHERE id = ?", (cid,)).fetchone()
        self.assertEqual(r["due_date"], "2030-01-01")

    def test_draft_card_not_reviewable(self):
        import cards
        cid = cards.create_card(None, "physics", 0, "草稿正面", "答案", status="draft")
        with self.assertRaises(ValueError):
            cards.review_card(cid, 3)


class TestGamificationStreak(R3Base):
    def test_streak_counts_from_yesterday_when_today_empty(self):
        import gamification
        yday = (date.today() - timedelta(days=1)).isoformat()
        dby = (date.today() - timedelta(days=2)).isoformat()
        with db.DB_LOCK, db.db() as conn:
            conn.execute("INSERT INTO gamification(date, reviews, xp) VALUES (?, 3, 9)", (yday,))
            conn.execute("INSERT INTO gamification(date, reviews, xp) VALUES (?, 2, 6)", (dby,))
        self.assertEqual(gamification.state()["streak"], 2)


class TestUploadAndAudit(R3Base):
    def test_empty_upload_rejected(self):
        import io
        import material
        with self.assertRaises(ValueError):
            material.save_upload("a.md", io.BytesIO(b""), 0)

    def test_dotted_name_allowed(self):
        import io
        import time
        import material
        name = f"a..b{int(time.time() * 1000)}.md"
        rel = material.save_upload(name, io.BytesIO(b"hi"), 2)
        self.assertTrue(rel.endswith(name))
        (config.APP_DIR / rel).unlink(missing_ok=True)

    def test_audit_flattens_newlines(self):
        import auth
        lines = []
        orig = auth._AUDIT_PATH
        tmpf = Path(self._tmp.name) / "audit.log"
        auth._AUDIT_PATH = tmpf
        try:
            auth.audit("act\nfake|line", detail="d1\nd2|x")
        finally:
            auth._AUDIT_PATH = orig
        lines = tmpf.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertNotIn("fake|line", lines[0])


if __name__ == "__main__":
    unittest.main()
