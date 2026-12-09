"""JSON 容错解析的唯一实现（R2-17 收敛）。

此前全仓有十余处手写的 try: json.loads(...) except: 默认值 拷贝，
形状相近但细节各异。新代码解析 DB/AI 产出的 JSON 字段一律走这里；
存量中形状完全一致的已迁移，其余形状各异的（带后处理/不同异常面）
在各自模块保留并逐步收敛。
"""
from __future__ import annotations

import json
from typing import Any


def parse_json_loose(value: Any, default: Any = None) -> Any:
    """解析 JSON 串：空值或解析失败返回 default，否则返回解析结果。

    default 由调用点以字面量传入（每次调用新建），不存在共享可变
    默认值的别名问题。
    """
    if not value:
        return default
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default
