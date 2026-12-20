"""“记忆回廊”页面的后端 Web API。

前端通过 AstrBot Bridge 调用（endpoint 不带插件名）：
    GET  memories?tab=corridor|core       记忆片段列表
    GET  memory/<id>                       记忆解析详情
    POST memory/<id>/position {x, y}       保存拖拽位置
    POST memory/<id>/develop               让 AI 生成“显影”（印象文字 + 印象画）
    POST memory/<id>/develop/upload        上传照片作为显影（multipart，字段 file）
    POST memory/<id>/develop/clear         清除显影
    GET  settings                          插件设置 + 可选模型列表
    POST settings {key, value}             实时保存单个设置项
"""

from __future__ import annotations

import base64
import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from astrbot.api import logger
from astrbot.api.web import PluginUploadFile, error_response, json_response, request

from .render import fuzzy_ago, period_of_day
from .store import STAGE_DUSTY, STAGE_FORGOTTEN, STAGE_LATER, STAGE_NAMES, STAGE_NEW, STAGE_OLD, Memory

if TYPE_CHECKING:
    from ..main import JiyiMingke

EMOTIONS = ["喜", "怒", "哀", "惧", "爱", "恶", "欲"]
IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024

# 设置页展示顺序与说明（与 _conf_schema.json 对应）
SETTINGS_ORDER = [
    ("adjudicator_provider", "记忆权重评定模型", "provider", "留空使用当前默认对话模型。检测到《三魂-七魄》时此项无效，改由 βL 裁定。"),
    ("timezone", "时区", "string", ""),
    ("new_memory_hours", "新记忆保存时长", "float", ""),
    ("capture_chat", "自动把每轮对话记成新记忆", "bool", ""),
    ("recall_limit", "每轮对话注入的相关记忆条数", "int", ""),
    ("mention_extend_ratio", "被重新提及时，倒计时延长的比例", "float", ""),
    ("consolidate_interval_minutes", "记忆整合检查间隔", "int", ""),
    ("consolidate_batch", "每次交给模型裁定的记忆条数", "int", ""),
]
SETTING_LIMITS = {
    "new_memory_hours": (0.1, 24),
    "recall_limit": (0, 50),
    "core_inject_limit": (0, 50),
    "mention_extend_ratio": (0, 5),
    "consolidate_interval_minutes": (1, 1440),
    "consolidate_batch": (1, 50),
}
SETTING_UNITS = {"new_memory_hours": "小时", "consolidate_interval_minutes": "分钟", "recall_limit": "条", "consolidate_batch": "条"}

_SVG_BAD = [
    re.compile(r"<script\b.*?</script\s*>", re.I | re.S),
    re.compile(r"<script\b[^>]*/>", re.I),
    re.compile(r"<foreignObject\b.*?</foreignObject\s*>", re.I | re.S),
    re.compile(r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.I),
    re.compile(r"\s(?:xlink:)?href\s*=\s*(\"(?!#)[^\"]*\"|'(?!#)[^']*')", re.I),
    re.compile(r"<!DOCTYPE[^>]*>|<!ENTITY[^>]*>", re.I),
]


def sanitize_svg(svg: str) -> str:
    """只保留纯绘图内容：去掉脚本、事件属性、外链和实体声明。"""
    if not isinstance(svg, str):
        return ""
    m = re.search(r"<svg\b.*</svg\s*>", svg, re.I | re.S)
    if not m:
        return ""
    svg = m.group(0)
    for pat in _SVG_BAD:
        svg = pat.sub("", svg)
    if "xmlns=" not in svg[:200]:
        svg = svg.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    return svg[:80_000]


