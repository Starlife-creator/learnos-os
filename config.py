"""全局配置与路径常量。"""
from __future__ import annotations

import logging
import os
import re
import secrets
import sys
import zoneinfo
from datetime import date, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# ── 日志器（必须先于其它使用，避免 NameError）──
LOG = logging.getLogger("learnos")

# ── 时区（R2-8）──
# 「今天」是到期/连签/报告的全局锚点，此前各模块直接取进程本地日期：
# 打包版/计划任务以 UTC 或异地时区启动时，全体到期日会
# 整体平移一天。统一从 LEARNOS_TZ（缺省 Asia/Shanghai）取日期，进程
# 时区不再影响业务日期。名字非法时回退缺省并告警，不让配置错误拦启动。
TZ_NAME = os.environ.get("LEARNOS_TZ", "Asia/Shanghai").strip() or "Asia/Shanghai"
try:
    TZ = zoneinfo.ZoneInfo(TZ_NAME)
except Exception:
    LOG.warning("LEARNOS_TZ=%r 无法识别，回退 Asia/Shanghai", TZ_NAME)
    TZ_NAME = "Asia/Shanghai"
    TZ = zoneinfo.ZoneInfo(TZ_NAME)


def local_today() -> date:
    """业务意义上的「今天」（LEARNOS_TZ 时区日期），全局唯一入口。"""
    return datetime.now(TZ).date()

BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
STATIC_DIR = BUNDLE_ROOT / "static"
DB_PATH = Path(os.environ.get("LEARNOS_DB", APP_DIR / "learnos.db"))

# ── 网络配置（安全矩阵见 README「安全部署」）──
# 暴露控制三要素，职责互不重叠：
#   LEARNOS_HOST           控制监听地址（127.0.0.1 回环 / 0.0.0.0·局域网 IP 暴露）
#   LEARNOS_ALLOW_LAN      仅抑制"暴露但未显式放行"的启动警告，不改变任何鉴权行为
#   LEARNOS_API_TOKEN      暴露模式下的写操作 Bearer 令牌；暴露且缺失 → 拒绝启动（R2）
HOST = os.environ.get("LEARNOS_HOST", "127.0.0.1")
try:
    PORT = int(os.environ.get("LEARNOS_PORT", "8765"))
except ValueError:
    LOG.warning("LEARNOS_PORT 值无效，使用默认端口 8765")
    PORT = 8765

# 一次性本地导出令牌（§1.1/§16.6）：导出整库/错题库必须携带，
# 防止同机恶意网页跨源 fetch 整库。启动即生成，不落盘、不进日志。
# R1/R5：不再随 /api/bootstrap 回显，仅作 HMAC 签名密钥（challenge 用后即焚）；
# 可用 LEARNOS_EXPORT_TOKEN 固定以便跨重启稳定（否则每次启动换新）。
EXPORT_TOKEN = os.environ.get("LEARNOS_EXPORT_TOKEN", "") or secrets.token_hex(16)
ALLOW_LAN = os.environ.get("LEARNOS_ALLOW_LAN", "") == "1"

# 暴露态写鉴权令牌（R2）：当 HOST 非回环（服务器对网络开放）时，
# 所有写/删/还原/导出操作必须携带 `Authorization: Bearer <LEARNOS_API_TOKEN>`。
# 缺省为空 → 暴露模式启动即拒绝（杜绝「静默回退无认证」这一头号雷）。
API_TOKEN = os.environ.get("LEARNOS_API_TOKEN", "").strip()

# ── AI 配置（支持环境变量，优先级高于本地数据库）──
API_KEY_ENV = os.environ.get("LEARNOS_API_KEY", "").strip()
API_BASE_ENV = os.environ.get("LEARNOS_API_BASE", "").strip()
MODEL_ENV = os.environ.get("LEARNOS_MODEL", "").strip()

# 日志文件可用 LEARNOS_LOG 覆盖（测试指向 tests/.tmp/test.log，避免污染真实运行日志）
LOG_FILE = Path(os.environ.get("LEARNOS_LOG", "") or (APP_DIR / "learnos.log"))
MEDIA_DIR = APP_DIR / "media"


