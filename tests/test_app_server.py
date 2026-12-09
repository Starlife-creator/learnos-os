"""R2-12：app._BoundedThreadingHTTPServer 信号量释放路径守卫。

信号量若在某条异常路径漏 release，服务累计 32 次异常后「假死」
（新连接永不被处理），而该段代码此前零覆盖。本文件以假 request
驱动三条路径：正常完成、线程内异常、process_request 本身抛错——
每条路径结束后信号量必须回到满额。
"""
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as app_module

_MAX = app_module._BoundedThreadingHTTPServer._MAX_CONCURRENT


class _SilentHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D102
        pass


def _slots(srv) -> int:
    return srv._slots._value  # noqa: SLF001 - 测试需要直视信号量余量


class TestBoundedServerSemaphore(unittest.TestCase):
    def setUp(self):
        self.srv = app_module._BoundedThreadingHTTPServer(("127.0.0.1", 0), _SilentHandler)

    def tearDown(self):
        self.srv.server_close()

    def test_normal_request_releases_slot(self):
        with mock.patch.object(ThreadingHTTPServer, "process_request_thread", lambda *a: None):
            self.srv.process_request(object(), ("127.0.0.1", 40001))
            deadline = time.time() + 5
            while _slots(self.srv) != _MAX and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual(_slots(self.srv), _MAX)

    def test_thread_exception_still_releases_slot(self):
        def boom(*_a):
            raise RuntimeError("handler exploded")

        self.assertTrue(self.srv._slots.acquire(blocking=False))
        with mock.patch.object(ThreadingHTTPServer, "process_request_thread", boom):
            with self.assertRaises(RuntimeError):
                self.srv.process_request_thread(object(), ("127.0.0.1", 40002))
        self.assertEqual(_slots(self.srv), _MAX)

    def test_process_request_failure_releases_slot(self):
        def boom(*_a):
            raise RuntimeError("cannot spawn thread")

        with mock.patch.object(ThreadingHTTPServer, "process_request", boom):
            with self.assertRaises(RuntimeError):
                self.srv.process_request(object(), ("127.0.0.1", 40003))
        self.assertEqual(_slots(self.srv), _MAX)

    def test_slots_are_bounded(self):
        acquired = 0
        while self.srv._slots.acquire(blocking=False):
            acquired += 1
        try:
            self.assertEqual(acquired, _MAX)
        finally:
            for _ in range(acquired):
                self.srv._slots.release()


if __name__ == "__main__":
    unittest.main()
