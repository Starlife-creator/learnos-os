"""LearnOS — 主入口。

启动本地 HTTP 服务器，提供个人学习辅助工具。
零第三方依赖，纯 Python 标准库实现。
"""
from __future__ import annotations

import os
import sys
import threading
from http.server import ThreadingHTTPServer

import auth
from config import HOST, PORT, LOG, ALLOW_LAN, API_TOKEN, setup_logging
from db import init_db
from handler import Handler


def _check_exposed_token() -> bool:
    """R2 启动守卫：暴露模式必须配置 LEARNOS_API_TOKEN，否则拒绝启动。

    返回 True=可继续启动；False=应退出（已输出错误日志）。
    抽成独立函数便于测试（不真正起服务器）。
    """
    if auth.is_exposed() and not API_TOKEN:
        LOG.error("=" * 60)
        LOG.error("安全拒绝启动：LearnOS 正监听 %s（非回环地址，对网络开放）。", HOST)
        LOG.error("暴露模式下所有写/删/还原操作必须携带 Authorization: Bearer <LEARNOS_API_TOKEN>。")
        LOG.error("请设置环境变量 LEARNOS_API_TOKEN=<强随机串> 后重新启动（可用 `python -c \"import secrets;print(secrets.token_hex(32))\"` 生成）。")
        LOG.error("=" * 60)
        return False
    if HOST not in ("127.0.0.1", "localhost", "::1") and not ALLOW_LAN:
        LOG.warning("=" * 60)
        LOG.warning("安全提示：LearnOS 正监听 %s（非回环地址）。", HOST)
        LOG.warning("写操作已启用 Bearer 令牌鉴权（LEARNOS_API_TOKEN）；若为无意暴露请改回 127.0.0.1。")
        LOG.warning("=" * 60)
    return True


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """带并发上限的 ThreadingHTTPServer（P1 加固）。

    默认实现每连接创建一线程且无上限：慢速 body / 慢速连接洪泛会让线程数
    无限增长直至进程资源耗尽。此处用信号量把并发处理线程限制在
    _MAX_CONCURRENT，超出的连接留在内核 accept 队列中等待（不新建线程），
    本地使用完全无感，暴露模式下显著抬高慢速攻击成本。
    """

    _MAX_CONCURRENT = 32

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(self._MAX_CONCURRENT)

    def process_request(self, request, client_address):  # noqa: D102
        self._slots.acquire()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):  # noqa: D102
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main() -> None:
    setup_logging()
    # R2-8：启动即明示业务时区与「今天」，与进程本地日期不一致时告警，
    # 避免到期日整体平移一天还无声无息。
    import config as _cfg
    from datetime import date as _date

    LOG.info("业务时区 %s，今日 %s", _cfg.TZ_NAME, _cfg.local_today().isoformat())
    if _cfg.local_today() != _date.today():
        LOG.warning("进程本地日期 %s 与业务时区日期不一致（已按业务时区计算）",
                    _date.today().isoformat())
    # R2（P1-1 根因）：暴露模式必须显式配置 LEARNOS_API_TOKEN，否则拒绝启动。
    # 绝不静默回退到无认证——「暴露但无 token」曾是可被任意网络客户端写库的头号漏洞。
    if not _check_exposed_token():
        sys.exit(1)
    try:
        init_db()
    except Exception as exc:
        # R2-16：数据库损坏时不再裸抛 traceback——明示文件位置与可用的
        # 恢复路径（自动备份在 init_db 之后才跑，救不了已损坏的库，
        # 只能指引用户用既有备份文件手动恢复）。
        from config import APP_DIR as _app_dir
        from db import DB_PATH as _db_path

        _bdir = _app_dir / "backups"
        _autos = sorted(_bdir.glob("auto_*.db")) if _bdir.is_dir() else []
        _hint = (f"最近自动备份 {_autos[-1].name} 位于 backups/ 目录，"
                 "可将其改名覆盖数据库文件后重启"
                 if _autos else "backups/ 下暂无自动备份，可用此前导出的备份文件恢复")
        LOG.error("数据库初始化失败（数据库可能损坏）: %s。数据库文件: %s。恢复指引: %s",
                  exc, _db_path, _hint)
        sys.exit(1)
    # C7：每日首次启动自动备份（幂等，失败不阻塞启动）
    try:
        from backup import auto_backup_if_due
        auto_backup_if_due()
    except Exception as exc:
        LOG.warning("自动备份失败（可忽略）: %s", exc)

    server = _BoundedThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}"
    LOG.info("LearnOS 已启动: %s", url)
    LOG.info("按 Ctrl+C 停止。")
    LOG.info("数据保存在 SQLite 数据库中。")

    if not os.environ.get("LEARNOS_NO_BROWSER"):
        # R2-17：webbrowser 顶层导入约 66 ms 且全程仅用此处一次，改懒加载
        def _open_browser() -> None:
            import webbrowser

            webbrowser.open(url)

        threading.Timer(0.8, _open_browser).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("正在停止...")
    except OSError as exc:
        addr_in_use = (
            exc.errno in (98, 10048)
            or "address already in use" in str(exc).lower()
            or "已在使用" in str(exc)
            or "已被使用" in str(exc)
        )
        if addr_in_use:
            LOG.error("端口 %d 已被占用，请更换端口: set LEARNOS_PORT=9000 && python app.py", PORT)
        else:
            LOG.error("服务器错误: %s", exc)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
