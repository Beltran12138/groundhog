"""Chat brain: context assembly + one DeepSeek call. No tools (yet).

Context layout, ordered for prompt caching (DeepSeek caches shared prefixes):

    [system]  persona files + channel rules       ← frozen; changes only when a file changes
    [history] turns[window_start:]                ← append-only; window_start jumps in
                                                     steps, so the prefix breaks rarely
    [user]    "(now: …)" + the new message(s)     ← the only part that is always new

Anything that varies per call (clock, gap since last message) goes at the very
end. Putting it in the system prompt would make every call a cache miss.
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

import aiohttp

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

from .store import Store
from .tools import Tool, dumps_args, tool_rules

DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"

CHANNEL_RULES = """\
---
# 运行环境（系统事实，不是人设）

- 你在微信上和 {owner_name} 一对一聊天。空一行 = 一个新气泡；一次回复最多 {max_bubbles} 个气泡。
{tool_rules}
- 每条他发来的消息前面有一行「(现在：…)」，那是系统给你的真实时间，不是他打的字，不要复述它。
"""

NO_TOOLS = """\
- 你现在**没有任何工具**：不能执行命令、不能读写文件、不能查网页、不能现拍照片、不能发语音。
  他让你做这些事时，直说「这个我现在做不了」，**绝不假装已经做了或编造结果**。"""

MAX_TOOL_ROUNDS = 4


@dataclass
class BrainConfig:
    persona_files: List[str]
    api_key: str
    model: str = "deepseek-flash"
    history_max_turns: int = 60     # when exceeded, drop the oldest `history_trim_step`
    history_trim_step: int = 20
    max_bubbles: int = 4
    owner_name: str = "对方"         # how the persona refers to the one person it talks to
    max_tokens: int = 1200
    temperature: float = 1.0
    extra: dict = field(default_factory=dict)


def split_bubbles(text: str, max_bubbles: int) -> List[str]:
    """Blank line = new bubble. Long or code-bearing replies stay one message."""
    text = text.strip()
    if not text:
        return []
    if "```" in text or len(text) > 700:
        return [text]
    parts = [p.strip() for p in text.split("\n\n") if p.strip()]
    if len(parts) > max_bubbles:
        parts = parts[: max_bubbles - 1] + ["\n\n".join(parts[max_bubbles - 1:])]
    return parts


def _now_line(last_user_ts: Optional[float], now: float) -> str:
    if ZoneInfo is None:
        return "(现在：未知时间)"
    ny = datetime.fromtimestamp(now, ZoneInfo("America/New_York"))
    hk = datetime.fromtimestamp(now, ZoneInfo("Asia/Hong_Kong"))
    wd = "一二三四五六日"
    s = (f"(现在：纽约 {ny:%m-%d} 周{wd[ny.weekday()]} {ny:%H:%M}，"
         f"香港 {hk:%m-%d} 周{wd[hk.weekday()]} {hk:%H:%M}")
    if last_user_ts:
        gap = (now - last_user_ts) / 60
        s += f"；距他上一条消息 {gap:.0f} 分钟" if gap < 120 else f"；距他上一条消息 {gap / 60:.1f} 小时"
    return s + ")"


class ChatBrain:
    def __init__(self, cfg: BrainConfig, store: Store, log: Callable[..., None],
                 tools: Optional[List[Tool]] = None):
        self.cfg, self.store, self.log = cfg, store, log
        self.tools: List[Tool] = tools or []
        self._system: Optional[str] = None
        self._system_mtimes: tuple = ()

    # ── context ───────────────────────────────────────────────────────
    def system_prompt(self) -> str:
        paths = [Path(p).expanduser() for p in self.cfg.persona_files]
        mems = self.store.memories()
        # Rebuilt only when a persona file or the memory list changes, so the
        # cached prefix survives every ordinary turn.
        sig = (tuple(p.stat().st_mtime for p in paths), tuple(m["id"] for m in mems))
        if self._system is None or sig != self._system_mtimes:
            parts = [p.read_text("utf-8").strip() for p in paths]
            if mems:
                parts.append("---\n# 你的记事本（你自己记下的事，按时间；#编号 用于划掉）\n" + "\n".join(
                    "- #%d [%s] %s" % (m["id"], time.strftime("%Y-%m-%d", time.localtime(m["ts"])),
                                       m["text"])
                    for m in mems))
            rules = tool_rules(self.tools) if self.tools else NO_TOOLS
            parts.append(CHANNEL_RULES.format(max_bubbles=self.cfg.max_bubbles,
                                              owner_name=self.cfg.owner_name, tool_rules=rules))
            self._system, self._system_mtimes = "\n\n".join(parts), sig
            self.log("system_prompt_loaded", chars=len(self._system),
                     files=[p.name for p in paths], memories=len(mems))
        return self._system

    def history(self) -> List[dict]:
        start = int(self.store.get("history_start", "0"))
        rows = self.store.turns_since(start)
        if len(rows) > self.cfg.history_max_turns:
            # Jump the window forward in one step, so the cached prefix breaks
            # once per `history_trim_step` turns instead of on every turn.
            drop = len(rows) - self.cfg.history_max_turns + self.cfg.history_trim_step
            rows = rows[drop:]
            while rows and rows[0]["role"] != "user":
                rows = rows[1:]
            if rows:
                self.store.put("history_start", rows[0]["id"])
                self.log("history_trimmed", new_start=rows[0]["id"], kept=len(rows))
        return [{"role": r["role"], "content": r["text"]} for r in rows]

    # ── the Brain protocol used by Runtime ───────────────────────────
    def build_messages(self, user_text: str, now: float) -> List[dict]:
        prev = self.store.db.execute(
            "SELECT MAX(ts) AS t FROM turns WHERE role='user'").fetchone()["t"]
        messages = [{"role": "system", "content": self.system_prompt()}]
        messages += self.history()
        messages.append({"role": "user", "content": _now_line(prev, now) + "\n" + user_text})
        return messages

    async def __call__(self, inbox_rows: List) -> List[str]:
        now = time.time()
        user_text = "\n".join(r["text"] for r in inbox_rows)
        reply = await self.respond(self.build_messages(user_text, now))
        bubbles = split_bubbles(reply, self.cfg.max_bubbles)
        # Record the turn pair only after a successful call, so a failed call
        # leaves history untouched and the inbox rows get retried.
        self.store.add_turn("user", user_text, ts=now)
        if bubbles:
            self.store.add_turn("assistant", "\n\n".join(bubbles))
        return bubbles

    async def respond(self, messages: List[dict], tools: Optional[List[Tool]] = None,
                      max_rounds: int = MAX_TOOL_ROUNDS) -> str:
        """The agent loop: call the model; while it asks for tools, run them
        and feed the results back; stop at a text answer or max_rounds.
        `tools` overrides the chat toolset (e.g. a Moltbook session)."""
        tools = self.tools if tools is None else tools
        by_name = {t.name: t for t in tools}
        specs = [t.spec() for t in tools] or None
        for rnd in range(max_rounds + 1):
            last = rnd == max_rounds               # final round: no tools offered
            msg, usage = await self._post(messages, tools=None if last else specs)
            calls = msg.get("tool_calls") or []
            self.log("llm", model=self.cfg.model, round=rnd, tool_calls=len(calls), **usage)
            if not calls:
                return (msg.get("content") or "").strip()
            messages.append({"role": "assistant", "content": msg.get("content") or "",
                             "tool_calls": calls})
            for c in calls:
                fn = c.get("function", {})
                name = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                tool = by_name.get(name)
                try:
                    result = await tool.fn(args) if tool else f"ERROR: 没有叫 {name} 的工具"
                except Exception as e:  # a broken tool must not kill the turn
                    result = f"ERROR: 工具出错 {e!r}"
                self.log("tool", name=name, args=dumps_args(args), result=result[:300])
                messages.append({"role": "tool", "tool_call_id": c.get("id"), "content": result})
        return ""

    async def fire_due_reminders(self, enqueue: Callable[[List[str]], None]) -> int:
        """Called by the scheduler: wake the persona for each due reminder."""
        fired = 0
        for r in self.store.due_reminders():
            self.store.fire_reminder(r["id"], "firing")
            note = "(系统：你之前给自己设的提醒到时间了：%s。现在决定要不要主动给他发消息，发就直接写消息正文。)" % r["note"]
            try:
                reply = await self.respond(self.build_messages(note, time.time()))
            except Exception as e:
                self.store.fire_reminder(r["id"], f"failed: {e!r}")
                self.log("reminder_failed", id=r["id"], error=repr(e))
                continue
            bubbles = split_bubbles(reply, self.cfg.max_bubbles)
            self.store.add_turn("user", note, source="reminder")
            if bubbles:
                self.store.add_turn("assistant", "\n\n".join(bubbles), source="reminder")
                enqueue(bubbles)
            self.store.fire_reminder(r["id"], f"sent {len(bubbles)} bubbles")
            self.log("reminder", id=r["id"], bubbles=len(bubbles))
            fired += 1
        return fired

    async def complete(self, messages: List[dict], model: Optional[str] = None,
                       max_tokens: Optional[int] = None) -> tuple:
        """Plain completion without tools (used by daily jobs and `try`)."""
        msg, usage = await self._post(messages, model=model, max_tokens=max_tokens)
        return (msg.get("content") or "").strip(), usage

    async def _post(self, messages: List[dict], tools: Optional[list] = None,
                    model: Optional[str] = None, max_tokens: Optional[int] = None) -> tuple:
        body = {"model": model or self.cfg.model, "messages": messages,
                "max_tokens": max_tokens or self.cfg.max_tokens,
                "temperature": self.cfg.temperature, **self.cfg.extra}
        if tools:
            body["tools"] = tools
        headers = {"Authorization": f"Bearer {self.cfg.api_key}",
                   "Content-Type": "application/json"}
        t0 = time.time()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as s:
            async with s.post(DEEPSEEK_URL, headers=headers, data=json.dumps(body)) as r:
                payload = await r.json(content_type=None)
                if r.status != 200:
                    raise RuntimeError(f"deepseek HTTP {r.status}: {str(payload)[:300]}")
        u = payload.get("usage", {})
        usage = {
            "ms": int((time.time() - t0) * 1000),
            "prompt": u.get("prompt_tokens"),
            "cache_hit": u.get("prompt_cache_hit_tokens"),
            "cache_miss": u.get("prompt_cache_miss_tokens"),
            "completion": u.get("completion_tokens"),
            "finish": payload["choices"][0].get("finish_reason"),
        }
        return payload["choices"][0]["message"], usage


def bubble_delays(bubbles: List[str], start: float) -> List[float]:
    """Send times for each bubble: roughly the time it takes to type it."""
    t, out = start, []
    for i, b in enumerate(bubbles):
        if i:
            t += min(1.0 + len(b) * 0.08, 4.0) + random.uniform(0, 0.8)
        out.append(t)
    return out
