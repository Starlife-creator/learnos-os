"""R2-16：日志级别可配置 + 格式含线程/完整日期（子进程隔离全局状态）。"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_CODE = (
    "import logging, config;"
    "config.setup_logging();"
    "print(config.LOG.level);"
    "print(config.LOG.handlers[0].formatter.datefmt);"
    "rec = logging.LogRecord('learnos', logging.INFO, 'x.py', 1, 'hi', (), None);"
    "print(config.LOG.handlers[0].formatter.format(rec))"
)


def _run(env_extra):
    env = dict(os.environ, **env_extra)
    out = subprocess.run([sys.executable, "-c", _CODE], capture_output=True,
                         text=True, env=env, cwd=ROOT, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.splitlines()


class TestLoggingConfig(unittest.TestCase):
    def test_default_level_info(self):
        lines = _run({})
        self.assertEqual(int(lines[0]), 20)  # logging.INFO
        self.assertEqual(lines[1], "%Y-%m-%d %H:%M:%S")
        self.assertIn("MainThread", lines[2])

    def test_env_level_debug(self):
        lines = _run({"LEARNOS_LOG_LEVEL": "DEBUG"})
        self.assertEqual(int(lines[0]), 10)  # logging.DEBUG

    def test_invalid_level_falls_back(self):
        lines = _run({"LEARNOS_LOG_LEVEL": "LOUD"})
        self.assertEqual(int(lines[0]), 20)


if __name__ == "__main__":
    unittest.main()
