"""概念闪卡 — 主动回忆（recall）的正向载体（Phase 1）。

定位：补「输入侧内化」缺口——把图谱概念变成可自检的记忆卡片（正面 cue、
背面 answer），复用 FSRS 调度做间隔复习。与 problems/reviews 完全解耦：
不参与题目掌握度统计，避免污染既有指标。

卡型 kind：
  - qa   问答卡（正面=问题/概念名，背面=自己作答后核对）
  - cloze 填空卡（正面=含空题干，背面=答案）
  - note 注解卡（正面=要点标题，背面=展开内容）

状态 status：active=启用（进入复习队列）/ draft=AI 草稿（未确认）/ disabled=停用
来源 source：manual=手填 / ai=AI 生成 / graph=由概念派生
"""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from config import LOG, local_today
from db import DB_LOCK, db, now, row, rows
from jsonutil import parse_json_loose
from scheduler import schedule_review
import fsrs_bridge
import graph
import trash

_QA_SUFFIX = "请先合上资料，用自己的话解释或默写答案，再翻面对照。"

# Anki 式完形填空语法：{{c1::答案}} 或 {{c1::答案::提示}}
_CLOZE_RE = re.compile(r"\{\{c(\d+)::(.*?)(?:::([^{}]*))?\}\}", re.DOTALL)
_CLOZE_BLANK = "______"


def parse_cloze(text: str) -> list[dict[str, str]]:
    """解析 {{cN::答案(::提示)?}} 语法（审计 P3-1），按编号展开为 cloze 卡。

    语义同 Anki：每个不同编号 N 生成一张卡——该编号的挖空替换为
    ______（有提示时附注），其余编号的挖空直接显示内容；answer 为
    该编号的挖空内容（同编号多处时取首处）。无合法挖空返回空列表。
    """
    matches = list(_CLOZE_RE.finditer(str(text or "")))
    if not matches:
        return []
    numbers = sorted({int(m.group(1)) for m in matches})
    out: list[dict[str, str]] = []
    for n in numbers:
        answer = ""
        for m in matches:
            if int(m.group(1)) == n:
                answer = m.group(2).strip()
                break

        def _sub(m: re.Match, _n: int = n) -> str:
            if int(m.group(1)) == _n:
                hint = (m.group(3) or "").strip()
                return f"{_CLOZE_BLANK}（{hint}）" if hint else _CLOZE_BLANK
            return m.group(2)

        cue = _CLOZE_RE.sub(_sub, str(text)).strip()
        if cue and answer:
            out.append({"cue": cue, "answer": answer})
    return out


def create_cloze_cards(subject: str, concept_id: int, text: str,
                       source: str = "manual") -> dict[str, Any]:
    """把含 {{cN::}} 语法的文本展开落库为多张 cloze 卡。

    重复/泄题的单张跳过并计数（与 Anki 导入同一容错策略），不中断整批。
    返回 {"ids": [...], "skipped": n}；无合法挖空时 ids 为空。
    """
    ids: list[int] = []
    skipped = 0
    for item in parse_cloze(text):
        try:
            ids.append(create_card(None, subject, concept_id, item["cue"],
                                   item["answer"], kind="cloze",
                                   source=source))
        except ValueError as exc:
            LOG.info("cloze 展开跳过一张卡: %s", exc)
            skipped += 1
    return {"ids": ids, "skipped": skipped}


def _due_today() -> str:
    return local_today().isoformat()


def concept_lookup(concept_id: int) -> dict[str, Any] | None:
    """取概念名与详解（生成离线卡与展示用）。"""
    return row("SELECT id, name, explanation FROM concepts WHERE id = ?", (concept_id,))


def list_cards(subject: str, status: str = "") -> list[dict[str, Any]]:
    """列卡片（含概念名）。status 为空 → 全部。"""
    if status:
        items = rows(
            "SELECT c.*, k.name AS concept_name FROM cards c "
            "LEFT JOIN concepts k ON k.id = c.concept_id "
            "WHERE c.subject = ? AND c.status = ? ORDER BY c.id DESC", (subject, status))
    else:
        items = rows(
            "SELECT c.*, k.name AS concept_name FROM cards c "
            "LEFT JOIN concepts k ON k.id = c.concept_id "
            "WHERE c.subject = ? ORDER BY c.id DESC", (subject,))
    for it in items:
        it.pop("concept_id", None)
        it["occlusions"] = parse_json_loose(it.get("occlusions"), [])
    return items