def safe_join(path: str, *, root: Path | None = None, require_file: bool = False,
              log_label: str = "路径") -> Path | None:
    """路径越界校验的唯一实现（R2-9 收敛，此前 rag/learn/handler_problems
    三份实现细节已分叉）。

    语义：空 → None；相对路径按 root 拼接、绝对路径直接解析；解析后
    必须仍位于 root 内，否则记日志并返回 None。root 缺省为调用时的
    APP_DIR（动态读取，测试重绑/打包重定位不失效）；require_file 时
    还须是已存在的文件。调用方特有的附加约束（如 media 前缀、反斜杠
    归一化）留在调用方预处理，本函数只管「拼接 + 围栏」。
    """
    raw = str(path or "").strip()
    if not raw:
        return None
    base = Path(root).resolve() if root is not None else Path(APP_DIR).resolve()
    fp = (base / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    try:
        fp.relative_to(base)
    except ValueError:
        LOG.warning("%s越界被拒: %s", log_label, raw)
        return None
    if require_file and not fp.is_file():
        return None
    return fp


# 已知密钥值精确脱敏注册表（P2 加固，形状正则的兜底）：
# 形状匹配只能盖住 sk-/Bearer/key= 等带可识别前缀的密钥；无前缀或自定义格式的
# 密钥混进异常串时会漏脱敏。这里按「已知密钥值本身」做精确子串替换。
# 模块加载时登记 API_TOKEN/EXPORT_TOKEN/API_KEY_ENV；AI 层解析出运行密钥后再追加。
_KNOWN_SECRETS = set()


def register_secret(value: str) -> None:
    """登记一个已知密钥值，供 SecretRedactor 精确脱敏（幂等；仅登记 >=8 字符）。"""
    v = (value or "").strip()
    if len(v) >= 8:
        _KNOWN_SECRETS.add(v)


for _s in (API_TOKEN, EXPORT_TOKEN, API_KEY_ENV):
    register_secret(_s)


class SecretRedactor(logging.Filter):
    """脱敏过滤器：遮蔽日志中的 API Key 等敏感片段（形状 + 已知值双保险）。"""

    _PATTERNS = [
        re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
        re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]{8,}"),
        re.compile(r"((?:api_)?key['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9_\-]{8,}"),
        re.compile(r"(token['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9_\-]{8,}"),
    ]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = str(record.getMessage())
        for pat in self._PATTERNS:
            msg = pat.sub(lambda m: m.group(1) + "***REDACTED***" if m.groups() else "***REDACTED***", msg)
        for secret in tuple(_KNOWN_SECRETS):
            if secret and secret in msg:
                msg = msg.replace(secret, "***REDACTED***")
        record.msg = msg
        record.args = ()
        return True


def setup_logging() -> None:
    """配置控制台 + 滚动文件日志，并统一脱敏。幂等。

    R2-16：级别可由 LEARNOS_LOG_LEVEL 覆盖（缺省 INFO，非法值回退）；
    格式含线程名与完整日期，多线程日志可按请求/线程追溯；文件轮转
    1 MB×3 → 5 MB×5，避免现场日志被过快冲掉。
    """
    if LOG.handlers:
        return
    level_name = os.environ.get("LEARNOS_LOG_LEVEL", "INFO").strip().upper() or "INFO"
    level = getattr(logging, level_name, None)
    if not isinstance(level, int):
        level = logging.INFO
    LOG.setLevel(level)
    LOG.propagate = False
    # Windows 控制台默认 GBK，强制 UTF-8 避免中文日志乱码
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(name)s [%(threadName)s]: %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    redactor = SecretRedactor()

    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    ch.addFilter(redactor)
    LOG.addHandler(ch)

    try:
        fh = RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        fh.addFilter(redactor)
        LOG.addHandler(fh)
    except OSError:
        # 文件不可写时不影响控制台日志
        pass


setup_logging()