class CorridorApi:
    def __init__(self, plugin: "JiyiMingke", plugin_name: str, image_dir: Path):
        self.p = plugin
        self.name = plugin_name
        self.image_dir = image_dir
        image_dir.mkdir(parents=True, exist_ok=True)

    def register(self) -> None:
        reg = self.p.context.register_web_api
        n = self.name
        reg(f"/{n}/memories", self.list_memories, ["GET"], "记忆回廊：记忆片段列表")
        reg(f"/{n}/memory/<event_id>", self.get_memory, ["GET"], "记忆回廊：记忆解析")
        reg(f"/{n}/memory/<event_id>/position", self.set_position, ["POST"], "记忆回廊：保存片段位置")
        reg(f"/{n}/memory/<event_id>/develop", self.develop, ["POST"], "记忆回廊：AI 显影")
        reg(f"/{n}/memory/<event_id>/develop/upload", self.develop_upload, ["POST"], "记忆回廊：上传显影照片")
        reg(f"/{n}/memory/<event_id>/develop/clear", self.develop_clear, ["POST"], "记忆回廊：清除显影")
        reg(f"/{n}/settings", self.get_settings, ["GET"], "记忆回廊：读取设置")
        reg(f"/{n}/settings", self.save_setting, ["POST"], "记忆回廊：实时保存设置")

    # ---------- 渲染 ----------
    def _title(self, m: Memory) -> str:
        if m.title:
            return m.title
        src = m.factors.split(",")[0] if m.factors else (m.process or m.detail)
        src = re.sub(r"\s+", " ", src or "").strip()
        src = re.sub(r"^.{0,12}?对我说：", "", src)
        return (src[:8] + ("…" if len(src) > 8 else "")) or "无题"

    def _when(self, m: Memory, now: float) -> str:
        dt = datetime.fromtimestamp(m.utc_ts, self.p.tz)
        if m.stage == STAGE_NEW:
            return f"{dt.year}年{dt.month}月{dt.day}日 {dt:%H:%M}"
        if m.stage == STAGE_LATER or m.is_core:
            return f"{dt.year}年{dt.month}月{dt.day}日，{period_of_day(dt.hour)}"
        if m.stage == STAGE_OLD:
            return fuzzy_ago(m.utc_ts, now)
        return "很久以前"

    def _recollection(self, m: Memory) -> str:
        """越旧越模糊：按阶段决定能“想起”多少。"""
        if m.stage == STAGE_NEW:
            return m.detail
        if m.stage == STAGE_LATER or m.is_core:
            return m.process or m.detail[:200]
        if m.stage == STAGE_OLD:
            return f"只记得：{m.factors}" if m.factors else "细节已经想不起来了。"
        if m.stage == STAGE_DUSTY:
            return f"隐约记得……{m.factors}" if m.factors else "落满了灰。"
        return ""

    def _brief(self, m: Memory, now: float) -> dict:
        return {
            "id": m.event_id,
            "title": self._title(m),
            "stage": m.stage,
            "stage_name": "核心记忆" if m.is_core else STAGE_NAMES[m.stage],
            "weight": m.weight,
            "is_core": m.is_core,
            "ts": m.utc_ts,
            "when": self._when(m, now),
            "x": m.pos_x,
            "y": m.pos_y,
            "developed": bool(m.develop_image or m.develop_svg or m.develop_text),
        }

    def _image_data_url(self, m: Memory) -> str:
        if m.develop_image:
            path = self.image_dir / Path(m.develop_image).name
            if path.is_file():
                ext = path.suffix.lower()
                mime = next((k for k, v in IMAGE_TYPES.items() if v == ext), "image/png")
                return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()
        if m.develop_svg:
            return "data:image/svg+xml;base64," + base64.b64encode(m.develop_svg.encode("utf-8")).decode()
        return ""

    def _detail(self, m: Memory) -> dict:
        now = time.time()
        emo = m.emotions or {}
        return {
            **self._brief(m, now),
            "recollection": self._recollection(m),
            "thought": m.thought,
            "factors": m.factors,
            "source": m.source_model,
            "mentions": m.mention_count,
            "emotions": [{"name": e, "delta": emo.get(e)} for e in EMOTIONS],
            "develop_text": m.develop_text,
            "develop_image": self._image_data_url(m),
            "develop_kind": "photo" if m.develop_image else ("ai" if m.develop_svg else ""),
            "can_develop": m.stage in (STAGE_NEW, STAGE_LATER) or m.is_core,
        }

    async def _load(self, event_id: str) -> Memory | None:
        if not re.fullmatch(r"[0-9a-f]{32}", event_id or ""):
            return None
        m = await self.p.store.get(event_id)
        return m if m and m.stage != STAGE_FORGOTTEN else None

    # ---------- handlers ----------
    async def list_memories(self):
        tab = request.query.get("tab", "corridor")
        now = time.time()
        if tab == "core":
            rows = await self.p.store.query(
                "SELECT * FROM memories WHERE is_core = 1 AND stage != ? ORDER BY utc_ts DESC LIMIT 200",
                (STAGE_FORGOTTEN,),
            )
        else:
            rows = await self.p.store.query(
                "SELECT * FROM memories WHERE is_core = 0 AND stage != ? ORDER BY utc_ts DESC LIMIT 200",
                (STAGE_FORGOTTEN,),
            )
        return json_response({"items": [self._brief(m, now) for m in rows], "linked": bool(self.p._soul())})

    async def get_memory(self, event_id: str):
        m = await self._load(event_id)
        if not m:
            return error_response("这段记忆已经找不到了", status_code=404)
        return json_response({"memory": self._detail(m)})

    async def set_position(self, event_id: str):
        body = await request.json(default={})
        try:
            x = max(-5000.0, min(20000.0, float(body.get("x"))))
            y = max(-5000.0, min(20000.0, float(body.get("y"))))
        except (TypeError, ValueError):
            return error_response("坐标无效", status_code=400)
        if not await self._load(event_id):
            return error_response("记忆不存在", status_code=404)
        await self.p.store.update_fields(event_id, pos_x=x, pos_y=y)
        return json_response({"saved": True})

    async def develop(self, event_id: str):
        m = await self._load(event_id)
        if not m:
            return error_response("记忆不存在", status_code=404)
        if not (m.stage in (STAGE_NEW, STAGE_LATER) or m.is_core):
            return error_response("这段记忆太模糊了，显影不出来", status_code=400)
        result = await self.p.generate_impression(m)
        if not result:
            return error_response("显影失败：没有可用的模型，或模型没有给出有效的画面", status_code=502)
        text, svg = result
        await self.p.store.update_fields(event_id, develop_text=text, develop_svg=svg)
        m = await self._load(event_id)
        return json_response({"memory": self._detail(m)})

    async def develop_upload(self, event_id: str):
        m = await self._load(event_id)
        if not m:
            return error_response("记忆不存在", status_code=404)
        files = await request.files()
        upload = files.get("file")
        if not isinstance(upload, PluginUploadFile):
            return error_response("没有收到图片", status_code=400)
        ext = IMAGE_TYPES.get((upload.content_type or "").split(";")[0].strip().lower())
        if not ext:
            return error_response("只支持 PNG / JPG / WebP / GIF 图片", status_code=400)
        name = f"{event_id}_{uuid.uuid4().hex[:8]}{ext}"
        target = self.image_dir / name
        await upload.save(target)
        if target.stat().st_size > MAX_IMAGE_BYTES:
            target.unlink(missing_ok=True)
            return error_response("图片太大（上限 5MB）", status_code=400)
        self._remove_image(m)
        await self.p.store.update_fields(event_id, develop_image=name)
        m = await self._load(event_id)
        return json_response({"memory": self._detail(m)})

    async def develop_clear(self, event_id: str):
        m = await self._load(event_id)
        if not m:
            return error_response("记忆不存在", status_code=404)
        self._remove_image(m)
        await self.p.store.update_fields(event_id, develop_image="", develop_svg="", develop_text="")
        m = await self._load(event_id)
        return json_response({"memory": self._detail(m)})

    def _remove_image(self, m: Memory) -> None:
        if m.develop_image:
            (self.image_dir / Path(m.develop_image).name).unlink(missing_ok=True)

    async def get_settings(self):
        cfg = self.p.config
        providers = []
        try:
            for prov in self.p.context.get_all_providers():
                meta = prov.meta()
                providers.append({"id": meta.id, "name": getattr(meta, "model", "") or meta.id})
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[记忆铭刻] 读取模型列表失败：{e}")
        items = [
            {"key": k, "label": label, "type": t, "hint": hint, "value": cfg.get(k), "unit": SETTING_UNITS.get(k, "")}
            for k, label, t, hint in SETTINGS_ORDER
        ]
        return json_response({"items": items, "providers": providers, "linked": bool(self.p._soul())})

    async def save_setting(self):
        body = await request.json(default={})
        key = body.get("key")
        spec = {k: t for k, _, t, _ in SETTINGS_ORDER}
        spec["core_inject_limit"] = "int"
        if key not in spec:
            return error_response("未知的设置项", status_code=400)
        raw = body.get("value")
        t = spec[key]
        try:
            if t == "bool":
                value = bool(raw)
            elif t == "int":
                value = int(float(raw))
            elif t == "float":
                value = float(raw)
            else:
                value = str(raw or "").strip()[:200]
        except (TypeError, ValueError):
            return error_response("格式不对", status_code=400)
        if key in SETTING_LIMITS:
            lo, hi = SETTING_LIMITS[key]
            value = type(value)(max(lo, min(hi, value)))
        if key == "timezone":
            from zoneinfo import ZoneInfo

            try:
                self.p.tz = ZoneInfo(value or "Asia/Shanghai")
            except Exception:  # noqa: BLE001
                return error_response("无法识别的时区，例如 Asia/Shanghai", status_code=400)
        self.p.config[key] = value
        save = getattr(self.p.config, "save_config", None)
        if callable(save):
            save()
        return json_response({"saved": True, "key": key, "value": value})


def parse_impression(text: str) -> tuple[str, str] | None:
    """解析模型输出的 {"impression": ..., "svg": ...}。"""
    if not text:
        return None
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\n?|```$", "", t).strip()
    data = None
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                data = None
    if isinstance(data, dict):
        svg = sanitize_svg(str(data.get("svg", "")))
        impression = str(data.get("impression", "")).strip()[:400]
    else:
        svg = sanitize_svg(t)
        impression = ""
    if not svg and not impression:
        return None
    return impression, svg
