"""一键备份/还原（JSON 全量导出/导入，工作区内迁移）。

- 导出：全部业务表（不含密钥——settings.api_key 本就不落库），JSON 下载。
- 还原：先在工作区内把当前库改名为 .bak 时间戳备份，再重建空库并回填。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from datetime import date
from pathlib import Path
from typing import Any

from db import DB_LOCK, db, rows, now, close_all_connections
from config import APP_DIR, LOG, local_today

BACKUP_TABLES = [
    "concepts",
    "rag_docs",
    "exam_papers",
    "problems",
    "learner_profile",
    "settings",
    "hints",
    "reviews",
    "oral_sessions",
    "concept_links",
    "concept_progress",
    "rag_chunks",
    "exam_questions",
    # v18+ 增量业务表（体检 P0-2 补齐；缺任一张 → 还原后对应功能数据清零）
    "subjects",           # v18 学科注册表（自建学科依赖）
    "study_checkins",     # v21 学习小组打卡
    "bank_scores",        # v22 题库 AI 评分历史
    "bank_attempts",      # 题库作答记录
    "bank_problems",      # 多题型改造的题库错题建档
    "mastery_log",        # 掌握度日志（报告数据源）
    "gamification",       # 成就 / 积分
    "cards",              # v25 概念闪卡（主动回忆）
    "card_reviews",       # v25 闪卡评分日志
    "materials",          # v28 学习台教材注册表
    "annotations",        # v29 学习台批注/高亮
    # 架构守卫测试 test_backup_tables_cover_all_business_tables 发现遗漏的 2 张：
    "ai_telemetry",       # AI 调用遥测（丢失 = 用量趋势断层）
    "seed_versions",      # 种子版本账本（丢失危害最大：init_db 用**当前**种子文件
                          #   版本重建该表，随后回填旧版概念 → seed_ver 恒等于
                          #   recorded → needs_update 恒为 False → 旧图谱永不提示升级）
    # v33/v34 增量（B2 批 D3/D4）：
    "trash",              # D3 回收站快照（丢失 = 未恢复的误删不可找回）
    "mastery_events",     # D4 掌握度事件溯源（丢失 = 掌握度变化证据链断层）
    # 注：`ai_result_cache` **不**纳入备份。它由 ai_client.py 在首次读写时以
    # CREATE TABLE IF NOT EXISTS 惰性创建，既不属于 config.SCHEMA 也不在迁移体系内；
    # 且它本质是带 TTL 的派生缓存（可再生），备份它只会让备份文件无谓膨胀。
    # 原则：备份业务数据，不备份派生缓存。
]
# 说明：本清单由 tests/test_fitness_functions.py 的 TestBackupCompleteness
# 双向断言守护——既覆盖 sqlite_master 中全部业务表（漏登记 → 还原静默丢数据），
# 也不含 schema 中不存在的表（误登记 → 导出直接报错）。新增表漏登记会 CI 红。


def _trash_dir() -> Path:
    """还原/裁剪的可逆回收站（位于已 gitignore 的 backups/ 内）。"""
    d = APP_DIR / "backups" / "trash"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _move_to_trash(path: Path) -> None:
    """可逆裁剪：rename 到 trash 目录（非 unlink），避免直接删除文件。

    用 rename 而非删除：① 崩溃安全；② 对会拦截 unlink 的沙箱环境友好；
    ③ 需要时可从 trash 找回。
    """
    target = _trash_dir() / path.name
    if target.exists():
        target = _trash_dir() / f"{path.stem}_{int(time.time())}{path.suffix}"
    os.replace(path, target)


def _prune_trash(max_age_days: int = 30) -> None:
    """trash 最大龄清理：仅生产环境真正删除（unlink 在沙箱被拦截时静默跳过）。"""
    d = APP_DIR / "backups" / "trash"
    if not d.is_dir():
        return
    cutoff = time.time() - max_age_days * 86400
    for f in d.glob("*"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass



def export_backup() -> dict[str, Any]:
    data: dict[str, list[dict[str, Any]]] = {}
    sequences: dict[str, int] = {}
    with db() as conn:
        for t in BACKUP_TABLES:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (t,)
            ).fetchone()
            if exists:
                data[t] = [dict(r) for r in conn.execute(f'SELECT * FROM "{t}"').fetchall()]
        # R2-14：AUTOINCREMENT 序列一并快照。只回填数据行时新库的
        # sqlite_sequence 从 max(id) 重新起步，已删行的 id 会被复用并与
        # 历史引用（回收站快照/外部链接）相撞；恢复侧据此抬升序列。
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone():
            sequences = {str(r[0]): int(r[1]) for r in
                         conn.execute("SELECT name, seq FROM sqlite_sequence")}
    # 完整性校验（P4a）：对"导出表数据"做规范化序列化后计算 sha256。
    # 规范化约定（sort_keys + separators）必须与 restore_backup 的校验侧完全一致，
    # 否则二次序列化不一致会误报。C1 定位澄清：无密钥校验和只防**损坏**不防**篡改**
    # （能改 tables 者可重算 sha256）；防篡改见 restore_backup 侧的触发式 HMAC 增强 ADR。
    tables_bytes = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "version": 1,
        "exported_at": now(),
        "tables": data,
        "sequences": sequences,
        "sha256": hashlib.sha256(tables_bytes).hexdigest(),
    }


def _table_sql(conn: Any, name: str) -> str:
    r = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name = ?", (name,)
    ).fetchone()
    return r[0] if r and r[0] else ""


def auto_backup_if_due() -> Path | None:
    """C7 定时自动备份：每天首次调用时复制现库到 backups/auto_YYYY-MM-DD.db，保留最近 7 份。

    幂等：当日已有备份则跳过（以文件存在为准，无额外状态）。
    """
    import shutil
    from db import DB_PATH as _db_path
    backups_dir = APP_DIR / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    today = local_today().isoformat()
    pattern = f"auto_{today}_*.db"
    if any(backups_dir.glob(pattern)):
        return None
    if not _db_path.is_file():
        return None
    # 与写入/还原串行化：close_all_connections 会递增 epoch 并关闭其它线程的连接，
    # 持 DB_LOCK 可避免与正在进行的写事务交错（A1 同类问题）。
    with DB_LOCK:
        close_all_connections()  # R4：连接复用后必须落盘 WAL + 释放文件锁，才能安全拷库
        stamp = time.strftime("%H%M%S")
        target = backups_dir / f"auto_{today}_{stamp}.db"
        shutil.copy2(_db_path, target)
    keep = sorted(backups_dir.glob("auto_*.db"))
    for old in keep[:-7]:
        try:
            _move_to_trash(old)  # 可逆裁剪：移入 trash（非 unlink）
        except OSError:
            try:
                old.unlink()
            except OSError:
                pass
    _prune_trash()
    LOG.info("自动备份已创建: %s（保留最近 %d 份）", target.name, 7)
    return target


def restore_backup(raw: str) -> dict[str, Any]:
    """还原：备份现库 → 重建 → 回填。返回统计。"""
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        raise ValueError("备份文件不是合法 JSON")
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("备份文件版本不兼容")
    tables = payload.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("备份内容缺失 tables")
    # R2-14：区分「备份里根本没有这张表」与「表为空」——旧逻辑两者都按
    # 空表静默回填（如 settings 缺失会被默认值悄悄填满，无从察觉）。
    tables_absent = [t for t in BACKUP_TABLES if t not in tables]
    if tables_absent:
        LOG.warning("备份缺失整表（按空表还原）: %s", tables_absent)

    # 完整性校验（P4a / C1 定位澄清）：sha256 是**无密钥校验和，只防损坏不防篡改**——
    # 能改 tables 的攻击者同样能重算/删除 sha256。防篡改属触发式增强（暴露模式常态化时
    # 升级 HMAC-SHA256，密钥复用 LEARNOS_API_TOKEN），本机单用户不启用。
    # 校验侧与导出侧共用同一规范化序列化（sort_keys + separators），避免二次序列化误报。
    expect = payload.get("sha256")
    integrity = "verified"
    if expect:
        computed = hashlib.sha256(
            json.dumps(tables, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if computed != expect:
            raise ValueError("备份完整性校验失败（sha256 不匹配，可能损坏或被篡改）")
    else:
        integrity = "unchecked"
        LOG.warning("备份缺少 sha256 字段，跳过完整性校验（兼容旧格式）")

    # 1) 现库整体 rename 为 .bak 时间戳（同目录，非 unlink：原子、崩溃安全、对沙箱友好）
    from db import DB_PATH as _db_path
    # R4：还原是整库级操作，必须关闭**所有线程**的连接（本 handler 线程 + 并发 worker），
    # 否则 Windows 上 rename 被任一打开的连接锁住会失败；同时 checkpoint 落盘 WAL。
    # A1（P2 修复）：swap + refill 全程持 DB_LOCK，串行化并发还原/写入，
    # 消除「已 rename / 未 init_db」半替换态与 Windows 文件柄锁冲突。
    counts: dict[str, int] = {}
    dropped_columns: dict[str, list[str]] = {}
    with DB_LOCK:
        close_all_connections()
        if _db_path.is_file():
            bak = _db_path.with_name(
                f"{_db_path.stem}_restore_{int(time.time())}.bak")
            os.replace(_db_path, bak)  # 旧库 rename 为 .bak，腾出真实路径给新库
            # WAL/SHM 一并 rename 到 .bak 旁，避免 unlink
            for ext in (".db-wal", ".db-shm"):
                p = Path(str(_db_path) + ext)
                if p.is_file():
                    try:
                        os.replace(p, Path(str(bak) + ext))
                    except OSError:
                        pass
            LOG.info("还原前已备份现库: %s", bak.name)

        # 2) 重建空库（SCHEMA + 全部迁移 + 索引）：connect 会新建文件，无需 unlink
        from db import init_db
        init_db()
        _prune_trash()

        # 3) 按 FK 顺序回填（嵌套 db()：depth==0 负责事务边界，RLock 重入安全）
        with db() as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            for t in BACKUP_TABLES:
                rows_in = tables.get(t, [])
                if not rows_in:
                    continue
                sql = _table_sql(conn, t)
                if not sql:
                    continue
                # 审计 M6：列集合必须取全表行的键并集——原先只看首行，
                # 后续行独有的列会被静默丢弃。不在当前表结构中的列无法
                # 回填，收集到 dropped_columns 随结果回传，不再无声截断。
                info = conn.execute(f'PRAGMA table_info("{t}")').fetchall()
                table_cols = {r[1] for r in info}
                defaults = {r[1]: r[4] for r in info}
                all_keys: set[str] = set()
                for r in rows_in:
                    if isinstance(r, dict):
                        all_keys.update(r.keys())
                ordered = [c for c in rows_in[0].keys() if c in table_cols]
                cols = ordered + sorted((all_keys & table_cols) - set(ordered))
                dropped = sorted(all_keys - table_cols)
                if dropped:
                    dropped_columns[t] = dropped
                    LOG.warning("还原表 %s 丢弃当前结构不存在的列: %s", t, dropped)
                if not cols:
                    continue

                def _fill(r: dict[str, Any], c: str) -> Any:
                    # 行缺该列时以表结构默认值回填（显式 NULL 会绕过 DEFAULT
                    # 并撞 NOT NULL 约束）；无默认值的列只能填 None。
                    if c in r:
                        return r[c]
                    d = defaults.get(c)
                    if d is None:
                        return None
                    s = str(d).strip()
                    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
                        return s[1:-1].replace("''", "'")
                    try:
                        return int(s)
                    except ValueError:
                        try:
                            return float(s)
                        except ValueError:
                            return None

                conn.execute("DELETE FROM " + t)
                placeholders = ",".join("?" for _ in cols)
                col_sql = ",".join(f'"{c}"' for c in cols)
                conn.executemany(
                    f'INSERT INTO "{t}" ({col_sql}) VALUES ({placeholders})',
                    [tuple(_fill(r, c) for c in cols) for r in rows_in],
                )
                counts[t] = len(rows_in)
        # FK 必须在事务外恢复：PRAGMA foreign_keys 在事务内是静默 no-op，
        # 而上方 DELETE 已隐式开启事务；线程本地连接会被复用，漏开 = 该线程永久无外键约束。
        with db() as conn:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0
            conn.execute("PRAGMA foreign_keys = ON")
        # R2-14：抬升 AUTOINCREMENT 序列到 max(备份序列, 回填后 max(id),
        # 新库现有序列)，杜绝已删行 id 复用；旧备份无 sequences 字段时
        # 按 max(id) 推导（行为与此前一致但显式化）。
        raw_sequences = payload.get("sequences")
        saved_sequences: dict[str, int] = {}
        if isinstance(raw_sequences, dict):
            for k, v in raw_sequences.items():
                if str(k) in BACKUP_TABLES:
                    try:
                        saved_sequences[str(k)] = int(v)  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        pass
        with db() as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
            ).fetchone():
                current = {str(r[0]): int(r[1]) for r in
                           conn.execute("SELECT name, seq FROM sqlite_sequence")}
                # 只处理真正用 AUTOINCREMENT 的表（TEXT 主键表不在此列）
                for t in set(current) | set(saved_sequences):
                    target = max(saved_sequences.get(t, 0), current.get(t, 0))
                    cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')}
                    if "id" in cols:
                        mx = conn.execute(f'SELECT COALESCE(MAX(id), 0) FROM "{t}"').fetchone()[0]
                        target = max(target, int(mx))
                    if target <= 0:
                        continue
                    if t in current:
                        if target > current[t]:
                            conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = ?",
                                         (target, t))
                    else:
                        conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)",
                                     (t, target))
    # R3 审计 F11：回填全程 FK 关闭，旧实现恢复后从不校验引用完整性，
    # 损坏/跨版本备份可留下悬空引用且无任何提示。恢复末尾跑一次
    # foreign_key_check，违规按表计数随结果回传（不回滚：现库已备份
    # 为 .bak，用户可据提示决定是否改用其他备份）。
    fk_violations: dict[str, int] = {}
    with db() as conn:
        for vr in conn.execute("PRAGMA foreign_key_check").fetchall():
            fk_violations[str(vr[0])] = fk_violations.get(str(vr[0]), 0) + 1
    if fk_violations:
        LOG.warning("还原后外键违规（按表计数）: %s", fk_violations)
    LOG.info("还原完成: %s", counts)
    # C1：向调用方可见的完整性状态（旧格式缺 sha256 时为 unchecked，不再只是静默日志）
    # R2-4 配套：恢复整表重写了 settings，fsrs_bridge 的保持率缓存必须失效
    from fsrs_bridge import _invalidate_retention_cache

    _invalidate_retention_cache()
    return {"restored": counts, "integrity": integrity,
            "dropped_columns": dropped_columns, "tables_absent": tables_absent,
            "fk_violations": fk_violations}


# 时间戳候选列（新旧判定）：按优先级取行内第一个存在的列做字符串比较
_MERGE_TS_COLUMNS = ("updated_at", "mod", "created_at", "trained_at", "applied_at")


def _parse_payload(raw: str) -> tuple[dict[str, Any], str]:
    """解析并校验备份 JSON（restore/merge 共用）。返回 (tables, integrity)。"""
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        raise ValueError("备份文件不是合法 JSON")
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("备份文件版本不兼容")
    tables = payload.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("备份内容缺失 tables")
    expect = payload.get("sha256")
    integrity = "verified"
    if expect:
        computed = hashlib.sha256(
            json.dumps(tables, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if computed != expect:
            raise ValueError("备份完整性校验失败（sha256 不匹配，可能损坏或被篡改）")
    else:
        integrity = "unchecked"
    return tables, integrity


def merge_backup(raw: str) -> dict[str, Any]:
    """增量合并（审计 P2-1：文件级同步 v1）。

    与 restore 的整库替换不同，merge 面向「把另一台设备导出的备份
    合进本机」：按主键逐行判定——不存在则插入；已存在则比较时间戳
    列（updated_at 等），传入更新者覆盖、否则保留本机行。无主键的表
    无法安全判定，整表跳过并在结果中列明。删除不传播（单向合并）。

    返回 {"merged": {table: {"inserted":n, "updated":n, "kept":n}},
          "tables_skipped": [...], "integrity": ...}。
    """
    tables, integrity = _parse_payload(raw)
    merged: dict[str, dict[str, int]] = {}
    tables_skipped: list[str] = []
    from db import DB_LOCK as _LOCK

    with _LOCK, db() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            for t in BACKUP_TABLES:
                rows_in = tables.get(t, [])
                if not rows_in:
                    continue
                info = conn.execute(f'PRAGMA table_info("{t}")').fetchall()
                if not info:
                    tables_skipped.append(t)
                    continue
                table_cols = {r[1] for r in info}
                pk_cols = [r[1] for r in sorted(info, key=lambda r: r[5])
                           if r[5] > 0]
                if not pk_cols:
                    tables_skipped.append(t)
                    continue
                counts = {"inserted": 0, "updated": 0, "kept": 0}
                for r in rows_in:
                    if not isinstance(r, dict):
                        continue
                    cols = [c for c in r.keys() if c in table_cols]
                    if not all(pk in r for pk in pk_cols):
                        counts["kept"] += 1
                        continue
                    where = " AND ".join(f'"{pk}" = ?' for pk in pk_cols)
                    existing = conn.execute(
                        f'SELECT * FROM "{t}" WHERE {where}',
                        tuple(r[pk] for pk in pk_cols)).fetchone()
                    values = {c: r[c] for c in cols}
                    if existing is None:
                        col_sql = ",".join(f'"{c}"' for c in cols)
                        ph = ",".join("?" for _ in cols)
                        conn.execute(
                            f'INSERT INTO "{t}" ({col_sql}) VALUES ({ph})',
                            tuple(values[c] for c in cols))
                        counts["inserted"] += 1
                        continue
                    ts_col = next((c for c in _MERGE_TS_COLUMNS
                                   if c in values and c in existing.keys()), None)
                    if ts_col and str(values[ts_col]) > str(existing[ts_col]):
                        set_cols = [c for c in cols if c not in pk_cols]
                        if set_cols:
                            set_sql = ",".join(f'"{c}" = ?' for c in set_cols)
                            conn.execute(
                                f'UPDATE "{t}" SET {set_sql} WHERE {where}',
                                tuple(values[c] for c in set_cols)
                                + tuple(r[pk] for pk in pk_cols))
                        counts["updated"] += 1
                    else:
                        counts["kept"] += 1
                if any(counts.values()):
                    merged[t] = counts
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        fk_violations = {}
        for vr in conn.execute("PRAGMA foreign_key_check").fetchall():
            fk_violations[str(vr[0])] = fk_violations.get(str(vr[0]), 0) + 1
    if fk_violations:
        LOG.warning("合并后外键违规（按表计数）: %s", fk_violations)
    LOG.info("增量合并完成: %s（跳过表 %s）", merged, tables_skipped)
    # R2-4 配套：合并可能改写 settings，fsrs_bridge 的保持率缓存必须失效
    from fsrs_bridge import _invalidate_retention_cache

    _invalidate_retention_cache()
    return {"merged": merged, "tables_skipped": tables_skipped,
            "integrity": integrity, "fk_violations": fk_violations}
