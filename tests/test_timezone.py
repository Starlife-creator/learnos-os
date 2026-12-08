"""R2-8：业务日期统一入口守卫。

锚点：config.local_today() 按 LEARNOS_TZ 取日期，进程时区不得再影响
到期/连签/报告日期。守卫两层：local_today 确实按 config.TZ 计算；
源码扫描确保根目录模块不再绕过入口直接取本地日期。
"""
import os
import subprocess
import sys
import unittest
import zoneinfo
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config

ROOT = Path(__file__).resolve().parent.parent


class TestLocalToday(unittest.TestCase):
    def test_follows_config_tz(self):
        orig = config.TZ
        try:
            for name in ("Pacific/Kiritimati", "Pacific/Midway", "Asia/Shanghai"):
                zone = zoneinfo.ZoneInfo(name)
                config.TZ = zone
                self.assertEqual(config.local_today(), datetime.now(zone).date(),
                                 f"local_today 应按 {name} 计算")
        finally:
            config.TZ = orig

    def test_default_tz_is_shanghai(self):
        self.assertEqual(config.TZ_NAME, os.environ.get("LEARNOS_TZ", "Asia/Shanghai"))

    def test_env_override_in_subprocess(self):
        code = ("import config; print(config.TZ_NAME); "
                "import datetime; print(config.local_today() == "
                "datetime.datetime.now(config.TZ).date())")
        env = dict(os.environ, LEARNOS_TZ="Pacific/Kiritimati")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, env=env, cwd=ROOT, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.splitlines(), ["Pacific/Kiritimati", "True"])

    def test_no_module_bypasses_local_today(self):
        import re

        pat = re.compile(r"(?<![\w])date\.today\(\)")  # app.py 的 _date.today() 是启动校验，不算绕过
        offenders = []
        for py in ROOT.glob("*.py"):
            if pat.search(py.read_text(encoding="utf-8")):
                offenders.append(py.name)
        self.assertEqual(offenders, [], "这些模块仍在直接取进程本地日期")


if __name__ == "__main__":
    unittest.main()