SCHEMA = """
CREATE TABLE IF NOT EXISTS problems (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    course TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    my_attempt TEXT NOT NULL DEFAULT '',
    error_type TEXT NOT NULL DEFAULT '待诊断',
    mastery INTEGER NOT NULL DEFAULT 1,
    ease_factor REAL NOT NULL DEFAULT 2.5,
    repetition INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    starred INTEGER NOT NULL DEFAULT 0,
    error_path TEXT NOT NULL DEFAULT '',
    trap_note TEXT NOT NULL DEFAULT '',
    shortcut TEXT NOT NULL DEFAULT '',
    fix_action TEXT NOT NULL DEFAULT '',
    state INTEGER NOT NULL DEFAULT 0,
    stability REAL NOT NULL DEFAULT 0.0,
    difficulty REAL NOT NULL DEFAULT 0.0,
    tags TEXT NOT NULL DEFAULT '[]',
    tags_suggested TEXT NOT NULL DEFAULT '[]',
    tags_status TEXT NOT NULL DEFAULT '',
    variants TEXT NOT NULL DEFAULT '[]',
    -- 注意：这里是 CSV（'', ',1,7,'），不是 JSON。v10 误设为 '[]'（JSON 风格），
    -- 与全代码约定的两侧逗号 CSV 不兼容；新库已改为 ''，存量库由迁移 v31 清洗。
    -- 所有写入点必须走 graph.concept_csv()，且 INSERT 不得省略本列（见守卫测试）。
    concept_ids TEXT NOT NULL DEFAULT '',
    media_path TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS hints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    problem_id INTEGER NOT NULL,
    level INTEGER NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    problem_id INTEGER NOT NULL,
    due_date TEXT NOT NULL,
    interval_days INTEGER NOT NULL DEFAULT 1,
    completed INTEGER NOT NULL DEFAULT 0,
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS oral_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    transcript TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""

# D1（R4 合规）：密钥一律不落库。仅保存非敏感配置。
#
# 配置单一真相源（§16.3）：SETTINGS_SCHEMA 同时驱动默认值与写白名单，
# 消除 handler.py 中手写 allowed 集合与重复 coercion 逻辑。
# type 支持：str / int / float / bool / subject。
# subject 类型需要注册表校验（避免 config 反向依赖 db），由调用方传入 valid_subject_fn。
SETTINGS_SCHEMA: dict[str, dict[str, Any]] = {
    "api_base":         {"type": "str",   "default": "https://api.openai.com/v1"},
    "model":            {"type": "str",   "default": ""},
    "temperature":      {"type": "float", "min": 0.0, "max": 2.0, "default": "0.3"},
    "fast_model":       {"type": "str",   "default": ""},
    "heavy_model":      {"type": "str",   "default": ""},
    "vision_model":     {"type": "str",   "default": ""},
    # M8 可选向量检索：填写则启用（复用同一 AI 端点的 /v1/embeddings，零第三方依赖）；
    # 留空则 RAG 检索保持纯 BM25，向量化链路整体降级。
    "embedding_model":  {"type": "str",   "default": ""},
    "default_subject":  {"type": "subject", "default": "physics"},
    "hint_cache_enabled": {"type": "bool", "default": "1"},
    "daily_review_cap": {"type": "int",   "min": 0,   "max": 500, "default": "0"},
    "ai_context_tokens": {"type": "int",  "min": 4000, "max": 1_000_000, "default": "32000"},
    "allow_local_ai":   {"type": "bool",  "default": "1"},
    # 关闭 reasoner 思考模式（enable_thinking=false）：阿里云百炼等 DeepSeek 兼容端点，
    # 非流式请求必须关闭思考，否则报错/仅返回推理内容。默认关闭以适配 JSON 提取等结构化任务。
    "disable_thinking": {"type": "bool",  "default": "1"},
    # 模型单次输出 token 上限（自动约束各调用点 max_tokens，防越界/防截断）
    "max_output_tokens": {"type": "int",  "min": 512, "max": 32768, "default": "4096"},
    # M1 提示词缓存断点（可选，默认关）：仅 Anthropic 原生/兼容代理需要显式 cache_control；
    # DeepSeek/OpenAI 系对稳定前缀自动缓存，无需开启。端点拒绝该字段时由 call_ai 的
    # 400 剥离重试自动降级（去掉断点重发一次）。
    "prompt_cache_control": {"type": "bool", "default": "0"},
    # M6 结构化输出强制（可选，默认关）：对 JSON 产出的调用点下发
    # response_format={"type":"json_object"}，把「只返回 JSON」从提示词约束升级为协议约束。
    # 本地/严格 OpenAI 兼容端点不支持时由 400 剥离重试降级回纯提示词约束 + validate_object。
    "json_response_format": {"type": "bool", "default": "0"},
    # D3 回收站保留期（日）：删除快照过期后物理清理；0 = 永不自动清理
    "trash_retention_days": {"type": "int", "min": 0, "max": 365, "default": "3"},
}


def coerce_setting(key: str, raw_value: Any, valid_subject_fn=None) -> str:
    """按 SETTINGS_SCHEMA 校验并转换可落库的字符串值。

    - bool：空/0/false/off → "0"，其余 → "1"
    - int/float：越界 clamp 到 [min, max]；空/非法回退 schema 默认值
    - subject：传 valid_subject_fn 时经其归一化，否则原样（空回退默认）
    - str：去空格原样
    非法/未知 key 抛 ValueError（调用方捕获为 400）。
    """
    spec = SETTINGS_SCHEMA.get(key)
    if spec is None:
        raise ValueError(f"未知设置项: {key}")
    raw = "" if raw_value is None else str(raw_value).strip()
    t = spec["type"]
    if t == "bool":
        return "0" if raw in ("", "0", "false", "off", "False") else "1"
    if t == "int":
        try:
            v = int(raw or spec["default"])
        except (TypeError, ValueError):
            v = int(spec["default"])
        return str(max(spec.get("min", v), min(spec.get("max", v), v)))
    if t == "float":
        try:
            v = float(raw or spec["default"])
        except (TypeError, ValueError):
            v = float(spec["default"])
        return str(max(spec.get("min", v), min(spec.get("max", v), v)))
    if t == "subject":
        if valid_subject_fn is not None and raw:
            return valid_subject_fn(raw)
        return raw or spec["default"]
    return raw


# 由 schema 自动派生默认值（单一真相源）：新增设置项只需改 SETTINGS_SCHEMA。
DEFAULT_SETTINGS = {k: v["default"] for k, v in SETTINGS_SCHEMA.items()}