def due_cards(subject: str) -> list[dict[str, Any]]:
    """到期复习队列（status=active 且 due_date<=今天，按到期升序）。

    B6 P2-1：每张卡附 `familiarity`（4 档键 hazy/shaky/familiar/solid），前端 i18n
    翻成本地化词显示。FSRS 未启用时所有卡落到 hazy（语义：还没记录）。
    """
    items = rows(
        "SELECT c.*, k.name AS concept_name FROM cards c "
        "LEFT JOIN concepts k ON k.id = c.concept_id "
        "WHERE c.subject = ? AND c.status = 'active' AND c.due_date != '' "
        "AND c.due_date <= ? ORDER BY c.due_date ASC",
        (subject, _due_today()))
    for it in items:
        it.pop("concept_id", None)
        it["occlusions"] = parse_json_loose(it.get("occlusions"), [])
        # 逾期顺延展示：与题目复习一致，逾期久排在前面
        try:
            overdue = (local_today() - date.fromisoformat(it["due_date"])).days
        except (ValueError, TypeError):
            overdue = 0
        it["overdue_days"] = max(0, overdue)
        # B6 P2-1：调 fsrs_bridge.retrievability 算 R，再 familiarity_label 翻 4 档
        try:
            R = fsrs_bridge.retrievability(
                prev_interval=int(it.get("interval_days") or 0),
                state=int(it.get("state") or 0),
                stability=float(it.get("stability") or 0.0),
                difficulty=float(it.get("difficulty") or 0.0),
                last_review=str(it.get("last_review") or ""),
                subject=subject,
            )
            it["retrievability"] = R
            it["familiarity"] = fsrs_bridge.familiarity_label(R)
        except Exception as exc:
            LOG.debug("卡片熟悉度估算失败（可忽略）: %s", exc)
            it["retrievability"] = 0.0
            it["familiarity"] = fsrs_bridge.FAM_HAZY
    items.sort(key=lambda c: -c["overdue_days"])
    return items


def stats(subject: str) -> dict[str, int]:
    d = _due_today()
    with DB_LOCK, db() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM cards WHERE subject = ?", (subject,)).fetchone()["c"]
        active = conn.execute(
            "SELECT COUNT(*) AS c FROM cards WHERE subject = ? AND status = 'active'", (subject,)).fetchone()["c"]
        due = conn.execute(
            "SELECT COUNT(*) AS c FROM cards WHERE subject = ? AND status = 'active' "
            "AND due_date != '' AND due_date <= ?", (subject, d)).fetchone()["c"]
        learned = conn.execute(
            "SELECT COUNT(*) AS c FROM cards WHERE subject = ? AND status='active' AND repetition >= 2",
            (subject,)).fetchone()["c"]
    return {"total": int(total), "active": int(active), "due": int(due), "learned": int(learned)}


# ── C2 语义契约：先查后写 + 泄题检查 ──────────────────────

def _norm_cue(text: str) -> str:
    """cue 归一化：casefold（Unicode 全折叠，SQLite NOCASE 只折 ASCII）+ 空白折叠。"""
    return " ".join(str(text or "").split()).casefold()


def _norm_dense(text: str) -> str:
    """泄题探测用归一化：casefold + 去除所有空白（子串探测对空白差异鲁棒）。"""
    return "".join(str(text or "").split()).casefold()


# R2-10：查重索引。旧实现每次 find_duplicate_card 全量拉同学科全部卡在
# Python 逐行归一化比对（万卡未命中 32 ms），建卡/AI 草稿/Anki 导入逐张
# 调用 → 批量导入 O(N×M)。改：按学科建「归一化 cue → [id]」内存索引，
# 一次构建、批量比对 O(1)；索引带库指纹（count/max id），每次查询先
# 校验指纹，trash 恢复等绕过本模块的写入会被指纹发现并触发重建（应用
# 内改 cue 的唯一入口 create_card 会显式作废索引，故指纹不含 cue 内容
# 项）；本模块的 create/delete 则增量维护索引与指纹，避免导入途中重建。
_DUP_INDEX: dict[str, tuple[tuple[int, int, int], dict[str, list[int]]]] = {}


