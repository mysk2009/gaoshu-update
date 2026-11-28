# -*- coding: utf-8 -*-
"""知识点名称归一化：枚举名优先，别名表兜底。"""
import json
import os

from app.paths import DATA_DIR


ALIAS_PATH = os.path.join(DATA_DIR, "kp_aliases.json")
_PUNCTUATION = str.maketrans({
    "（": "(",
    "）": ")",
    "［": "[",
    "］": "]",
    "【": "[",
    "】": "]",
    "—": "-",
    "–": "-",
    "－": "-",
    "−": "-",
    "﹣": "-",
})


def _normalize_name(value):
    text = str(value or "").strip().translate(_PUNCTUATION)
    return " ".join(text.split())


def load_aliases():
    """读取别名表；文件不存在或不是对象时按空表处理。"""
    if not os.path.exists(ALIAS_PATH):
        return {}
    try:
        with open(ALIAS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    aliases = {}
    for source, target in data.items():
        source_name = _normalize_name(source)
        target_name = _normalize_name(target)
        if source_name and target_name:
            aliases[source_name] = target_name
    return aliases


def normalize_kp(name):
    """把输入名称归一为 knowledge_points.json 中的规范名称。"""
    normalized = _normalize_name(name)
    if not normalized:
        return None

    from app import db  # 延迟导入，避免 db 初始化时形成循环依赖

    canonical = {}
    for kp in db.load_kps():
        canonical.setdefault(_normalize_name(kp), kp)
    if normalized in canonical:
        return canonical[normalized]

    target = load_aliases().get(normalized)
    return canonical.get(target) if target else None
