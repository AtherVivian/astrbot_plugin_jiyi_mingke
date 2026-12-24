"""上下文占用：记录每个会话最近一次对话用掉了多少上下文，以及模型的上限。

用量优先取 AstrBot 自己记在对话上的 token_usage（和 WebUI 对话管理里看到的一致），
取不到时用这次回复的 usage；上限按 AstrBot 同样的顺序决定：
提供商配置的 max_context_tokens → 内置模型元数据 → 上下文压缩里的兜底值（默认 128000）。
"""

from __future__ import annotations

import time
from typing import Any

from astrbot.api import logger

MAX_SESSIONS = 5


def _positive_int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _session_label(umo: str) -> str:
    # platform:message_type:session_id
    parts = umo.split(":", 2)
    if len(parts) == 3:
        kind = {"FriendMessage": "私聊", "GroupMessage": "群聊"}.get(parts[1], parts[1])
        sid = parts[2]
        if len(sid) > 10:
            sid = sid[:4] + "…" + sid[-4:]
        return f"{parts[0]} · {kind} · {sid}"
    return umo


class ContextMeter:
    def __init__(self, context):
        self.context = context
        self.sessions: dict[str, dict] = {}

    def context_limit(self, umo: str) -> tuple[int, str]:
        """返回 (上限, 模型名)。"""
        try:
            prov = self.context.get_using_provider(umo)
        except Exception:  # noqa: BLE001
            prov = None
        if not prov:
            return 0, ""
        model = ""
        try:
            model = prov.get_model() or ""
        except Exception:  # noqa: BLE001
            pass
        limit = _positive_int((getattr(prov, "provider_config", {}) or {}).get("max_context_tokens"))
        if not limit:
            try:
                from astrbot.core.utils.llm_metadata import LLM_METADATAS

                info = LLM_METADATAS.get(model)
                lim = info.get("limit") if isinstance(info, dict) else None
                limit = _positive_int(lim.get("context") if isinstance(lim, dict) else None)
            except Exception:  # noqa: BLE001
                pass
        if not limit:
            try:
                cfg = self.context.get_config(umo)
                comp = ((cfg.get("agent") or {}).get("config") or {}).get("compression") or {}
                limit = _positive_int(comp.get("fallback_max_tokens"))
            except Exception:  # noqa: BLE001
                pass
        return limit or 128000, model

    async def _conversation_usage(self, umo: str) -> int:
        try:
            mgr = self.context.conversation_manager
            cid = await mgr.get_curr_conversation_id(umo)
            if not cid:
                return 0
            conv = await mgr.get_conversation(umo, cid)
            return _positive_int(getattr(conv, "token_usage", 0))
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[记忆铭刻] 读取对话 token 用量失败：{e}")
            return 0

    async def record(self, umo: str, resp) -> None:
        if not umo:
            return
        used = await self._conversation_usage(umo)
        if not used and resp is not None:
            used = _positive_int(getattr(resp, "context_token_usage", None))
            usage = getattr(resp, "usage", None)
            if not used and usage is not None:
                used = _positive_int(getattr(usage, "total", 0))
        if not used:
            return
        limit, model = self.context_limit(umo)
        self.sessions[umo] = {
            "session": _session_label(umo),
            "used": used,
            "limit": limit,
            "model": model,
            "at": time.time(),
        }
        if len(self.sessions) > MAX_SESSIONS:
            oldest = sorted(self.sessions, key=lambda k: self.sessions[k]["at"])[: len(self.sessions) - MAX_SESSIONS]
            for k in oldest:
                self.sessions.pop(k, None)

    def snapshot(self) -> list[dict]:
        """最近活跃的会话在前。"""
        return sorted(self.sessions.values(), key=lambda s: s["at"], reverse=True)