def _dup_fingerprint(subject: str) -> tuple[int, int, int]:
    # R3 审计 F7：指纹旧口径只有 (count, max id)——回收站恢复一张卡时若
    # 只改了 cue 内容（行数与最大 id 都不变），指纹纹丝不动，过期索引被
    # 当作新鲜继续使用，查重会漏检。加入 cue 总长度作为廉价内容信号；
    # 等长替换仍不可检出，属已知残余风险（见审计报告）。
    r = row("SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS mx, "
            "COALESCE(SUM(LENGTH(cue)), 0) AS tl "
            "FROM cards WHERE subject = ?", (subject,))
    return (int(r["n"]), int(r["mx"]), int(r["tl"]))


def _dup_index(subject: str) -> dict[str, list[int]]:
    fp = _dup_fingerprint(subject)
    cached = _DUP_INDEX.get(subject)
    if cached is not None and cached[0] == fp:
        return cached[1]
    index: dict[str, list[int]] = {}
    for c in rows("SELECT id, cue FROM cards WHERE subject = ? ORDER BY id", (subject,)):
        k = _norm_cue(c["cue"])
        if k:
            index.setdefault(k, []).append(int(c["id"]))
    _DUP_INDEX[subject] = (fp, index)
    return index


def _dup_index_add(subject: str, card_id: int, cue: str) -> None:
    cached = _DUP_INDEX.get(subject)
    if cached is None:
        return
    k = _norm_cue(cue)
    if k:
        cached[1].setdefault(k, []).append(int(card_id))
    _DUP_INDEX[subject] = (_dup_fingerprint(subject), cached[1])


def _dup_index_remove(subject: str, card_id: int, cue: str) -> None:
    cached = _DUP_INDEX.get(subject)
    if cached is None:
        return
    k = _norm_cue(cue)
    ids = cached[1].get(k)
    if ids and int(card_id) in ids:
        ids.remove(int(card_id))
        if not ids:
            cached[1].pop(k, None)
    _DUP_INDEX[subject] = (_dup_fingerprint(subject), cached[1])


def _dup_index_drop(subject: str) -> None:
    _DUP_INDEX.pop(subject, None)


