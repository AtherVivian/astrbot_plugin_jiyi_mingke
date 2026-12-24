"""记忆存储 + 单线程整合 Worker。

- 底层不可变字段：event_id、utc_ts、source_model。
- 所有写操作都通过 WriteWorker 的队列串行执行（单线程落库），杜绝并发读写冲突。
- 读操作使用独立的只读连接（WAL 模式下可与写并发）。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger

STAGE_NEW = "new"  # 新记忆
STAGE_LATER = "later"  # 后记忆
STAGE_OLD = "old"  # 旧记忆
STAGE_DUSTY = "dusty"  # 尘封
STAGE_FORGOTTEN = "forgotten"  # 忘记

STAGE_NAMES = {
    STAGE_NEW: "新记忆",
    STAGE_LATER: "后记忆",
    STAGE_OLD: "旧记忆",
    STAGE_DUSTY: "尘封",
    STAGE_FORGOTTEN: "忘记",
}

# 权重 → 后记忆转为旧记忆的天数（权重 3 = 1 周，与文档示例一致）
WEIGHT_DAYS = {1: 1, 2: 3, 3: 7, 4: 14, 5: 30, 6: 60, 7: 120, 8: 240, 9: 365, 10: 730}
OLD_TO_DUSTY_FACTOR = 2  # 旧记忆保留时长 = 后记忆时长 × 2
DUSTY_TO_FORGET_FACTOR = 4  # 尘封保留时长 = 后记忆时长 × 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    event_id      TEXT PRIMARY KEY,
    utc_ts        REAL NOT NULL,
    source_model  TEXT NOT NULL,
    umo           TEXT DEFAULT '',
    stage         TEXT NOT NULL,
    detail        TEXT DEFAULT '',
    process       TEXT DEFAULT '',
    factors       TEXT DEFAULT '',
    weight        INTEGER DEFAULT 0,
    is_core       INTEGER DEFAULT 0,
    core_candidate INTEGER DEFAULT 0,
    stage_deadline REAL DEFAULT 0,
    mention_count INTEGER DEFAULT 0,
    last_mentioned REAL DEFAULT 0,
    needs_reweigh INTEGER DEFAULT 0,
    tags          TEXT DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_stage ON memories(stage);
CREATE INDEX IF NOT EXISTS idx_ts ON memories(utc_ts);

-- v1.2 陪伴日记：记录过的人、每天的日记、插件内部状态
CREATE TABLE IF NOT EXISTS people (
    person          TEXT PRIMARY KEY,
    name            TEXT DEFAULT '',
    umo             TEXT DEFAULT '',
    call_name       TEXT DEFAULT '',
    call_locked     INTEGER DEFAULT 0,
    relation        TEXT DEFAULT '',
    relation_locked INTEGER DEFAULT 0,
    trust           INTEGER DEFAULT 30,
    first_seen      REAL DEFAULT 0,
    last_seen       REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS diaries (
    person       TEXT NOT NULL,
    day          TEXT NOT NULL,
    chat         TEXT DEFAULT '',
    feeling      TEXT DEFAULT '',
    tomorrow     TEXT DEFAULT '',
    trust_before INTEGER DEFAULT 0,
    trust_after  INTEGER DEFAULT 0,
    written      REAL DEFAULT 0,
    PRIMARY KEY (person, day)
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


# v1.1 新增列（记忆回廊 UI）：标题、想法、七魄变化、显影、画布位置
EXTRA_COLUMNS = {
    "title": "TEXT DEFAULT ''",
    "thought": "TEXT DEFAULT ''",
    "emotions": "TEXT DEFAULT '{}'",
    "develop_text": "TEXT DEFAULT ''",
    "develop_svg": "TEXT DEFAULT ''",
    "develop_image": "TEXT DEFAULT ''",
    "pos_x": "REAL",
    "pos_y": "REAL",
    # v1.2：说话的人（平台:用户ID），陪伴日记按人归类
    "sender": "TEXT DEFAULT ''",
}


def days_for_weight(w: int) -> float:
    return float(WEIGHT_DAYS.get(max(1, min(10, int(w or 1))), 7))


@dataclass
class Memory:
    event_id: str
    utc_ts: float
    source_model: str
    umo: str
    stage: str
    detail: str
    process: str
    factors: str
    weight: int
    is_core: bool
    core_candidate: bool
    stage_deadline: float
    mention_count: int
    last_mentioned: float
    needs_reweigh: bool
    tags: list[str]
    title: str = ""
    thought: str = ""
    emotions: dict | None = None
    develop_text: str = ""
    develop_svg: str = ""
    develop_image: str = ""
    pos_x: float | None = None
    pos_y: float | None = None
    sender: str = ""

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Memory":
        return cls(
            event_id=r["event_id"], utc_ts=r["utc_ts"], source_model=r["source_model"], umo=r["umo"],
            stage=r["stage"], detail=r["detail"], process=r["process"], factors=r["factors"],
            weight=r["weight"], is_core=bool(r["is_core"]), core_candidate=bool(r["core_candidate"]),
            stage_deadline=r["stage_deadline"], mention_count=r["mention_count"],
            last_mentioned=r["last_mentioned"], needs_reweigh=bool(r["needs_reweigh"]),
            tags=json.loads(r["tags"] or "[]"),
            title=r["title"] or "",
            thought=r["thought"] or "",
            emotions=json.loads(r["emotions"] or "{}"),
            develop_text=r["develop_text"] or "",
            develop_svg=r["develop_svg"] or "",
            develop_image=r["develop_image"] or "",
            pos_x=r["pos_x"],
            pos_y=r["pos_y"],
            sender=r["sender"] or "",
        )

    def brief(self) -> dict:
        return {
            "event_id": self.event_id,
            "stage": STAGE_NAMES[self.stage],
            "detail": self.detail[:600],
            "process": self.process,
            "factors": self.factors,
            "weight": self.weight,
            "mention_count": self.mention_count,
            "core_candidate": self.core_candidate,
        }


class MemoryStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._w = sqlite3.connect(path, check_same_thread=False)
        self._w.row_factory = sqlite3.Row
        self._w.execute("PRAGMA journal_mode=WAL")
        self._migrate()
        self._r = sqlite3.connect(path, check_same_thread=False)
        self._r.row_factory = sqlite3.Row
        self._queue: asyncio.Queue[tuple[Callable[[sqlite3.Connection], Any], asyncio.Future]] = asyncio.Queue()
        self._worker: asyncio.Task | None = None

    def _migrate(self) -> None:
        """建表并补上新版本的列（启动时和恢复备份后都会调用）。"""
        self._w.executescript(SCHEMA)
        have = {row[1] for row in self._w.execute("PRAGMA table_info(memories)")}
        for col, decl in EXTRA_COLUMNS.items():
            if col not in have:
                self._w.execute(f"ALTER TABLE memories ADD COLUMN {col} {decl}")
        self._w.commit()

    # ---------- 单线程整合 Worker ----------
    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._worker:
            await self._queue.join()
            self._worker.cancel()
            self._worker = None
        self._w.close()
        self._r.close()

    async def _run(self) -> None:
        while True:
            fn, fut = await self._queue.get()
            try:
                result = await asyncio.to_thread(self._apply, fn)
                if not fut.done():
                    fut.set_result(result)
            except Exception as e:  # noqa: BLE001
                logger.error(f"[记忆铭刻] 写入失败：{e}")
                if not fut.done():
                    fut.set_exception(e)
            finally:
                self._queue.task_done()

    def _apply(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        try:
            result = fn(self._w)
            self._w.commit()
            return result
        except Exception:
            self._w.rollback()
            raise

    async def write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        await self._queue.put((fn, fut))
        return await fut

    # ---------- 读 ----------
    def _query(self, sql: str, args: tuple = ()) -> list[Memory]:
        return [Memory.from_row(r) for r in self._r.execute(sql, args).fetchall()]

    async def query(self, sql: str, args: tuple = ()) -> list[Memory]:
        return await asyncio.to_thread(self._query, sql, args)

    async def get(self, event_id: str) -> Memory | None:
        rows = await self.query("SELECT * FROM memories WHERE event_id = ?", (event_id,))
        return rows[0] if rows else None

    async def counts(self) -> dict[str, int]:
        def _c():
            out = {s: 0 for s in STAGE_NAMES}
            for r in self._r.execute("SELECT stage, COUNT(*) c FROM memories GROUP BY stage"):
                out[r["stage"]] = r["c"]
            out["core"] = self._r.execute("SELECT COUNT(*) FROM memories WHERE is_core = 1").fetchone()[0]
            return out

        return await asyncio.to_thread(_c)

    # ---------- 写（全部入队） ----------
    async def add_new(
        self, detail: str, source_model: str, umo: str = "", tags: list[str] | None = None, sender: str = ""
    ) -> str:
        event_id = uuid.uuid4().hex
        ts = time.time()

        def _ins(c: sqlite3.Connection):
            c.execute(
                "INSERT INTO memories(event_id, utc_ts, source_model, umo, stage, detail, tags, sender) VALUES (?,?,?,?,?,?,?,?)",
                (event_id, ts, source_model, umo, STAGE_NEW, detail, json.dumps(tags or [], ensure_ascii=False), sender),
            )

        await self.write(_ins)
        return event_id

    async def apply_verdicts(self, verdicts: list[dict], now: float) -> int:
        """把裁定结果落库：新记忆 → 后记忆、重新评定权重、核心晋升。"""

        def _upd(c: sqlite3.Connection) -> int:
            n = 0
            for v in verdicts:
                eid = str(v.get("event_id", ""))
                row = c.execute("SELECT * FROM memories WHERE event_id = ?", (eid,)).fetchone()
                if not row:
                    continue
                try:
                    w = max(1, min(10, int(v.get("weight", 3))))
                except (TypeError, ValueError):
                    w = 3
                core = bool(v.get("core")) and w >= 9
                process = str(v.get("process") or row["process"] or "")[:300]
                factors = str(v.get("factors") or row["factors"] or "")[:200]
                title = str(v.get("title") or row["title"] or "")[:20]
                thought = str(v.get("thought") or row["thought"] or "")[:200]
                if row["stage"] == STAGE_NEW:
                    deadline = now + days_for_weight(w) * 86400
                    stage = STAGE_LATER
                else:
                    stage = row["stage"]
                    deadline = row["stage_deadline"]
                c.execute(
                    "UPDATE memories SET stage=?, weight=?, process=?, factors=?, is_core=?, core_candidate=?,"
                    " stage_deadline=?, needs_reweigh=0, title=?, thought=? WHERE event_id=?",
                    (stage, w, process, factors, int(core or row["is_core"]), int(w >= 9), deadline, title, thought, eid),
                )
                n += 1
            return n

        return await self.write(_upd)

    async def advance_stages(self, now: float) -> dict[str, int]:
        """后 → 旧 → 尘封 → 忘记（核心记忆永不流转）。"""

        def _adv(c: sqlite3.Connection) -> dict[str, int]:
            moved = {"old": 0, "dusty": 0, "forgotten": 0}
            rows = c.execute(
                "SELECT event_id, stage, weight FROM memories WHERE is_core = 0 AND stage IN (?,?,?) AND stage_deadline <= ?",
                (STAGE_LATER, STAGE_OLD, STAGE_DUSTY, now),
            ).fetchall()
            for r in rows:
                span = days_for_weight(r["weight"]) * 86400
                if r["stage"] == STAGE_LATER:
                    # 旧记忆：抹去具体过程，仅保留核心因素（底层时间戳不变）
                    c.execute(
                        "UPDATE memories SET stage=?, stage_deadline=?, process='' WHERE event_id=?",
                        (STAGE_OLD, now + span * OLD_TO_DUSTY_FACTOR, r["event_id"]),
                    )
                    moved["old"] += 1
                elif r["stage"] == STAGE_OLD:
                    c.execute(
                        "UPDATE memories SET stage=?, stage_deadline=? WHERE event_id=?",
                        (STAGE_DUSTY, now + span * DUSTY_TO_FORGET_FACTOR, r["event_id"]),
                    )
                    moved["dusty"] += 1
                else:
                    # 忘记：清理出活跃上下文，详细内容丢弃，只留不可变锚点
                    c.execute(
                        "UPDATE memories SET stage=?, detail='', process='' WHERE event_id=?",
                        (STAGE_FORGOTTEN, r["event_id"]),
                    )
                    moved["forgotten"] += 1
            return moved

        return await self.write(_adv)

    async def mark_mentioned(self, event_ids: list[str], ratio: float, now: float) -> None:
        """被重新提及：倒计时增加一定比例，并标记待重新评定权重。"""
        if not event_ids:
            return

        def _m(c: sqlite3.Connection):
            for eid in event_ids:
                r = c.execute("SELECT stage, weight, stage_deadline FROM memories WHERE event_id=?", (eid,)).fetchone()
                if not r:
                    continue
                extend = days_for_weight(r["weight"]) * 86400 * ratio if r["stage"] != STAGE_NEW else 0
                c.execute(
                    "UPDATE memories SET mention_count = mention_count + 1, last_mentioned=?,"
                    " stage_deadline = stage_deadline + ?, needs_reweigh = CASE WHEN stage='new' THEN 0 ELSE 1 END"
                    " WHERE event_id=?",
                    (now, extend, eid),
                )

        await self.write(_m)

    async def set_core(self, event_id: str, core: bool) -> bool:
        def _s(c: sqlite3.Connection) -> bool:
            cur = c.execute("UPDATE memories SET is_core=? WHERE event_id=?", (int(core), event_id))
            return cur.rowcount > 0

        return await self.write(_s)

    async def forget(self, event_id: str) -> bool:
        def _f(c: sqlite3.Connection) -> bool:
            cur = c.execute(
                "UPDATE memories SET stage=?, detail='', process='', is_core=0 WHERE event_id=?",
                (STAGE_FORGOTTEN, event_id),
            )
            return cur.rowcount > 0

        return await self.write(_f)

    # ---------- 记忆回廊 UI ----------
    async def update_fields(self, event_id: str, **fields: Any) -> bool:
        allowed = {"title", "thought", "emotions", "develop_text", "develop_svg", "develop_image", "pos_x", "pos_y"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return False
        if "emotions" in fields and not isinstance(fields["emotions"], str):
            fields["emotions"] = json.dumps(fields["emotions"], ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in fields)

        def _u(c: sqlite3.Connection) -> bool:
            cur = c.execute(f"UPDATE memories SET {cols} WHERE event_id=?", (*fields.values(), event_id))
            return cur.rowcount > 0

        return await self.write(_u)

    async def add_emotions(self, umo: str, text: str, delta: dict, within_seconds: float = 600) -> bool:
        """把一次七魄变化记到最近一条匹配的记忆上（三魂-七魄插件评估完情绪后调用）。"""
        now = time.time()

        def _a(c: sqlite3.Connection) -> bool:
            rows = c.execute(
                "SELECT event_id, emotions, detail FROM memories WHERE utc_ts >= ? AND (umo = ? OR ? = '')"
                " ORDER BY utc_ts DESC LIMIT 10",
                (now - within_seconds, umo, umo),
            ).fetchall()
            for r in rows:
                if text and text[:30] not in (r["detail"] or ""):
                    continue
                cur = json.loads(r["emotions"] or "{}")
                for k, v in delta.items():
                    cur[k] = round(float(cur.get(k, 0)) + float(v), 1)
                c.execute("UPDATE memories SET emotions=? WHERE event_id=?", (json.dumps(cur, ensure_ascii=False), r["event_id"]))
                return True
            return False

        return await self.write(_a)

    # ---------- 通用读写（陪伴日记等） ----------
    def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self._r.execute(sql, args).fetchall()]

    async def rows(self, sql: str, args: tuple = ()) -> list[dict]:
        return await asyncio.to_thread(self._rows, sql, args)

    async def execute(self, sql: str, args: tuple = ()) -> int:
        def _e(c: sqlite3.Connection) -> int:
            return c.execute(sql, args).rowcount

        return await self.write(_e)

    async def get_meta(self, key: str, default: str = "") -> str:
        rows = await self.rows("SELECT v FROM meta WHERE k = ?", (key,))
        return rows[0]["v"] if rows else default

    async def set_meta(self, key: str, value: str) -> None:
        await self.execute("INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (key, value))

    # ---------- 备份 / 恢复 ----------
    async def backup_to(self, target: Path) -> None:
        """在写队列里做一致性快照（sqlite 在线备份）。"""

        def _b(c: sqlite3.Connection):
            dst = sqlite3.connect(target)
            try:
                c.backup(dst)
            finally:
                dst.close()

        await self.write(_b)

    async def restore_from(self, source: Path) -> None:
        """用备份文件整体替换当前数据（同样走写队列，读连接随后即可看到新数据）。"""

        def _r(c: sqlite3.Connection):
            src = sqlite3.connect(source)
            try:
                c.commit()
                src.backup(c)
            finally:
                src.close()
            self._migrate()

        await self.write(_r)
