"""R2-9：路径越界校验三实现收敛后的等价性守卫。

rag._safe_relative / learn.safe_relative / handler 的 _media_file 此前
是三份细节分叉的实现，现统一委托 config.safe_join。本文件用同一组
输入钉住三个入口的等价行为：工作区内放行、穿越拒绝、空拒绝。
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import learn
import rag
from handler_problems import ProblemsMixin

_TMP = Path(__file__).resolve().parent / ".tmp"
_TMP.mkdir(exist_ok=True)


class TestSafeJoinEquivalence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="paths_", dir=_TMP)
        cls.root = Path(cls._tmp.name)
        (cls.root / "media").mkdir()
        (cls.root / "media" / "pic.png").write_bytes(b"\x89PNG")
        (cls.root / "note.md").write_text("# hi", encoding="utf-8")
        cls._orig_app = config.APP_DIR
        cls._orig_media = config.MEDIA_DIR
        config.APP_DIR = cls.root
        config.MEDIA_DIR = cls.root / "media"

    @classmethod
    def tearDownClass(cls):
        config.APP_DIR = cls._orig_app
        config.MEDIA_DIR = cls._orig_media
        cls._tmp.cleanup()

    def test_workspace_relative_accepted_by_both(self):
        for fn in (rag._safe_relative, learn.safe_relative):
            fp = fn("note.md")
            self.assertIsNotNone(fp)
            self.assertEqual(fp, (self.root / "note.md").resolve())

    def test_escapes_rejected_by_both(self):
        outside = str((self.root.parent / "outside.md").resolve())
        for fn in (rag._safe_relative, learn.safe_relative):
            self.assertIsNone(fn("../outside.md"))
            self.assertIsNone(fn(outside))
            self.assertIsNone(fn(""))
            self.assertIsNone(fn("   "))

    def test_nested_inside_accepted(self):
        fp = rag._safe_relative("media/pic.png")
        self.assertEqual(fp, (self.root / "media" / "pic.png").resolve())

    def test_media_file_rules(self):
        mf = ProblemsMixin._media_file
        self.assertEqual(mf("media/pic.png"), (self.root / "media" / "pic.png").resolve())
        # 反斜杠归一化（Windows 风格分隔符）
        self.assertEqual(mf("media\\pic.png"), (self.root / "media" / "pic.png").resolve())
        # 无 media/ 前缀拒绝
        self.assertIsNone(mf("note.md"))
        # 前缀对但穿越出 media 目录拒绝
        self.assertIsNone(mf("media/../note.md"))
        # 文件不存在拒绝
        self.assertIsNone(mf("media/missing.png"))
        self.assertIsNone(mf(""))


if __name__ == "__main__":
    unittest.main()
