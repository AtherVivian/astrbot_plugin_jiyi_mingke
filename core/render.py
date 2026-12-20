"""展示层：按阶段把记忆渲染成不同粒度，并做轻量检索打分。"""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .store import STAGE_DUSTY, STAGE_LATER, STAGE_NEW, STAGE_OLD, Memory

STAGE_FACTOR = {STAGE_NEW: 1.2, STAGE_LATER: 1.0, STAGE_OLD: 0.6, STAGE_DUSTY: 0.3}


def period_of_day(hour: int) -> str:
    if 5 <= hour < 11:
        return "早上"
    if 11 <= hour < 14:
        return "中午"
    if 14 <= hour < 18:
        return "下午"
    if 18 <= hour < 23:
        return "晚上"
    return "深夜"


def fuzzy_ago(ts: float, now: float) -> str:
    days = (now - ts) / 86400
    if days < 2:
        return "前不久"
    if days < 6:
        return "前几天"
    if days < 14:
        return "上个星期"
    if days < 30:
        return "几个星期前"
    if days < 60:
        return "上个月"
    if days < 365:
        return "几个月前"
    return "很久以前"


def render(m: Memory, tz: ZoneInfo, now: float) -> str:
    dt = datetime.fromtimestamp(m.utc_ts, tz)
    core = "【核心】" if m.is_core else ""
    if m.stage == STAGE_NEW:
        # 新记忆：Timestamp - <详细记忆>
        return f"{core}{dt:%Y-%m-%d %H:%M} - {m.detail}"
    if m.stage == STAGE_LATER or m.is_core:
        # 后记忆：Date（早中晚） - <大致过程> - <重要因素>
        return f"{core}{dt.month}月{dt.day}日{period_of_day(dt.hour)} - {m.process or m.detail[:80]} - {m.factors}"
    if m.stage == STAGE_OLD:
        # 旧记忆：大致日期 - <重要因素>
        return f"{fuzzy_ago(m.utc_ts, now)} - {m.factors}"
    if m.stage == STAGE_DUSTY:
        return f"很久以前，隐约记得 - {m.factors}"
    return ""


_WORD_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def tokens(text: str) -> set[str]:
    """中文用字二元组，英文/数字用整词。"""
    parts = _WORD_RE.findall(text.lower())
    out: set[str] = set()
    han = [p for p in parts if len(p) == 1 and "\u4e00" <= p <= "\u9fff"]
    out.update(p for p in parts if not (len(p) == 1 and "\u4e00" <= p <= "\u9fff"))
    out.update(a + b for a, b in zip(han, han[1:]))
    if len(han) == 1:
        out.add(han[0])
    return out


def score(query_tokens: set[str], m: Memory) -> float:
    if not query_tokens:
        return 0.0
    text = " ".join((m.detail, m.process, m.factors, " ".join(m.tags)))
    mt = tokens(text)
    overlap = len(query_tokens & mt)
    if overlap == 0:
        return 0.0
    stage = 1.5 if m.is_core else STAGE_FACTOR.get(m.stage, 0)
    return overlap * stage * (1 + (m.weight or 3) / 10)
