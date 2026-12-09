"""R2 深化②：schema 快照回归网（为 db._migrate 拆分保驾）。

把「空库 init_db 后的完整 schema」与「删一行版本记录后重跑迁移的
升级路径」都钉成规范化转储哈希：迁移代码无论怎么拆分/重组，最终
产物必须逐字一致，否则测试变红。基线哈希在拆分前生成、拆分后复验。
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db

_TMP = Path(__file__).resolve().parent / ".tmp"
_TMP.mkdir(exist_ok=True)

# 拆分前基线（空库全量 init 后的规范化 schema 转储 sha256）
BASELINE_SHA256 = "106974ea3ff0e2f95105b5c91de8121541093f975479830be7fe67f2ae1e44b2"  # v40（reviews.completed_at）后的基线


def _schema_dump() -> str:
    with db.db() as conn:
        rows = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
    items = [{"type": r[0], "name": r[1], "tbl": r[2],
              "sql": " ".join((r[3] or "").split())} for r in rows]
    return json.dumps(items, sort_keys=True, ensure_ascii=False)


class TestSchemaSnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="schema_", dir=_TMP)
        cls._orig = config.DB_PATH
        config.DB_PATH = Path(cls._tmp.name) / "schema_test.db"
        db.DB_PATH = config.DB_PATH
        db.init_db()

    @classmethod
    def tearDownClass(cls):
        db.close_all_connections()
        db.DB_PATH = cls._orig
        config.DB_PATH = cls._orig
        cls._tmp.cleanup()

    def test_fresh_schema_matches_baseline(self):
        digest = hashlib.sha256(_schema_dump().encode("utf-8")).hexdigest()
        self.assertEqual(digest, BASELINE_SHA256,
                         "空库 schema 与基线不一致——迁移产物被改变")

    def test_reapply_last_migration_is_idempotent_in_schema(self):
        # 模拟停在 v37 的老库：删 v38+ 记录并去掉 trigram FTS，重跑 init
        with db.DB_LOCK, db.db() as conn:
            conn.execute("DELETE FROM schema_version WHERE version >= 38")
            conn.execute("DROP TABLE IF EXISTS rag_fts")
        db.init_db()
        digest = hashlib.sha256(_schema_dump().encode("utf-8")).hexdigest()
        self.assertEqual(digest, BASELINE_SHA256,
                         "v37→v38 升级路径的最终 schema 与空库不一致")


if __name__ == "__main__":
    unittest.main()
