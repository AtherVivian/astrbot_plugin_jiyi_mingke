"""《记忆铭刻》AstrBot 插件入口。"""

from __future__ import annotations

import asyncio
import json
import re
import time
import traceback
from pathlib import Path
from zoneinfo import ZoneInfo

from astrbot.api import AstrBotConfig, logger
from astrbot.api.agents import TextPart
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.api.util import get_astrbot_plugin_data_path
from astrbot.core.star.filter.command import GreedyStr

from .core.context_meter import ContextMeter
from .core.diary import Companion, person_key
from .core.render import render, score, tokens
from .core.webui import CorridorApi, parse_impression
from .core.store import (
    STAGE_DUSTY,
    STAGE_LATER,
    STAGE_NAMES,
    STAGE_NEW,
    STAGE_OLD,
    MemoryStore,
)

PLUGIN_NAME = "astrbot_plugin_jiyi_mingke"
SOUL_PLUGIN = "astrbot_plugin_sanhun_qipo"

_JSON_RE = re.compile(r"\[.*\]", re.S)


class _DefaultConfig(dict):
    """未收到 AstrBotConfig 时的兜底：读取 _conf_schema.json 的默认值。"""

    def __init__(self, name: str):
        super().__init__()
        try:
            schema = json.loads((Path(__file__).parent / "_conf_schema.json").read_text("utf-8"))
            for k, v in schema.items():
                self[k] = v.get("default")
        except Exception:  # noqa: BLE001
            pass

    def save_config(self) -> None:
        pass