def validate_occlusions(raw: Any) -> list[dict[str, float]]:
    """校验图片挖空区域（R2 深化④ phase 1）。

    区域以百分比坐标给出：[{x, y, w, h}]，x/y 为左上角、w/h 为宽高，
    均须在 0–100 内且 x+w / y+h 不越出画面；最多 20 个。合法返回
    归一化（两位小数）的列表；非法抛 ValueError（调用方转 400）。
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = parse_json_loose(raw, None)
    if not isinstance(raw, list):
        raise ValueError("occlusions 必须为区域数组")
    if len(raw) > 20:
        raise ValueError("挖空区域最多 20 个")
    out: list[dict[str, float]] = []
    for r in raw:
        if not isinstance(r, dict):
            raise ValueError("挖空区域必须为对象 {x, y, w, h}")
        try:
            x, y = float(r["x"]), float(r["y"])
            w, h = float(r["w"]), float(r["h"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("挖空区域 x/y/w/h 必须为数字") from None
        if not (0 <= x <= 100 and 0 <= y <= 100 and 0 < w <= 100 and 0 < h <= 100
                and x + w <= 100.01 and y + h <= 100.01):
            raise ValueError("挖空区域坐标越出画面（百分比 0–100）")
        out.append({"x": round(x, 2), "y": round(y, 2),
                    "w": round(w, 2), "h": round(h, 2)})
    return out


def find_duplicate_card(subject: str, cue: str, exclude_id: int | None = None) -> dict[str, Any] | None:
    """C2 先查后写：同学科下 cue 归一化相同的已有卡（含 draft，防草稿重复确认）。

    返回重复卡行（含 id/cue/status），无重复返回 None。归一化在应用层做：
    SQLite NOCASE 排序规则只折叠 ASCII，中文/全角场景必须逐行比对
    （比对结果经 _dup_index 索引化，见 R2-10）。
    """
    key = _norm_cue(cue)
    if not key:
        return None
    for dup_id in _dup_index(subject).get(key, []):
        if dup_id != exclude_id:
            return row("SELECT id, cue, kind, status FROM cards WHERE id = ?", (dup_id,))
    return None


def leaks_answer(cue: str, answer: str) -> bool:
    """C2 泄题检查：正面（cue）含完整答案（answer）即泄题。

    归一化（casefold + 去全部空白）子串探测；答案过短（<4 字符，如符号/年份）
    不判泄题，避免「答案=F」误伤所有正面。
    """
    a = _norm_dense(answer)
    return len(a) >= 4 and a in _norm_dense(cue)


def create_card(card_id: int | None, subject: str, concept_id: int, cue: str, answer: str,
                kind: str = "qa", source: str = "manual", status: str = "active",
                image_path: str = "", occlusions: Any = None) -> int:
    """新建（或覆盖同 id 的草稿）为一张启用状态卡片。返回 card id。

    C2 语义契约：①先查后写——同学科下 cue 归一化重复（大小写/空白差异视为相同）
    拒绝并提示编辑原卡；②泄题检查——正面含完整答案拒绝，要求改写正面。
    """
    cue = str(cue or "").strip()
    answer = str(answer or "").strip()
    if not cue:
        raise ValueError("卡片正面（cue）不能为空")
    if leaks_answer(cue, answer):
        raise ValueError("正面包含完整答案（泄题），请改写正面或拆短背面")
    dup = find_duplicate_card(subject, cue, exclude_id=card_id)
    if dup:
        raise ValueError(f"已存在相同正面的卡片 #{dup['id']}（{dup['status']}），请编辑原卡而非重复新建")
    kind = kind if kind in ("qa", "cloze", "note") else "qa"
    s = status if status in ("active", "draft", "disabled") else "active"
    # R2 深化④：图片挖空字段——路径只存 media/ 相对路径，区域先校验再落库
    img = str(image_path or "").strip().replace("\\", "/")
    if img and not img.startswith("media/"):
        raise ValueError("image_path 必须为 media/ 相对路径")
    occ_json = json.dumps(validate_occlusions(occlusions), ensure_ascii=False)
    old_subject = None
    prev_due = _due_today()
    if card_id:
        prev = row("SELECT subject, status, due_date FROM cards WHERE id = ?", (card_id,))
        if prev is None:
            # 旧实现对不存在的 id 静默 UPDATE 0 行却返回成功，调用方以为
            # 已保存（R3 审计 F6）。
            raise ValueError(f"卡片 #{card_id} 不存在，无法更新")
        old_subject = prev["subject"]
        # 只有草稿转正才把到期日重置为今天；编辑已启用卡时旧实现会无声
        # 把 due_date 拉回今天且不重置 FSRS 状态，排期被打乱（R3 F6）。
        if prev["status"] != "draft":
            prev_due = prev["due_date"] or _due_today()
    with DB_LOCK, db() as conn:
        if card_id:
            conn.execute(
                "UPDATE cards SET subject = ?, concept_id = ?, kind = ?, cue = ?, answer = ?, "
                "status = ?, source = ?, due_date = ?, image_path = ?, occlusions = ? WHERE id = ?",
                (subject, int(concept_id or 0), kind, cue, answer, s, source, prev_due,
                 img, occ_json, card_id))
            result = int(card_id)
        else:
            cur = conn.execute(
                "INSERT INTO cards(subject, concept_id, kind, cue, answer, status, source, created_at, due_date, "
                "image_path, occlusions) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (subject, int(concept_id or 0), kind, cue, answer, s, source, now(), _due_today(),
                 img, occ_json))
            result = int(cur.lastrowid)
    # R2-10：维护查重索引——新建增量加入；覆盖更新 cue/学科都可能变，
    # 旧新两边索引一并作废（更新非批量路径，重建成本可接受）。
    if card_id:
        if old_subject:
            _dup_index_drop(old_subject)
        _dup_index_drop(subject)
    else:
        _dup_index_add(subject, result, cue)
    return result


def delete_card(card_id: int) -> bool:
    """D3：删除先入回收站（卡片 + 级联评分日志全量快照），保留期内可原样恢复。"""
    with DB_LOCK, db() as conn:
        existing = conn.execute("SELECT subject, cue FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not existing:
            return False
        trash.snapshot(conn, "card", card_id, [
            ("cards", "SELECT * FROM cards WHERE id = ?", (card_id,)),
            ("card_reviews", "SELECT * FROM card_reviews WHERE card_id = ?", (card_id,)),
        ])
        conn.execute("DELETE FROM cards WHERE id = ?", (card_id,))  # 评分日志随 FK 级联
    _dup_index_remove(existing["subject"], card_id, existing["cue"])  # R2-10
    return True


# ── 草稿生成（AI / 离线降级）─────────────────────────────

_OFFLINE_QA_TMPL = "用自己的话解释「{name}」{suffix}"
_OFFLINE_CLOZE_TMPL = "填空：『{name}』指的是 ______。{suffix}"


def offline_drafts(concept_id: int) -> list[dict[str, str]]:
    """无 AI / AI 失败时：由概念详解生成「定义自检」卡。"""
    c = concept_lookup(concept_id)
    name = c["name"] if c else f"概念#{concept_id}"
    base = (c or {}).get("explanation") or name
    return [
        {"kind": "qa", "cue": _OFFLINE_QA_TMPL.format(name=name, suffix=_QA_SUFFIX), "answer": base},
        {"kind": "cloze", "cue": _OFFLINE_CLOZE_TMPL.format(name=name, suffix=_QA_SUFFIX), "answer": name},
    ]


_CARD_SCHEMA = {
    "cards": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "cue": {"type": "string", "min_length": 1, "required": True},
                "answer": {"type": "string", "min_length": 1, "required": True},
                "kind": {"type": "string", "enum": ["qa", "cloze", "note"], "required": True},
            },
        },
        "required": True,
    },
}


def generate_drafts(subject: str, concept_id: int, use_ai: bool = True) -> list[dict[str, str]]:
    """生成卡片草稿（不落库）。AI 可用且 use_ai → AI 出 QA/填空卡；否则离线定义自检卡。
    返回 [{cue, answer, kind}]，供前端核对后确认。
    """
    c = concept_lookup(concept_id)
    name = c["name"] if c else None
    if use_ai:
        try:
            from ai import ai_configured, call_ai
            from validate import validate_object, SchemaError
            if ai_configured():
                base = (c or {}).get("explanation") or ""
                explanation = f"\n概念详解：{base}" if base else ""
                prompt = (
                    f"你是{subject}学科助教。针对概念「{name}」{explanation}\n"
                    "制作 2 张适合主动回忆（先合上资料在脑中作答，再翻面对照）的闪卡，"
                    "只返回严格 JSON：{\"cards\":[{\"cue\":\"正面（问题/题干/含空提示）\","
                    "\"answer\":\"背面（标准答案/要点，简洁准确）\",\"kind\":\"qa 或 cloze\"}]}。"
                    "不要 Markdown，不要题外话。"
                )
                raw = call_ai(
                    [{"role": "user", "content": prompt}],
                    max_tokens=1200, tier="heavy", route="cards", json_mode=True,
                )
                data = validate_object(raw, _CARD_SCHEMA)
                out: list[dict[str, str]] = []
                for d in data.get("cards", [])[:4]:
                    item = {
                        "cue": str(d["cue"]).strip()[:300],
                        "answer": str(d["answer"]).strip()[:2000],
                        "kind": d["kind"] if d["kind"] in ("qa", "cloze", "note") else "qa",
                    }
                    # C2 语义契约（草稿回炉）：泄题（正面含完整答案）或与已有卡
                    # 重复的草稿直接丢弃；前端只看到干净草稿，全滤光则回退离线。
                    if leaks_answer(item["cue"], item["answer"]):
                        LOG.warning("AI 草稿泄题（正面含完整答案），已回炉丢弃: %.60s", item["cue"])
                        continue
                    if find_duplicate_card(subject, item["cue"]):
                        LOG.warning("AI 草稿与已有卡重复，已丢弃: %.60s", item["cue"])
                        continue
                    out.append(item)
                if out:
                    return out
                LOG.warning("AI 卡片生成返回空（或全部泄题/重复），回退离线草稿")
        except (SchemaError, ValueError) as exc:
            LOG.warning("AI 卡片生成校验失败，回退离线草稿: %s", exc)
        except Exception as exc:
            LOG.warning("AI 卡片生成失败，回退离线草稿: %s", exc)
    if not name:
        raise ValueError("概念不存在")
    return offline_drafts(concept_id)


def generate_batch_drafts(subject: str, concept_ids: list[int],
                          use_ai: bool = True) -> dict[str, Any]:
    """C1 制卡 Pipeline 分层：按概念里程碑清单逐块出卡（而非整本硬塞）。

    输入是「课纲步骤」产出的概念 id 清单（资料导入向导的课纲提取 / 学习路径的
    薄弱概念），逐概念独立调用 generate_drafts（单概念小上下文，质量更高且
    失败互不影响）；单概念失败仅跳过并记入 failed，不中断整批。
    AI 层重试/降级由 generate_drafts 内部约定负责（call_ai 自带重试 + 离线模板降级）。
    返回 {results: [{concept_id, concept_name, drafts}], failed: [{concept_id, error}]}。
    """
    results: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    seen: set[int] = set()
    for cid in concept_ids[:60]:  # 上限 60 概念防失控账单
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            continue
        if cid in seen:
            continue
        seen.add(cid)
        try:
            drafts = generate_drafts(subject, cid, use_ai=use_ai)
            name = (concept_lookup(cid) or {}).get("name") or f"概念#{cid}"
            if drafts:
                results.append({"concept_id": cid, "concept_name": name, "drafts": drafts})
            else:
                failed.append({"concept_id": cid, "error": "未产出草稿"})
        except ValueError as exc:
            failed.append({"concept_id": cid, "error": str(exc)})
        except Exception as exc:  # 单概念异常不拖垮整批
            LOG.warning("批量制卡：概念#%d 失败已跳过: %s", cid, exc)
            failed.append({"concept_id": cid, "error": str(exc)})
    return {"results": results, "failed": failed}


# ── 复习（FSRS 调度）────────────────────────────────────

def review_card(card_id: int, rating: int) -> dict[str, Any]:
    """按评分更新卡片调度状态并写评分日志。返回下次到期信息。
    rating: 1 忘 / 2 模糊 / 3 基本对 / 4 掌握。
    """
    card = row("SELECT * FROM cards WHERE id = ?", (card_id,))
    if not card:
        raise ValueError("卡片不存在")
    if card["status"] != "active":
        # 草稿/停用卡不应被评分推进排期（R3 审计 F8）：旧实现对任何状态
        # 的卡都写评分日志并改 due_date，草稿卡会被悄悄排进复习流。
        raise ValueError(f"卡片当前状态为 {card['status']}，不可评分")
    rating = max(1, min(4, int(rating or 2)))
    # 调度统一走 scheduler（与题目复习同一实现，ADR 0007）
    result = schedule_review(
        rating,
        prev_interval=card["interval_days"] or 1,
        prev_ease=float(card["ease_factor"] or 2.5),
        prev_repetition=int(card["repetition"] or 0),
        state=int(card["state"] or 0),
        stability=float(card["stability"] or 0),
        difficulty=float(card["difficulty"] or 0),
        due_date=card["due_date"],
        last_review=card["last_review"],
        subject=card["subject"] or "",
    )
    next_due = result.next_due
    fs_state, fs_stability, fs_difficulty = result.state, result.stability, result.difficulty
    # D1：评分前完整记忆态快照（撤销=原子恢复；审计=可重放）
    prev_snap = {
        "state": int(card["state"] or 0),
        "stability": float(card["stability"] or 0.0),
        "difficulty": float(card["difficulty"] or 0.0),
        "due": card["due_date"] or "",
        "interval": int(card["interval_days"] or 1),
        "repetition": int(card["repetition"] or 0),
        "ease": float(card["ease_factor"] or 2.5),
        "last_review": card["last_review"] or "",
    }
    with DB_LOCK, db() as conn:
        # D1+F2：评分日志写「不可变事实」——prev 快照 + cur FSRS 三态 + 参数指纹
        # （cur_due/cur_interval 复用既有 due_date/interval_days 列）
        conn.execute(
            "INSERT INTO card_reviews(card_id, due_date, interval_days, rating, created_at, "
            "prev_state, prev_stability, prev_difficulty, prev_due, prev_interval, "
            "prev_repetition, prev_ease, prev_last_review, "
            "cur_state, cur_stability, cur_difficulty, fsrs_params_version) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (card_id, next_due, result.interval_days, rating, now(),
             prev_snap["state"], prev_snap["stability"], prev_snap["difficulty"],
             prev_snap["due"], prev_snap["interval"], prev_snap["repetition"],
             prev_snap["ease"], prev_snap["last_review"],
             fs_state, fs_stability, fs_difficulty,
             fsrs_bridge.current_params_hash()))
        conn.execute(
            "UPDATE cards SET due_date = ?, interval_days = ?, ease_factor = ?, repetition = ?, "
            "state = ?, stability = ?, difficulty = ?, last_review = ? WHERE id = ?",
            (next_due, result.interval_days, result.ease_factor, result.repetition,
             fs_state, fs_stability, fs_difficulty, local_today().isoformat(), card_id))
    try:
        from gamification import record as gamify_record
        gamify_record(rating)  # 与题目复习同一游戏化口径（R3 审计 F9）
    except Exception as exc:
        LOG.debug("卡片游戏化记录失败（可忽略）: %s", exc)
    # Phase 2：卡片评分实时回写图谱掌握度（双驱动）
    try:
        graph.update_progress(card["subject"], force=True, entry_point="card",
                              evidence=f"闪卡#{card_id} 评分{rating}")
    except Exception as exc:
        LOG.debug("卡片评分后图谱掌握度重算失败（可忽略）: %s", exc)
    return {"card_id": card_id, "next_due": next_due, "interval_days": result.interval_days,
            "mastery": result.mastery}


def undo_review(card_id: int) -> dict[str, Any]:
    """D2 撤销最近一次评分：原子恢复 prev 全字段到 cards，并作废末行日志（undone=1）。

    只撤最近一行未作废日志——连撤按行数自然递减（不越界：无行可撤报错）；
    旧版本数据行（prev_due 为空串，无快照语义）显式拒绝；
    撤销后触发掌握度重算（与评分路径对称）。
    """
    with DB_LOCK, db() as conn:
        last = conn.execute(
            "SELECT * FROM card_reviews WHERE card_id = ? AND undone = 0 "
            "ORDER BY id DESC LIMIT 1", (card_id,)).fetchone()
        if not last:
            raise ValueError("没有可撤销的评分记录")
        if not last["prev_due"]:
            raise ValueError("该评分记录无快照（旧版本数据），不可撤销")
        conn.execute(
            "UPDATE cards SET due_date = ?, interval_days = ?, repetition = ?, ease_factor = ?, "
            "state = ?, stability = ?, difficulty = ?, last_review = ? WHERE id = ?",
            (last["prev_due"], last["prev_interval"], last["prev_repetition"],
             last["prev_ease"], last["prev_state"], last["prev_stability"],
             last["prev_difficulty"], last["prev_last_review"], card_id))
        conn.execute("UPDATE card_reviews SET undone = 1 WHERE id = ?", (last["id"],))
    card = row("SELECT subject FROM cards WHERE id = ?", (card_id,))
    if card:
        try:
            graph.update_progress(card["subject"], force=True, entry_point="card_undo",
                                  evidence=f"撤销闪卡#{card_id}评分（评分{last['rating']}）")
        except Exception as exc:
            LOG.debug("撤销评分后图谱掌握度重算失败（可忽略）: %s", exc)
    return {"card_id": card_id, "restored_due": last["prev_due"],
            "undone_review_id": last["id"]}