"""FSRS-6 调度适配层（A1）。

规则（R2）：vendored 依赖缺失时必须降级，主路径仅标准库。
- vendor/fsrs 目录存在 → 使用 FSRS-6 调度；
- 缺失/导入失败 → 回退 SM-2（review.compute_review），功能不中断。

P0 增强（2026-08-12）：
- 个性化参数训练：用本地复习历史训练 FSRS 21 参数（torch/pandas/tqdm
  可用时走官方 Optimizer；缺失时降级为纯标准库罗盘搜索拟合，
  见 _optimize_parameters_stdlib）→ data/fsrs_params.json；
- 目标保持率 desired_retention 可调（settings.fsrs_desired_retention，默认 0.9）；
- retrievability() 预测当前检索概率（遗忘预测可视化用）。

复习评分（rating 1-4）映射 FSRS Rating：
  1=Again 2=Hard 3=Good 4=Easy

状态持久化：problems.state/stability/difficulty 列（v6 迁移）。
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from config import APP_DIR, LOG, local_today
from db import now

_VENDOR_DIR = Path(__file__).resolve().parent / "vendor" / "fsrs"

try:
    if _VENDOR_DIR.exists():
        sys.path.insert(0, str(_VENDOR_DIR))
    from fsrs import Scheduler, Card, Rating  # type: ignore
    from fsrs.scheduler import DEFAULT_PARAMETERS  # type: ignore
    _FSRS_AVAILABLE = True
except Exception as exc:  # pragma: no cover - 降级路径
    _FSRS_AVAILABLE = False
    DEFAULT_PARAMETERS = None  # type: ignore[assignment]
    LOG.warning("FSRS vendored 依赖不可用，回退 SM-2: %s", exc)

_PARAM_FILE = APP_DIR / "data" / "fsrs_params.json"
_RETENTION_KEY = "fsrs_desired_retention"
# §16.2/§46.5C：训练门槛单一常量（消除 handler 与 train_parameters 两处重复），
# 并作为「高置信度」判定的样本基线。
FSRS_TRAIN_MIN_SAMPLES = 10


def confidence_for(sample_count: int) -> str:
    """§16.2 高置信度标记：训练结果携带，供 UI 提示个性化参数可信度。"""
    if sample_count >= 200:
        return "high"
    if sample_count >= 50:
        return "medium"
    if sample_count >= FSRS_TRAIN_MIN_SAMPLES:
        return "low"
    return "insufficient"


def _retention_key(subject: str = "") -> str:
    """§46.5C：学科分层保持率键。无学科 → 全局键；有学科 → 学科专属键（覆盖全局）。"""
    subject = (subject or "").strip()
    if not subject or subject == "physics":
        return _RETENTION_KEY
    return f"{_RETENTION_KEY}_{subject}"

_PARAM_CACHE: dict[str, object] | None = None
# R2-2：进程内单调递增的 card_id 源。vendor Card() 在未传 card_id 时会
# time.sleep(1ms) 防 id 碰撞，批量算 R 时被逐卡放大（万级 due_cards 9 秒，
# 其中 88% 是 sleep）；显式传唯一 id 即可绕开，本流程不持久化 card_id。
_CARD_ID_SEQ = itertools.count(1_700_000_000_000)


def _fresh_card_id() -> int:
    return next(_CARD_ID_SEQ)


_TRAIN_STATE: dict[str, object] = {"running": False, "result": None, "error": None}
_PARAM_LOCK = threading.Lock()  # C1c：保护 _PARAM_CACHE（双重检查，避免并发重复解析）
_TRAIN_LOCK = threading.Lock()  # 审计 M3：保护 _TRAIN_STATE 的检查-置位原子性


def _invalidate() -> None:
    global _PARAM_CACHE
    with _PARAM_LOCK:
        _PARAM_CACHE = None


def params_hash(params: list[float] | tuple[float, ...]) -> str:
    """F2 参数指纹：训练参数向量的稳定短哈希（12 位 hex）。

    同参数必同哈希；重训后参数变化则哈希变化——供评分日志（D1 fsrs_params_version）
    与审计回答「这次评分用的是哪版参数」。纯函数，无状态。
    """
    digest = hashlib.sha256(
        ",".join(f"{float(p):.6f}" for p in params).encode("ascii")).hexdigest()
    return digest[:12]


def _load_params() -> dict[str, object] | None:
    global _PARAM_CACHE
    if _PARAM_CACHE is not None:
        return _PARAM_CACHE
    with _PARAM_LOCK:  # 双重检查：避免并发首读时重复解析参数文件
        if _PARAM_CACHE is not None:
            return _PARAM_CACHE
        try:
            if _PARAM_FILE.is_file():
                data = json.loads(_PARAM_FILE.read_text("utf-8"))
                params = [float(x) for x in data.get("parameters", [])]
                if len(params) == len(DEFAULT_PARAMETERS):
                    _PARAM_CACHE = {
                        "parameters": params,
                        "trained_at": data.get("trained_at", ""),
                        # 旧文件无 params_hash 时按参数向量现算（确定性等价）
                        "params_hash": str(data.get("params_hash") or "") or params_hash(params),
                    }
                    return _PARAM_CACHE  # type: ignore[return-value]
        except Exception as exc:
            LOG.warning("FSRS 参数文件读取失败（用默认参数）: %s", exc)
        _PARAM_CACHE = None
        return None


# R2-4：保持率与 Scheduler 的进程内缓存。旧行为下每次算 R 都经
# _scheduler() → _desired_retention() → settings_dict() 全表扫一遍 settings
# 并新建 Scheduler（一次 due_cards 6000 卡 = 6001 条 SQL）。保持率的唯一
# 写入口是 set_desired_retention，它会主动失效这两个缓存；整表重写
# settings 的 backup 恢复/合并路径也挂了同一失效钩子；TTL 仅作兜底。
_RETENTION_TTL = 30.0
_RETENTION_CACHE: dict[str, tuple[float, float]] = {}  # subject -> (value, monotonic ts)
_SCHEDULER_CACHE: dict[tuple[str, float, tuple[float, ...]], Scheduler] = {}


def _invalidate_retention_cache() -> None:
    _RETENTION_CACHE.clear()
    _SCHEDULER_CACHE.clear()


def _desired_retention(subject: str = "") -> float:
    """§46.5C：学科分层保持率。学科有专属覆盖则用覆盖，否则回退全局，否则 0.9。

    settings 表不可用（如临时库未建表）时不得让异常穿透到调度层——
    否则 scheduler 会把 FSRS 整体静默降级为 SM-2（审计 M1）。此处捕获
    sqlite3.Error、落日志并回退默认 0.9，引擎保持 FSRS。
    """
    import sqlite3

    from db import settings_dict
    hit = _RETENTION_CACHE.get(subject)
    if hit is not None and time.monotonic() - hit[1] <= _RETENTION_TTL:
        return hit[0]
    key = _retention_key(subject)
    try:
        settings = settings_dict()
    except sqlite3.Error as exc:
        # 失败结果不入缓存：表恢复后下一次调用应立即重试。
        LOG.warning("FSRS 保持率读取失败（settings 不可用，用默认 0.9）: %s", exc)
        return 0.9
    try:
        value = float(settings.get(key, settings.get(_RETENTION_KEY, "0.9")))
    except (TypeError, ValueError):
        value = 0.9
    value = value if 0.75 <= value <= 0.97 else 0.9
    _RETENTION_CACHE[subject] = (value, time.monotonic())
    return value


def desired_retention(subject: str = "") -> float:
    """公开只读入口：当前生效的目标保持率（§46.5C 学科分层，默认 0.9）。

    `_desired_retention` 是调度内部用的，对外（如北极星指标）用这个，避免跨模块引用私有名。
    """
    return _desired_retention(subject)


def _scheduler(subject: str = "") -> Scheduler:
    params = DEFAULT_PARAMETERS
    trained = _load_params()
    if trained:
        params = trained["parameters"]  # type: ignore[assignment]
    # R2-1：正式放弃分钟级 learning/relearning steps。持久化层只有天粒度
    # （due 存日期串、无 step 列），vendor 的分钟级 steps 会被压成 +1 天且
    # step 重建恒为 0，导致新卡靠 Good 永远卡在 Learning 态无限循环。
    # 传空 steps 集后首评即进 Review 态，与天粒度持久化自洽。
    # R2-5：生产调度关闭 fuzz（与训练路径 _fsrs_log_loss 的口径一致）。
    # vendor 默认开 fuzz 会让同卡同评分的间隔随机漂移（实测 6–11 天），
    # 与「评分日志可重放/可审计」的设计目标冲突，回归测试也无法断言间隔。
    # R2-4：Scheduler 无状态（review_card 不回写自身），按
    # (学科, 保持率, 参数向量) 缓存复用，避免每卡重建。
    retention = _desired_retention(subject)
    cache_key = (subject, retention, tuple(float(p) for p in params))
    cached = _SCHEDULER_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        scheduler = Scheduler(parameters=params, desired_retention=retention,
                              learning_steps=(), relearning_steps=(), enable_fuzzing=False)
    except Exception as exc:
        LOG.warning("FSRS 参数校验失败（用默认）: %s", exc)
        scheduler = Scheduler(desired_retention=retention,
                              learning_steps=(), relearning_steps=(), enable_fuzzing=False)
        # R3 审计：降级出的默认参数 Scheduler 不能存在训练参数的键下，
        # 否则参数文件修好后同一进程仍会命中这台降级调度器。改存默认键。
        cache_key = (subject, retention,
                     tuple(float(p) for p in DEFAULT_PARAMETERS))
    _SCHEDULER_CACHE[cache_key] = scheduler
    return scheduler


@dataclass
class FsrsState:
    """可持久化的 FSRS 卡状态（对应 problems 表列）。"""
    state: int
    stability: float
    difficulty: float
    due: str
    last_review: str
    elapsed_days: int
    scheduled_days: int


def fsrs_available() -> bool:
    return _FSRS_AVAILABLE


def _state_to_card(
    state: int,
    stability: float,
    difficulty: float,
    prev_interval: int,
) -> Card:
    """从持久化状态重建 Card；无历史时按已学间隔估算。"""
    card = Card(card_id=_fresh_card_id())  # R2-2：显式 id 绕开 vendor sleep
    if state > 0:
        card.state = state
        card.stability = stability or max(prev_interval * 0.6, 1.0)
        card.difficulty = difficulty
    elif prev_interval > 1:
        card.state = 1  # Learning
        card.stability = max(prev_interval * 0.6, 1.0)
    return card


def compute_fsrs_review(
    rating: int,
    prev_interval: int,
    state: int = 0,
    stability: float = 0.0,
    difficulty: float = 0.0,
    today: date | None = None,
    subject: str = "",
    last_review: str = "",
) -> FsrsState:
    """FSRS-6 调度。返回下一次复习状态（供 problems 表持久化）。
    subject 用于 §46.5C 学科分层保持率（无则全局）。
    last_review（ISO 日期，可选）：上次复习日期，FSRS 据此计算真实检索率 R 来更新稳定性；
    不传时对已有记忆态的卡按「准时复习」估算（today - prev_interval）。
    """
    today = today or local_today()
    card = _state_to_card(state, stability, difficulty, prev_interval)
    scheduler = _scheduler(subject)
    review_dt = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
    # 修复：此前从不设置 card.last_review，FSRS 视检索率 R=0，每次复习都按「已遗忘」更新稳定性。
    # 有上次复习日期则用真实值；否则对已有记忆态的卡按「准时复习」估算（今天 - 上次间隔）。
    if card.stability:  # 全新卡（stability=None）无「上次复习」
        last_dt = None
        if last_review:
            try:
                last_dt = datetime.combine(date.fromisoformat(str(last_review)[:10]),
                                           datetime.min.time(), tzinfo=timezone.utc)
            except (ValueError, TypeError):
                last_dt = None
        if last_dt is None:
            last_dt = review_dt - timedelta(days=max(1, int(prev_interval or 1)))
        if last_dt is not None:
            card.last_review = min(last_dt, review_dt)
    updated, _log = scheduler.review_card(
        card,
        Rating(rating),
        review_datetime=review_dt,
        review_duration=0,
    )
    due = updated.due
    scheduled = max(1, (due.date() - today).days)
    try:
        elapsed = max(0, (today - date.fromisoformat(last_review)).days) if last_review else 0
    except (ValueError, TypeError):
        elapsed = 0
    return FsrsState(
        state=int(updated.state),
        stability=round(updated.stability, 3),
        difficulty=round(updated.difficulty, 3),
        due=due.date().isoformat(),
        last_review=today.isoformat(),
        elapsed_days=elapsed,
        scheduled_days=scheduled,
    )


def retrievability(
    prev_interval: int,
    state: int = 0,
    stability: float = 0.0,
    difficulty: float = 0.0,
    last_review: str = "",
    current: date | None = None,
    subject: str = "",
) -> float:
    """P0：预测该卡今天的检索概率 R（0-1）。无 FSRS → 用 SM-2 间隔近似。
    subject 用于 §46.5C 学科分层保持率。
    """
    current = current or local_today()
    if not _FSRS_AVAILABLE:
        return 0.0
    try:
        card = _state_to_card(state, stability, difficulty, prev_interval)
        ref = last_review or current.isoformat()
        ref_dt = datetime.fromisoformat(ref)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        card.last_review = ref_dt
        now_dt = datetime.combine(current, datetime.min.time(), tzinfo=timezone.utc)
        return round(float(_scheduler(subject).get_card_retrievability(card, now_dt)), 4)
    except Exception:
        return 0.0


# B6 P2-1：熟悉度词表 — 把 0-1 的 retrievability 翻成 4 档可懂文本（Space CLI 风格）。
# 阈值固定：复习曲线告诉我们 R<0.5 已大概率遗忘，R>=0.9 处于「自动调取」区间。
# 返回纯英文键，前端用 i18n 翻成本地化词。
FAM_HAZY = "hazy"          # R < 0.5  大概率忘了
FAM_SHAKY = "shaky"        # 0.5 ≤ R < 0.75  能想起来但不稳
FAM_FAMILIAR = "familiar"   # 0.75 ≤ R < 0.9  想起较快
FAM_SOLID = "solid"        # R ≥ 0.9  牢固


def familiarity_label(R: float) -> str:
    """把 R（retrievability，0-1）翻成 4 档熟悉度键。越界值也安全返回。

    前端用 `t('fsrs.fam' + label.capitalize())` 渲染本地化词（如「模糊/生疏/熟悉/牢固」）。

    注意：NaN 与任何值比较都是 False → 必须显式拦截，否则会一路掉进最后分支
    返回 solid（看似最熟实则未定义）。
    """
    if R is None:
        return FAM_HAZY
    try:
        v = float(R)
    except (TypeError, ValueError):
        return FAM_HAZY
    import math
    if math.isnan(v) or v < 0.5:
        return FAM_HAZY
    if v < 0.75:
        return FAM_SHAKY
    if v < 0.9:
        return FAM_FAMILIAR
    return FAM_SOLID


def next_interval_days(
    rating: int,
    prev_interval: int,
    state: int = 0,
    stability: float = 0.0,
    difficulty: float = 0.0,
    today: date | None = None,
) -> int:
    """统一入口：FSRS 可用时用 FSRS，否则回退 SM-2 的间隔计算。"""
    if _FSRS_AVAILABLE:
        try:
            fs = compute_fsrs_review(rating, prev_interval, state, stability, difficulty, today)
            return max(1, fs.scheduled_days)
        except Exception as exc:
            LOG.warning("FSRS 调度异常，回退 SM-2: %s", exc)
    from review import compute_review
    return max(1, compute_review(rating, prev_interval, 2.5, 0).interval_days)


def current_params_hash() -> str:
    """当前生效参数的指纹（default 参数返回空串）——评分日志落库用（D1 fsrs_params_version）。"""
    trained = _load_params()
    return str(trained["params_hash"]) if trained else ""


def fsrs_status() -> dict[str, object]:
    """P0：调度与训练状态（设置页 FSRS 卡 + 遗忘预测）。"""
    trained = _load_params()
    status: dict[str, object] = {
        "available": _FSRS_AVAILABLE,
        "params_source": "trained" if trained else "default",
        "trained_at": str(trained["trained_at"]) if trained else "",
        # F2：参数指纹（default 参数无指纹；trained 必有）——界面/日志可追溯「哪版参数」
        "params_hash": str(trained["params_hash"]) if trained else "",
        "desired_retention": _desired_retention(),
        "training": bool(_TRAIN_STATE["running"]),
        "sample_count": 0,
    }
    if _TRAIN_STATE["result"]:
        status["last_train"] = _TRAIN_STATE["result"]
        status["sample_count"] = int(_TRAIN_STATE["result"]["sample_count"])
    if _TRAIN_STATE["error"]:
        status["train_error"] = _TRAIN_STATE["error"]
    status["per_subject_retentions"] = per_subject_retentions()  # §46.5C 学科分层
    status["min_train_samples"] = FSRS_TRAIN_MIN_SAMPLES  # §16.2 单一门槛常量
    return status


def set_desired_retention(value: float, subject: str = "") -> bool:
    """P0：设置目标保持率（0.75-0.97），写 settings 表。
    subject 非空时为该学科设置专属保持率（§46.5C 学科分层），空则设全局。
    """
    try:
        value = float(value)
    except (TypeError, ValueError):
        return False
    if not (0.75 <= value <= 0.97):
        return False
    from db import DB_LOCK, db
    with DB_LOCK, db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                     (_retention_key(subject), str(round(value, 2))))
    _invalidate_retention_cache()  # R2-4：写入口主动失效缓存，改后立即生效
    return True


def per_subject_retentions() -> dict[str, float]:
    """§46.5C：返回所有已设置学科专属保持率的学科及其值（含全局）。"""
    from db import settings_dict
    out: dict[str, float] = {}
    for k, v in settings_dict().items():
        if k == _RETENTION_KEY or k.startswith(_RETENTION_KEY + "_"):
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                pass
    return out


def _fsrs_log_loss(params: list[float],
                    sequences: list[list[tuple[int, datetime]]],
                    desired_retention: float) -> float:
    """用给定参数重放全部复习序列，计算二元对数损失（FSRS 训练目标）。

    第 i>0 次复习的预测值 = 复习前一刻的 retrievability；
    结果 y = 1（rating 非 Again）/ 0（Again）。
    """
    scheduler = Scheduler(parameters=list(params),
                          desired_retention=desired_retention,
                          enable_fuzzing=False)
    total, count = 0.0, 0
    for seq in sequences:
        card = Card(card_id=_fresh_card_id())  # R2-2：同上，绕开 vendor sleep
        for idx, (rating, dt) in enumerate(seq):
            if idx > 0:
                p = scheduler.get_card_retrievability(card, dt)
                p = min(max(p, 1e-7), 1.0 - 1e-7)
                y = 0.0 if rating == int(Rating.Again) else 1.0
                total += -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
                count += 1
            card, _ = scheduler.review_card(card, Rating(rating), dt)
    return total / count if count else float("inf")


def _optimize_parameters_stdlib(
    reviews: list[tuple[int, int, str]],
) -> tuple[bool, dict[str, object]]:
    """纯标准库 FSRS 参数拟合（审计 P1-4：torch 优化器的零依赖降级实现）。

    罗盘搜索（coordinate pattern search）：逐参数 ±步长试探、保留使
    重放对数损失下降的移动，无改进则步长减半。参数全程裁剪在官方
    上下限内。返回 (True, {"parameters": [...], "loss_before":…,
    "loss_after":…, "events":…}) 或 (False, {"reason":…})。
    """
    from fsrs.scheduler import LOWER_BOUNDS_PARAMETERS, UPPER_BOUNDS_PARAMETERS  # type: ignore

    by_card: dict[int, list[tuple[int, datetime]]] = {}
    for card_id, rating, ts in reviews:
        try:
            dt = datetime.fromisoformat(str(ts))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        by_card.setdefault(int(card_id), []).append((int(rating), dt))
    sequences = [sorted(v) for v in by_card.values() if len(v) >= 2]
    n_events = sum(len(s) - 1 for s in sequences)
    if n_events < FSRS_TRAIN_MIN_SAMPLES:
        return False, {"reason": "有效复习事件不足（需 ≥%d，当前 %d）"
                       % (FSRS_TRAIN_MIN_SAMPLES, n_events),
                       "sample_count": len(reviews)}
    retention = _desired_retention()
    params = [float(p) for p in DEFAULT_PARAMETERS]
    lower = [float(x) for x in LOWER_BOUNDS_PARAMETERS]
    upper = [float(x) for x in UPPER_BOUNDS_PARAMETERS]
    best = _fsrs_log_loss(params, sequences, retention)
    loss_before = best
    deltas = [(u - l) * 0.1 for l, u in zip(lower, upper)]
    min_deltas = [(u - l) * 0.0005 for l, u in zip(lower, upper)]
    sweeps = 0
    while sweeps < 12 and any(d > m for d, m in zip(deltas, min_deltas)):
        improved = False
        for i in range(len(params)):
            for sign in (1.0, -1.0):
                trial = list(params)
                trial[i] = min(max(params[i] + sign * deltas[i], lower[i]), upper[i])
                if trial[i] == params[i]:
                    continue
                loss = _fsrs_log_loss(trial, sequences, retention)
                if loss < best - 1e-9:
                    params, best = trial, loss
                    improved = True
                    break
        if not improved:
            deltas = [d / 2.0 for d in deltas]
        sweeps += 1
    LOG.info("FSRS 标准库拟合完成: 事件=%d 对数损失 %.4f → %.4f（%d 轮）",
             n_events, loss_before, best, sweeps)
    return True, {"parameters": params, "loss_before": round(loss_before, 4),
                  "loss_after": round(best, 4), "events": n_events}


def train_parameters(
    reviews: list[tuple[int, int, str]],
) -> tuple[bool, dict[str, object]]:
    """P0：用本地复习历史训练个性化参数。

    reviews: [(card_id, rating(1-4), iso_datetime)]，按卡分组即为训练序列。
    torch/pandas/tqdm 可用时走官方 Optimizer；缺失时降级为纯标准库
    拟合（_optimize_parameters_stdlib）。成功写 data/fsrs_params.json。
    """
    if not _FSRS_AVAILABLE:
        return False, {"reason": "FSRS 未启用（vendor 缺失）"}
    # §16.2 样本不足应在依赖检查前先行判定（这是数据量问题，与 torch 是否安装无关）
    if len(reviews) < FSRS_TRAIN_MIN_SAMPLES:
        return False, {"reason": "复习记录不足（需 ≥%d 条，当前 %d 条）" % (FSRS_TRAIN_MIN_SAMPLES, len(reviews)),
                       "sample_count": len(reviews),
                       "confidence": confidence_for(len(reviews))}
    torch_ok = True
    try:
        from fsrs.optimizer import Optimizer  # type: ignore
        from fsrs.review_log import ReviewLog  # type: ignore
        import torch  # noqa: F401
        import pandas  # noqa: F401
        import tqdm  # noqa: F401
    except ImportError:
        torch_ok = False
    engine = "torch"
    sample_count = len(reviews)
    if torch_ok:
        logs = []
        for card_id, rating, ts in reviews:
            try:
                dt = datetime.fromisoformat(str(ts))
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            logs.append(ReviewLog(card_id=card_id, rating=Rating(int(rating)),
                                  review_datetime=dt, review_duration=0))
        if len(logs) < FSRS_TRAIN_MIN_SAMPLES:
            return False, {"reason": "复习记录不足（需 ≥%d 条，当前 %d 条）" % (FSRS_TRAIN_MIN_SAMPLES, len(logs)),
                           "sample_count": len(logs),
                           "confidence": confidence_for(len(logs))}
        sample_count = len(logs)
        try:
            optimizer = Optimizer(logs)
            params = optimizer.compute_optimal_parameters(verbose=False)
        except Exception as exc:  # torch 路径各种数值异常
            return False, {"reason": "训练失败：%s" % str(exc).splitlines()[0][:120]}
    else:
        engine = "stdlib"
        ok, payload = _optimize_parameters_stdlib(reviews)
        if not ok:
            return False, payload
        params = payload["parameters"]  # type: ignore[assignment]
    from fsrs.scheduler import LOWER_BOUNDS_PARAMETERS, UPPER_BOUNDS_PARAMETERS  # type: ignore
    if not all(lb <= p <= ub for p, lb, ub in zip(params, LOWER_BOUNDS_PARAMETERS, UPPER_BOUNDS_PARAMETERS)):
        return False, {"reason": "训练参数越界，已丢弃（保留默认参数）"}
    try:
        _PARAM_FILE.parent.mkdir(parents=True, exist_ok=True)
        rounded = [round(float(p), 6) for p in params]
        tmp = _PARAM_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "parameters": rounded,
            "trained_at": now(),
            # F2 参数指纹：落盘自描述，重训前后哈希可对照
            "params_hash": params_hash(rounded),
        }, ensure_ascii=False), "utf-8")
        os.replace(tmp, _PARAM_FILE)
    except OSError as exc:
        return False, {"reason": "参数写入失败：%s" % exc}
    _invalidate()
    return True, {"sample_count": sample_count, "trained_at": now(),
                  "confidence": confidence_for(sample_count),
                  "engine": engine,
                  "params_hash": params_hash([round(float(p), 6) for p in params])}  # §16.2 高置信度标记


def train_async(reviews: list[tuple[int, int, str]]) -> bool:
    """后台线程训练（不阻塞 HTTP 请求）。已在训练 → False。

    审计 M3：running 标志原先在子线程内才置位，两个并发请求可同时通过
    检查、各起一条训练线程互相覆盖。改为在调用线程内加锁原子地
    检查+置位，子线程只负责收尾。
    """
    with _TRAIN_LOCK:
        if _TRAIN_STATE["running"]:
            return False
        _TRAIN_STATE["running"] = True
        _TRAIN_STATE["result"] = None
        _TRAIN_STATE["error"] = None

    def _run() -> None:
        try:
            ok, payload = train_parameters(reviews)
            with _TRAIN_LOCK:
                if ok:
                    _TRAIN_STATE["result"] = payload
                else:
                    _TRAIN_STATE["error"] = payload
        except Exception as exc:
            # train_parameters 预期返回 (bool, payload)，但未预料的异常旧
            # 实现会让 error/result 都为空——状态页只显示「没在训练」，
            # 用户无从知道训练已崩（R3 审计）。
            LOG.warning("FSRS 训练线程异常: %s", exc)
            with _TRAIN_LOCK:
                _TRAIN_STATE["error"] = {"reason": f"训练异常：{exc}"}
        finally:
            with _TRAIN_LOCK:
                _TRAIN_STATE["running"] = False

    threading.Thread(target=_run, daemon=True).start()
    return True


def optimal_retention(stabilities: list[float], n_total: int,
                      seconds_per_review: float = 30.0, subject: str = "") -> dict[str, object]:
    """CMRR 式最优保持率估算（FSRS wiki The Optimal Retention 思路的解析近似）。

    用你自己的卡量与平均稳定度，遍历候选保持率 R：
      - FSRS 遗忘曲线 R(t)=(1+FACTOR·t/S)^DECAY（DECAY=-0.5, FACTOR=19/81）
        反解间隔 t = S·(R^-2-1)·81/19
      - 稳态每日复习量 ≈ 卡量 / 平均间隔
      - 效率 = R / 每日复习量（单位工作量的记忆量），取最大者为推荐值
    纯估算（假设每题复习耗时固定、卡池规模稳定），供决策参考而非精确承诺。
    subject 用于 §46.5C 以学科专属保持率为当前基准。
    """
    active = [s for s in stabilities if s and s > 0]
    n = n_total
    assumed = False
    avg_s = sum(active) / len(active) if active else 0.0
    if avg_s <= 0:
        avg_s = 5.0  # 无 FSRS 历史时的默认稳定度假设
        assumed = True
    points = []
    best = None
    r = 0.75
    while r <= 0.9501:
        interval = max(1.0, avg_s * (r ** -2 - 1) * 81.0 / 19.0)
        daily = n / interval
        minutes = daily * seconds_per_review / 60.0
        eff = r / daily if daily > 0 else 0.0
        points.append({"retention": round(r, 2), "interval_days": round(interval, 1),
                       "daily_reviews": round(daily, 1), "minutes": round(minutes, 1),
                       "efficiency": round(eff, 5)})
        if best is None or eff > best["efficiency"]:
            best = points[-1]
        r += 0.05
    return {
        "has_data": len(active) >= 5 and n >= 5,
        "assumed_stability": assumed,
        "n_items": n,
        "avg_stability": round(avg_s, 2),
        "current": _desired_retention(subject),
        "recommended": best["retention"] if best else 0.9,
        "points": points,
        "note": "估算假设：卡池规模稳定、每题复习耗时固定 30 秒；仅供参考。",
    }


def reset_parameters() -> bool:
    """P0：清除个性化参数，回默认。"""
    try:
        if _PARAM_FILE.is_file():
            _PARAM_FILE.unlink()
    except OSError:
        return False
    _invalidate()
    return True