class JiyiMingke(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        # 旧版 AstrBot 只认 _conf_schema.json；没有配置传入时使用默认值
        self.config = config if config is not None else _DefaultConfig(PLUGIN_NAME)
        try:
            self._setup(context, self.config)
        except Exception as e:
            # AstrBot 遇到 TypeError 会改用“不带 config”重新构造插件，从而把真正的错误
            # 掩盖成 “missing 1 required positional argument: 'config'”。这里把原始错误完整打出来。
            logger.error("[记忆铭刻] 初始化失败：\n" + traceback.format_exc())
            raise RuntimeError(f"[记忆铭刻] 初始化失败：{type(e).__name__}: {e}") from e

    def _setup(self, context: Context, config) -> None:
        data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.store = MemoryStore(data_dir / "memories.db")
        try:
            self.tz = ZoneInfo(config.get("timezone", "Asia/Shanghai"))
        except Exception:  # noqa: BLE001
            self.tz = ZoneInfo("UTC")
        self._loop_task: asyncio.Task | None = None
        self._diary_task: asyncio.Task | None = None
        self._develop_tasks: set[asyncio.Task] = set()
        # 陪伴日记（和记忆存在同一个数据库里，备份时一起带走）
        self.companion = Companion(self)
        # 各会话的上下文占用（记忆回廊页面显示，只存在内存里）
        self.context_meter = ContextMeter(context)
        self._consolidating = asyncio.Lock()
        # “记忆回廊”页面的后端接口
        self.corridor = CorridorApi(self, PLUGIN_NAME, data_dir / "develop")
        if hasattr(context, "register_web_api"):
            self.corridor.register()

    async def initialize(self) -> None:
        self.store.start()
        self._loop_task = asyncio.create_task(self._background_loop())
        self._diary_task = asyncio.create_task(self._diary_loop())

    async def terminate(self) -> None:
        for t in (self._loop_task, self._diary_task, *self._develop_tasks):
            if t:
                t.cancel()
        await self.store.stop()

    # ================= 联动检测 =================
    def _soul(self):
        """识别到《三魂-七魄》时返回其实例：此时权重统一由 βL 裁定。"""
        meta = self.context.get_registered_star(SOUL_PLUGIN)
        if meta and getattr(meta, "activated", False) and meta.star_cls and hasattr(meta.star_cls, "adjudicate_memories"):
            return meta.star_cls
        return None

    # ================= 对外 API =================
    async def submit_draft(
        self, content: str, source_model: str = "main", umo: str = "", tags: list[str] | None = None, sender: str = ""
    ) -> str:
        """上报事件草稿（新记忆）。联动模式下 α / βR 只能调用这个接口，不能改权重和阶段。"""
        content = (content or "").strip()
        if not content:
            return ""
        return await self.store.add_new(content[:4000], source_model, umo, tags, sender)

    async def writer_provider(self, umo: str = "") -> str:
        """写日记用的模型：联动时是 α（本我），否则是这个会话正在用的对话模型。"""
        soul = self._soul()
        if soul and hasattr(soul, "router"):
            pid = await soul.router.provider_id("alpha")
            if pid:
                return pid
        try:
            prov = self.context.get_using_provider(umo or None)
        except Exception:  # noqa: BLE001
            prov = self.context.get_using_provider()
        return prov.meta().id if prov else ""

    async def add_emotions(self, umo: str, text: str, delta: dict) -> bool:
        """《三魂-七魄》评估完情绪后，把七魄变化记到对应的记忆上（记忆回廊显示用）。"""
        delta = {k: v for k, v in (delta or {}).items() if v}
        if not delta:
            return False
        return await self.store.add_emotions(umo or "", text or "", delta)

    async def generate_impression(self, m) -> tuple[str, str] | None:
        """显影：让 AI 为这段记忆生成印象文字和一幅印象画（SVG）。联动时由 βR 负责。"""
        soul = self._soul()
        pid = ""
        if soul and hasattr(soul, "router"):
            pid = await soul.router.provider_id("beta_r") or ""
        if not pid:
            pid = self.config.get("adjudicator_provider") or ""
        if not pid:
            prov = self.context.get_using_provider()
            pid = prov.meta().id if prov else ""
        if not pid:
            return None
        memory_text = "\n".join(x for x in (m.title, m.detail or m.process, m.factors, m.thought) if x)[:1500]
        prompt = (
            "你正在为自己的一段记忆“显影”——像冲洗一张旧胶片那样，把脑海里残留的画面重新浮现出来。\n"
            f"记忆：\n{memory_text}\n\n"
            "请输出 JSON：\n"
            '{"impression": "一两句第一人称的画面印象（不超过 80 字）", '
            '"svg": "一幅描绘这个画面的印象派 SVG 插画"}\n'
            "SVG 要求：viewBox=\"0 0 640 360\"，用渐变、色块和简单形状表现场景与氛围（天空、光线、主体剪影等），"
            "不要文字、不要 script、不要外部图片或链接，体积控制在 12KB 以内。只输出 JSON。"
        )
        try:
            resp = await self.context.llm_generate(chat_provider_id=pid, prompt=prompt)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[记忆铭刻] 显影失败：{e}")
            return None
        return parse_impression(resp.completion_text or "")

    async def recall(self, query: str, limit: int = 6, mark: bool = True) -> str:
        """检索相关记忆并按阶段渲染；命中的记忆计为“被重新提及”。"""
        now = time.time()
        q = tokens(query)
        candidates = await self.store.query(
            "SELECT * FROM memories WHERE stage IN (?,?,?,?) ORDER BY utc_ts DESC LIMIT 2000",
            (STAGE_NEW, STAGE_LATER, STAGE_OLD, STAGE_DUSTY),
        )
        scored = [(score(q, m), m) for m in candidates]
        # 尘封的记忆只有强相关时才会浮现
        scored = [(s, m) for s, m in scored if s > 0 and (m.stage != STAGE_DUSTY or s >= 3)]
        scored.sort(key=lambda x: -x[0])
        hits = [m for _, m in scored[:limit]]
        if mark and hits:
            await self.store.mark_mentioned(
                [m.event_id for m in hits if m.stage != STAGE_NEW],
                float(self.config.get("mention_extend_ratio", 0.3)),
                now,
            )
        return "\n".join(r for r in (render(m, self.tz, now) for m in hits) if r)

    async def core_memories(self, limit: int = 5) -> str:
        now = time.time()
        rows = await self.store.query(
            "SELECT * FROM memories WHERE is_core = 1 ORDER BY weight DESC, utc_ts DESC LIMIT ?", (limit,)
        )
        return "\n".join(render(m, self.tz, now) for m in rows)

    # ================= 对话钩子 =================
    @filter.on_llm_request()
    async def inject_memory(self, event: AstrMessageEvent, req: ProviderRequest):
        query = event.message_str or req.prompt or ""
        core = await self.core_memories(int(self.config.get("core_inject_limit", 5)))
        related = await self.recall(query, int(self.config.get("recall_limit", 6)))
        bond = await self.companion.prompt_hint(person_key(event.get_platform_name(), event.get_sender_id()))
        if not core and not related and not bond:
            return
        parts = ["<memories>"]
        if bond:
            parts.append("你和正在说话的人：" + bond)
        if core:
            parts.append("核心记忆（这是你自我的一部分）：\n" + core)
        if related:
            parts.append("相关回忆（越旧越模糊）：\n" + related)
        parts.append("</memories>")
        req.extra_user_content_parts.append(TextPart(text="\n".join(parts)))

    @filter.on_llm_response()
    async def capture(self, event: AstrMessageEvent, resp: LLMResponse):
        t = asyncio.create_task(self._record_context(event.unified_msg_origin, resp))
        self._develop_tasks.add(t)
        t.add_done_callback(self._develop_tasks.discard)
        if not self.config.get("capture_chat", True):
            return
        user_text = (event.message_str or "").strip()
        reply = (resp.completion_text or "").strip() if resp else ""
        if not user_text or not reply:
            return
        # 联动模式：主对话模型即 α，只上报草稿
        source = "α" if self._soul() else "main"
        person = person_key(event.get_platform_name(), event.get_sender_id())
        await self.companion.touch(person, event.get_sender_name(), event.unified_msg_origin)
        await self.submit_draft(
            f"{event.get_sender_name()}对我说：{user_text}\n我回答：{reply}",
            source_model=source,
            umo=event.unified_msg_origin,
            tags=["聊天"],
            sender=person,
        )

    @filter.llm_tool(name="update_relationship")
    async def update_relationship(self, event: AstrMessageEvent, call_name: str = "", relation: str = ""):
        """当你想改变对正在说话的这个人的称呼，或者你们的关系发生了变化时调用。只填想改的项。

        Args:
            call_name(string): 以后怎么称呼对方，例如“小林”。不改就留空。
            relation(string): 你们现在的关系，例如“朋友”“搭档”。不改就留空。
        """
        person = person_key(event.get_platform_name(), event.get_sender_id())
        await self.companion.touch(person, event.get_sender_name(), event.unified_msg_origin)
        changed = await self.companion.ai_update(person, call_name or None, relation or None)
        if not changed:
            return "没有改动（对方可能已经亲自设定了这一项）。"
        return "已记下：" + "，".join(f"{'称呼' if k == 'call_name' else '关系'}→{v}" for k, v in changed.items())

    # ================= 整合 Worker 调度 =================
    async def _background_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(int(self.config.get("consolidate_interval_minutes", 10)) * 60)
                await self.consolidate()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.error(f"[记忆铭刻] 整合失败：{e}")

    async def _record_context(self, umo: str, resp) -> None:
        await asyncio.sleep(3)  # 等 AstrBot 把这一轮对话和 token 用量存进对话记录
        try:
            await self.context_meter.record(umo, resp)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[记忆铭刻] 记录上下文占用失败：{e}")

    async def _diary_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                await self.companion.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.error(f"[记忆铭刻] 写日记失败：{e}")

    async def _auto_develop(self, event_ids: list[str]) -> None:
        """自动显影：刚整理好的记忆，挑最重要的几条让 AI 显影。"""
        rows = []
        for eid in event_ids:
            m = await self.store.get(eid)
            if m and not (m.develop_svg or m.develop_image or m.develop_text) and m.stage in (STAGE_NEW, STAGE_LATER):
                rows.append(m)
        rows.sort(key=lambda m: -m.weight)
        for m in rows[: int(self.config.get("auto_develop_batch", 3))]:
            result = await self.generate_impression(m)
            if result:
                text, svg = result
                await self.store.update_fields(m.event_id, develop_text=text, develop_svg=svg)

    async def consolidate(self) -> dict:
        async with self._consolidating:
            now = time.time()
            new_hours = min(24.0, float(self.config.get("new_memory_hours", 24)))
            batch = int(self.config.get("consolidate_batch", 12))
            # 1) 到期的新记忆 → 后记忆（需要配置权重）
            due_new = await self.store.query(
                "SELECT * FROM memories WHERE stage = ? AND utc_ts <= ? ORDER BY utc_ts LIMIT ?",
                (STAGE_NEW, now - new_hours * 3600, batch),
            )
            # 2) 被重新提及、需要重新评定权重的记忆
            reweigh = await self.store.query(
                "SELECT * FROM memories WHERE needs_reweigh = 1 LIMIT ?", (batch,)
            )
            items = [m.brief() for m in due_new + reweigh]
            applied = 0
            if items:
                verdicts = await self._adjudicate(items)
                if verdicts:
                    applied = await self.store.apply_verdicts(verdicts, now)
                    if applied and self.config.get("auto_develop", False):
                        t = asyncio.create_task(self._auto_develop([m.event_id for m in due_new]))
                        self._develop_tasks.add(t)
                        t.add_done_callback(self._develop_tasks.discard)
            # 3) 阶段流转：后 → 旧 → 尘封 → 忘记
            moved = await self.store.advance_stages(now)
            if applied or any(moved.values()):
                logger.info(f"[记忆铭刻] 整合：裁定 {applied} 条，流转 {moved}")
            return {"adjudicated": applied, **moved}

    async def _adjudicate(self, items: list[dict]) -> list[dict]:
        soul = self._soul()
        if soul:
            # 三魂联动模式：统一由 βL 裁定
            return await soul.adjudicate_memories(items)
        # 单模型模式：由当前主模型判断
        pid = self.config.get("adjudicator_provider") or ""
        if not pid:
            prov = self.context.get_using_provider()
            pid = prov.meta().id if prov else ""
        if not pid:
            return []
        prompt = (
            "请为下面每条记忆评定：weight（重要度 1–10）、process（大致过程，一句话）、"
            "factors（重要因素，逗号分隔）、core（是否值得成为永不遗忘的核心记忆，仅权重≥9 时可为 true）、"
            "title（2–6 字的记忆标题，如“观鸟”）、thought（第一人称的一句想法，如“最喜欢的是那只红色的鸟”）。\n"
            f"{json.dumps(items, ensure_ascii=False)}\n"
            '只输出 JSON：[{"event_id": "...", "weight": 3, "process": "...", "factors": "...", "core": false, "title": "...", "thought": "..."}]'
        )
        try:
            resp = await self.context.llm_generate(chat_provider_id=pid, prompt=prompt)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[记忆铭刻] 权重评定失败：{e}")
            return []
        text = resp.completion_text or ""
        m = _JSON_RE.search(text)
        try:
            data = json.loads(m.group(0)) if m else []
        except json.JSONDecodeError:
            data = []
        return data if isinstance(data, list) else []

    # ================= 指令 =================
    @filter.command_group("记忆")
    def mem_cmd(self):
        """记忆铭刻"""

    @mem_cmd.command("状态")
    async def cmd_status(self, event: AstrMessageEvent):
        c = await self.store.counts()
        mode = "三魂联动（βL 裁定权重）" if self._soul() else "单模型"
        lines = [f"模式：{mode}"] + [f"{STAGE_NAMES[s]}：{c.get(s, 0)}" for s in STAGE_NAMES] + [f"核心记忆：{c['core']}"]
        yield event.plain_result("\n".join(lines))

    @mem_cmd.command("搜索")
    async def cmd_search(self, event: AstrMessageEvent, text: GreedyStr):
        res = await self.recall(str(text), limit=8, mark=False)
        yield event.plain_result(res or "想不起来了。")

    @mem_cmd.command("核心")
    async def cmd_core(self, event: AstrMessageEvent):
        res = await self.core_memories(20)
        yield event.plain_result(res or "还没有核心记忆。")

    @mem_cmd.command("最近")
    async def cmd_recent(self, event: AstrMessageEvent):
        rows = await self.store.query(
            "SELECT * FROM memories WHERE stage != 'forgotten' ORDER BY utc_ts DESC LIMIT 10"
        )
        now = time.time()
        yield event.plain_result(
            "\n".join(f"[{m.event_id[:8]}|{STAGE_NAMES[m.stage]}|权重{m.weight}] {render(m, self.tz, now)[:120]}" for m in rows)
            or "空空如也。"
        )

    @mem_cmd.command("整合")
    async def cmd_consolidate(self, event: AstrMessageEvent):
        res = await self.consolidate()
        yield event.plain_result(f"整合完成：{res}")

    @mem_cmd.command("记住")
    async def cmd_remember(self, event: AstrMessageEvent, text: GreedyStr):
        eid = await self.submit_draft(str(text), source_model="user", umo=event.unified_msg_origin, tags=["手动"])
        yield event.plain_result(f"记住了（{eid[:8]}）。" if eid else "要记住什么？")

    async def _resolve_id(self, prefix: str) -> str | None:
        rows = await self.store.query("SELECT * FROM memories WHERE event_id LIKE ? LIMIT 2", (prefix + "%",))
        return rows[0].event_id if len(rows) == 1 else None

    @mem_cmd.command("遗忘")
    async def cmd_forget(self, event: AstrMessageEvent, event_id: str):
        eid = await self._resolve_id(event_id)
        ok = bool(eid) and await self.store.forget(eid)
        yield event.plain_result("已遗忘。" if ok else "没找到（或 ID 前缀不唯一）。")

    @mem_cmd.command("设为核心")
    async def cmd_set_core(self, event: AstrMessageEvent, event_id: str):
        if self._soul():
            yield event.plain_result("三魂联动模式下，核心记忆晋升由 βL 裁定，不能手动设置。")
            return
        eid = await self._resolve_id(event_id)
        ok = bool(eid) and await self.store.set_core(eid, True)
        yield event.plain_result("已设为核心记忆。" if ok else "没找到（或 ID 前缀不唯一）。")
