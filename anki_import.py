"""Anki .apkg 导入（审计 P1-3）：存量 Anki 用户迁移与冷启动。

.apkg 是 zip 包，内含 collection.anki21/anki2（SQLite 库）与媒体文件。
本模块只用标准库（zipfile + sqlite3）解析 Basic 类笔记：
字段 1 → 卡片正面 cue，字段 2 → 背面 answer，写入 cards 表
（source="anki"），新卡立即进入复习队列（due=今天）。

范围与限制（首版）：
- Cloze 模型笔记按 {{cN::}} 语法展开为 cloze 卡导入（cards.parse_cloze，
  审计 P3-1）；无法解析出挖空的 Cloze 笔记计数跳过；
- 媒体文件（图片/音频）不导入，正文中的 <img>/[sound:] 引用被
  剥离并计数（media_refs），避免悬空引用；
- 复习历史（revlog）不导入——卡片按新卡重新调度；
- .anki21b（zstd 压缩）暂不支持，遇到时明确报错。
"""
from __future__ import annotations

import html
import io
import json
import re
import sqlite3
import zipfile
from typing import Any

from config import LOG

_COLLECTION_NAMES = ("collection.anki21", "collection.anki2")
_FIELD_SEP = "\x1f"
_IMG_RE = re.compile(r"<img[^>]*>", re.IGNORECASE)
_SOUND_RE = re.compile(r"\[sound:[^\]]*\]")
_BR_RE = re.compile(r"<br\s*/?>|</div>|</p>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(raw: str) -> str:
    """Anki 字段 HTML → 纯文本：块级标签转行、其余标签剥离、实体解码。"""
    text = _IMG_RE.sub("", raw)
    text = _SOUND_RE.sub("", text)
    text = _BR_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [ln.strip() for ln in text.replace("\xa0", " ").splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _open_collection(data: bytes) -> sqlite3.Connection:
    """打开 .apkg 内的 collection 数据库（优先内存反序列化，零落盘）。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("不是合法的 .apkg 文件（zip 解析失败）") from exc
    names = set(zf.namelist())
    if "collection.anki21b" in names and not (names & set(_COLLECTION_NAMES)):
        raise ValueError(".apkg 使用 anki21b（zstd）格式，暂不支持；"
                         "请在 Anki 中以兼容格式重新导出")
    raw = None
    for name in _COLLECTION_NAMES:
        if name in names:
            raw = zf.read(name)
            break
    if raw is None:
        raise ValueError(".apkg 内未找到 collection 数据库")
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(raw)  # type: ignore[attr-defined]
    except (AttributeError, sqlite3.Error):
        # 极少数构建未启用 deserialize：退回临时文件（用完即删）。
        # 红线：临时文件只落在应用目录内（AGENTS.md 工作区隔离），不用系统临时目录。
        import tempfile
        from pathlib import Path

        from config import APP_DIR

        conn.close()
        tmp_dir = APP_DIR / "data" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(suffix=".anki21", delete=False,
                                         dir=tmp_dir) as tf:
            tf.write(raw)
            tmp_path = tf.name
        try:
            conn = sqlite3.connect(tmp_path)
            # 立刻读入校验，后续查询走该连接
            conn.execute("SELECT 1 FROM col")
        finally:
            Path(tmp_path).unlink(missing_ok=True)
    conn.row_factory = sqlite3.Row
    return conn


def parse_apkg(data: bytes) -> dict[str, Any]:
    """解析 .apkg → {"cards": [{cue, answer, tags}], "skipped": {...}}。"""
    conn = _open_collection(data)
    try:
        col = conn.execute("SELECT models FROM col").fetchone()
        models = json.loads(col["models"]) if col else {}
        notes = conn.execute("SELECT mid, flds, tags FROM notes").fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f".apkg 数据库结构不兼容: {exc}") from exc
    finally:
        conn.close()

    from cards import parse_cloze

    cards: list[dict[str, Any]] = []
    skipped = {"cloze": 0, "empty": 0, "media_refs": 0}
    for note in notes:
        model = models.get(str(note["mid"])) or {}
        model_name = str(model.get("name", ""))
        flds = str(note["flds"]).split(_FIELD_SEP)
        raw_front = flds[0] if flds else ""
        raw_back = flds[1] if len(flds) > 1 else ""
        skipped["media_refs"] += len(_IMG_RE.findall(raw_front + raw_back))
        skipped["media_refs"] += len(_SOUND_RE.findall(raw_front + raw_back))
        tags = str(note["tags"] or "").strip()
        if "cloze" in model_name.lower():
            expanded = parse_cloze(_html_to_text(raw_front))
            if not expanded:
                skipped["cloze"] += 1
                continue
            for item in expanded:
                cards.append({**item, "tags": tags, "kind": "cloze"})
            continue
        cue = _html_to_text(raw_front)
        answer = _html_to_text(raw_back)
        if not cue:
            skipped["empty"] += 1
            continue
        cards.append({
            "cue": cue,
            "answer": answer,
            "tags": tags,
            "kind": "qa",
        })
    return {"cards": cards, "skipped": skipped}


def import_apkg(data: bytes, subject: str) -> dict[str, Any]:
    """解析并导入为 LearnOS 卡片。返回逐项统计（导入/重复/被拒/跳过）。"""
    import cards

    parsed = parse_apkg(data)
    stats: dict[str, Any] = {
        "imported": 0,
        "duplicates": 0,
        "rejected": 0,
        "skipped": parsed["skipped"],
        "total_notes": len(parsed["cards"]) + sum(
            v for k, v in parsed["skipped"].items() if k != "media_refs"),
    }
    for item in parsed["cards"]:
        if cards.find_duplicate_card(subject, item["cue"]):
            stats["duplicates"] += 1
            continue
        try:
            cards.create_card(None, subject, 0, item["cue"], item["answer"],
                              kind=item.get("kind", "qa"), source="anki")
            stats["imported"] += 1
        except ValueError as exc:
            # 重复（并发）或泄题检查未过：逐卡跳过，不中断整批
            LOG.info("Anki 导入跳过一张卡: %s", exc)
            stats["rejected"] += 1
    LOG.info("Anki 导入完成 (%s): %s", subject, stats)
    return stats
