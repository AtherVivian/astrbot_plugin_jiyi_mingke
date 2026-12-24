"""陪伴日记：每天把和每个人的对话压缩成一篇日记，并维护对每个人的信赖值、称呼和关系。

- 信赖值（0–100）只在写日记时由 AI 调整。
- 称呼和关系 AI 随时可以改（日记里、或对话中调用 update_relationship 工具）；
  用户在页面上填写后会锁定，AI 不再覆盖，直到用户点“交给 AI”。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from astrbot.api import logger

if TYPE_CHECKING:
    from ..main import JiyiMingke

DEFAULT_TRUST = 30
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_OBJ_RE = re.compile(r"\{.*\}", re.S)


def parse_time(text: str) -> tuple[int, int]:
    m = TIME_RE.match(str(text or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else (23, 0)


def person_key(platform: str, sender_id: str) -> str:
    return f"{platform or 'unknown'}:{sender_id}" if sender_id else ""


class Companion:
    def __init__(self, plugin: "JiyiMingke"):
        self.p = plugin
        self.store = plugin.store
        self._lock = asyncio.Lock()

    # ---------- 人 ----------
    async def touch(self, person: str, name: str, umo: str) -> None:
        if not person:
            return
        now = time.time()
        await self.store.execute(
            "INSERT INTO people(person, name, umo, trust, first_seen, last_seen) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(person) DO UPDATE SET name = CASE WHEN excluded.name != '' THEN excluded.name ELSE name END,"
            " umo = excluded.umo, last_seen = excluded.last_seen",
            (person, name or "", umo or "", DEFAULT_TRUST, now, now),
        )

    async def get(self, person: str) -> dict | None:
        rows = await self.store.rows("SELECT * FROM people WHERE person = ?", (person,))
        return rows[0] if rows else None

    async def people(self) -> list[dict]:
        return await self.store.rows("SELECT * FROM people ORDER BY last_seen DESC")

    async def ai_update(self, person: str, call_name: str | None = None, relation: str | None = None) -> dict:
        """AI 改称呼/关系：被用户锁定的字段不会改。返回实际改了哪些。"""
        row = await self.get(person)
        if not row:
            return {}
        changed = {}
        if call_name and not row["call_locked"]:
            changed["call_name"] = call_name.strip()[:30]
        if relation and not row["relation_locked"]:
            changed["relation"] = relation.strip()[:60]
        if changed:
            cols = ", ".join(f"{k} = ?" for k in changed)
            await self.store.execute(f"UPDATE people SET {cols} WHERE person = ?", (*changed.values(), person))
        return changed

    async def user_update(self, person: str, field: str, value: str | None) -> bool:
        """用户在页面上修改。value 为 None 表示“交给 AI”（解锁）。"""
        if field not in ("call_name", "relation"):
            return False
        lock = "call_locked" if field == "call_name" else "relation_locked"
        if value is None:
            n = await self.store.execute(f"UPDATE people SET {lock} = 0 WHERE person = ?", (person,))
        else:
            limit = 30 if field == "call_name" else 60
            n = await self.store.execute(
                f"UPDATE people SET {field} = ?, {lock} = 1 WHERE person = ?", (value.strip()[:limit], person)
            )
        return n > 0

    async def prompt_hint(self, person: str) -> str:
        """注入到对话里的一小段关系提示。"""
        row = await self.get(person)
        if not row:
            return ""
        parts = []
        who = row["name"] or "对方"
        if row["call_name"]:
            parts.append(f"你称呼{who}为“{row['call_name']}”")
        if row["relation"]:
            parts.append(f"你们的关系：{row['relation']}")
        parts.append(f"你对{who}的信赖值：{row['trust']}/100")
        return "；".join(parts) + "。"

    # ---------- 日记 ----------
    def _due_day(self, now_local: datetime) -> str:
        h, m = parse_time(self.p.config.get("diary_time", "23:00"))
        target = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
        day = now_local if now_local >= target else now_local - timedelta(days=1)
        return day.strftime("%Y-%m-%d")

    async def tick(self) -> None:
        """每分钟调用：到了写日记的时间（或启动时错过了），就把这段时间的日记写掉。"""
        now = time.time()
        due = self._due_day(datetime.fromtimestamp(now, self.p.tz))
        last = await self.store.get_meta("diary_day")
        if not last:
            # 第一次运行：从现在开始记，今晚写第一篇
            await self.store.set_meta("diary_day", due)
            await self.store.set_meta("diary_since", str(now))
            return
        if last >= due:
            return
        since = float(await self.store.get_meta("diary_since", str(now - 86400)) or now - 86400)
        await self.write_all(due, since, now)
        await self.store.set_meta("diary_day", due)
        await self.store.set_meta("diary_since", str(now))

    async def write_all(self, day: str, since: float, until: float, only: str | None = None) -> int:
        async with self._lock:
            sql = (
                "SELECT sender, COUNT(*) n FROM memories WHERE sender != '' AND utc_ts >= ? AND utc_ts < ?"
                " AND stage != 'forgotten'"
            )
            args: tuple = (since, until)
            if only:
                sql += " AND sender = ?"
                args += (only,)
            senders = [r["sender"] for r in await self.store.rows(sql + " GROUP BY sender", args)]
            done = 0
            for person in senders:
                try:
                    if await self._write_one(person, day, since, until):
                        done += 1
                except Exception as e:  # noqa: BLE001
                    logger.error(f"[记忆铭刻] 给 {person} 写日记失败：{e}")
            if done:
                logger.info(f"[记忆铭刻] 写好了 {day} 的 {done} 篇陪伴日记")
            return done

    async def _write_one(self, person: str, day: str, since: float, until: float) -> bool:
        mems = await self.store.query(
            "SELECT * FROM memories WHERE sender = ? AND utc_ts >= ? AND utc_ts < ? AND stage != 'forgotten'"
            " ORDER BY utc_ts",
            (person, since, until),
        )
        if not mems:
            return False
        row = await self.get(person) or {"name": "", "umo": "", "trust": DEFAULT_TRUST, "call_name": "", "relation": ""}
        lines, total = [], 0
        for m in mems:
            t = datetime.fromtimestamp(m.utc_ts, self.p.tz).strftime("%H:%M")
            text = (m.detail or m.process or m.factors or "").strip().replace("\n", " ")[:400]
            if not text:
                continue
            total += len(text)
            if total > 8000:
                lines.append("……（后面还有一些对话）")
                break
            lines.append(f"[{t}] {text}")
        if not lines:
            return False
        name = row["name"] or "对方"
        prev = await self.store.rows(
            "SELECT day, tomorrow FROM diaries WHERE person = ? AND day < ? ORDER BY day DESC LIMIT 1", (person, day)
        )
        prev_plan = f"\n上一篇日记里你写的“明天想做的事”：{prev[0]['tomorrow']}" if prev and prev[0]["tomorrow"] else ""
        prompt = (
            f"今天是 {day}。请以第一人称给自己写一篇关于{name}的陪伴日记，把今天和{name}的对话压缩成日记。\n"
            f"你现在对{name}的称呼：{row['call_name'] or '（还没定）'}；你们的关系：{row['relation'] or '（还没定）'}；"
            f"信赖值：{row['trust']}/100。{prev_plan}\n\n"
            f"今天的对话记录：\n" + "\n".join(lines) + "\n\n"
            "请输出 JSON：\n"
            '{"chat": "今天聊了什么、发生了什么（2–5 句）", "feeling": "我的感想（1–3 句，真诚、具体）", '
            '"tomorrow": "明天想和对方做什么（1–2 句）", "trust": 新的信赖值（0–100 的整数，按今天的相处慢慢变化，'
            '通常每天变化不超过 5）, "call_name": "以后怎么称呼对方（不想改就照抄现在的）", '
            '"relation": "你们现在的关系（简短，例如 朋友、搭档；不想改就照抄现在的）"}\n只输出 JSON。'
        )
        pid = await self.p.writer_provider(row["umo"])
        if not pid:
            return False
        resp = await self.p.context.llm_generate(chat_provider_id=pid, prompt=prompt)
        data = _parse_obj(resp.completion_text or "")
        if not data or not (data.get("chat") or data.get("feeling")):
            logger.warning(f"[记忆铭刻] {person} 的日记没有得到有效内容")
            return False
        before = int(row["trust"])
        try:
            after = max(0, min(100, int(round(float(data.get("trust", before))))))
        except (TypeError, ValueError):
            after = before
        await self.store.execute(
            "INSERT INTO diaries(person, day, chat, feeling, tomorrow, trust_before, trust_after, written)"
            " VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(person, day) DO UPDATE SET chat = excluded.chat,"
            " feeling = excluded.feeling, tomorrow = excluded.tomorrow, trust_after = excluded.trust_after,"
            " written = excluded.written",
            (
                person,
                day,
                str(data.get("chat", ""))[:1200],
                str(data.get("feeling", ""))[:800],
                str(data.get("tomorrow", ""))[:400],
                before,
                after,
                time.time(),
            ),
        )
        await self.store.execute("UPDATE people SET trust = ? WHERE person = ?", (after, person))
        await self.ai_update(person, str(data.get("call_name") or ""), str(data.get("relation") or ""))
        return True

    async def diaries(self, person: str) -> list[dict]:
        return await self.store.rows("SELECT * FROM diaries WHERE person = ? ORDER BY day DESC LIMIT 400", (person,))


def _parse_obj(text: str) -> dict | None:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\n?|```$", "", t).strip()
    m = _OBJ_RE.search(t)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
