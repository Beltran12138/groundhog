"""Tools the persona may call, and the guards around them.

Design rule: the model chooses *which* action, never *what runs*. Commands are
an owner-written allowlist the model can only name; photo prompts pass a
content gate and a daily cap; reminders are bounded in time. Every call is
logged with its arguments and result.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

from zoneinfo import ZoneInfo

from .store import Store

ToolFn = Callable[[dict], Awaitable[str]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: ToolFn

    def spec(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}


@dataclass
class ToolContext:
    store: Store
    owner: str
    log: Callable[..., None]
    tz: str = "America/New_York"
    wake_sender: Optional[Callable[[], None]] = None
    background: List[asyncio.Task] = field(default_factory=list)


# ── remember ─────────────────────────────────────────────────────────
def remember_tool(ctx: ToolContext) -> Tool:
    async def fn(args: dict) -> str:
        text = str(args.get("text", "")).strip()
        if not 4 <= len(text) <= 300:
            return "ERROR: 要记的内容应在 4-300 字之间"
        ctx.store.add_memory(text, source="tool")
        return "OK: 记下了"
    return Tool("remember",
                "把一件值得长期记住的事写进你的记事本（他说过的计划、日期、喜好、约定）。"
                "只记他亲口说过的事实，不记你对他心情的猜测。",
                {"type": "object", "properties": {
                    "text": {"type": "string", "description": "一句话，带上日期等具体信息"}},
                 "required": ["text"]}, fn)


def forget_tool(ctx: ToolContext) -> Tool:
    async def fn(args: dict) -> str:
        try:
            mid = int(args.get("id"))
        except (TypeError, ValueError):
            return "ERROR: id 必须是记事本里的编号数字"
        cur = ctx.store.db.execute(
            "UPDATE memories SET retired=? WHERE id=? AND retired IS NULL", (time.time(), mid))
        return "OK: 已划掉 #%d" % mid if cur.rowcount else "ERROR: 没有 #%d 这条" % mid
    return Tool("forget",
                "从你的记事本里划掉一条（他说你记错了、或者那件事已经不成立时用）。用条目前的 #编号。",
                {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}, fn)


# ── reminders ────────────────────────────────────────────────────────
def reminder_tool(ctx: ToolContext, max_days: int = 30) -> Tool:
    async def fn(args: dict) -> str:
        note = str(args.get("note", "")).strip()
        when = str(args.get("when", "")).strip()
        try:
            local = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(ctx.tz))
        except ValueError:
            return "ERROR: when 必须是 'YYYY-MM-DD HH:MM'（%s 时间）" % ctx.tz
        due = local.timestamp()
        now = time.time()
        if due <= now + 60:
            return "ERROR: 时间必须在至少一分钟之后"
        if due > now + max_days * 86400:
            return "ERROR: 最多只能设 %d 天以内的提醒" % max_days
        if not note:
            return "ERROR: note 不能为空"
        rid = ctx.store.add_reminder(due, note)
        return "OK: 提醒 #%d 设在 %s（%s）" % (rid, when, ctx.tz)
    return Tool("set_reminder",
                "给自己设一个定时提醒：到时间你会被叫醒，主动给他发消息（比如他说明早面试，"
                "你可以设在面试结束后问结果）。时间用 " + ctx.tz + " 时区。",
                {"type": "object", "properties": {
                    "when": {"type": "string", "description": ctx.tz + " 时间 'YYYY-MM-DD HH:MM'"},
                    "note": {"type": "string", "description": "到时候要做什么、为什么"}},
                 "required": ["when", "note"]}, fn)


# ── read-only machine checks (owner-defined allowlist) ───────────────
def check_tool(ctx: ToolContext, checks: Dict[str, str], timeout: float = 20) -> Tool:
    async def fn(args: dict) -> str:
        name = args.get("check")
        if name not in checks:
            return "ERROR: 只能用这些检查：%s" % ", ".join(checks)
        proc = await asyncio.create_subprocess_shell(
            checks[name], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return "ERROR: 超时"
        text = out.decode("utf-8", "replace").strip()
        return (text[:2000] + "\n…(截断)") if len(text) > 2000 else (text or "(无输出)")
    return Tool("check_mac",
                "在运行你的这台机器上跑一个只读检查，把原始输出拿回来。只能从列表里选，不能写任意命令。",
                {"type": "object", "properties": {
                    "check": {"type": "string", "enum": list(checks)}},
                 "required": ["check"]}, fn)


# ── on-demand photo ──────────────────────────────────────────────────
PHOTO_GATE = re.compile(
    r"nude|naked|nsfw|lingerie|underwear|bikini|swimsuit|topless|sexy|seductive|cleavage|"
    r"bralette|panties|bed sheets|in bed|shower|bath|school ?uniform|schoolgirl|teenager|"
    r"teen girl|裸|内衣|泳装|比基尼|性感|浴|床上|校服|学生妹", re.I)


def photo_tool(ctx: ToolContext, gen_cmd: List[str], out_dir: Path,
               daily_max: int = 5, suffix: str = "") -> Tool:
    async def fn(args: dict) -> str:
        scene = str(args.get("scene", "")).strip()
        if len(scene) < 15:
            return "REFUSED: 场景描述太短，用英文写清楚地点、穿着、在做什么、谁拍的"
        if PHOTO_GATE.search(scene):
            return "REFUSED: 这类照片不拍（暴露/亲密/校服场景在约定范围之外）"
        day = datetime.now(ZoneInfo(ctx.tz)).strftime("%Y-%m-%d")
        n = int(ctx.store.get(f"photos:{day}", "0"))
        if n >= daily_max:
            return "LIMIT: 今天已经拍了 %d 张（每天最多 %d 张）" % (n, daily_max)
        if any(not t.done() for t in ctx.background):
            return "BUSY: 上一张还在拍"
        ctx.store.put(f"photos:{day}", n + 1)
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        pfile, img = out_dir / f"{stamp}.prompt.txt", out_dir / f"{stamp}.jpg"
        month = datetime.now(ZoneInfo(ctx.tz)).strftime("%B")
        pfile.write_text(f"{scene}\n\n{suffix} It is {month}.".strip(), encoding="utf-8")

        async def worker():
            proc = await asyncio.create_subprocess_exec(
                *gen_cmd, str(pfile), str(img), "ref",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await proc.communicate()
            ok = proc.returncode == 0 and img.is_file()
            ctx.log("photo_done", ok=ok, rc=proc.returncode, img=str(img),
                    out=out.decode("utf-8", "replace")[-300:])
            if ok:
                ctx.store.enqueue(ctx.owner, "", "tool", media_path=str(img))
            else:
                ctx.store.enqueue(ctx.owner, "（刚才那张没拍成……等会儿再给你拍）", "tool")
            if ctx.wake_sender:
                ctx.wake_sender()

        ctx.background[:] = [t for t in ctx.background if not t.done()]
        ctx.background.append(asyncio.ensure_future(worker()))
        return "STARTED: 已经在拍了，大约半分钟后照片会自动发过去（今天第 %d/%d 张）" % (n + 1, daily_max)
    return Tool("take_photo",
                "拍一张你自己此刻的照片发给他（他想看你的样子时用）。照片会在后台生成后自动发出，"
                "你不用也不能自己发图。返回 STARTED 时别说「已发送」，说你去拍了就好。",
                {"type": "object", "properties": {
                    "scene": {"type": "string", "description":
                              "英文场景：谁拍的/怎么拍的、在哪、穿什么、在做什么、光线。不描述长相。"}},
                 "required": ["scene"]}, fn)


def build_tools(ctx: ToolContext, cfg: dict) -> List[Tool]:
    """cfg = config.json["tools"]; each key enables one tool."""
    tools: List[Tool] = []
    if cfg.get("remember", True):
        tools.append(remember_tool(ctx))
        tools.append(forget_tool(ctx))
    if cfg.get("reminders", True):
        tools.append(reminder_tool(ctx))
    if cfg.get("check_mac"):
        tools.append(check_tool(ctx, cfg["check_mac"]))
    if cfg.get("photo"):
        p = cfg["photo"]
        tools.append(photo_tool(ctx, [os.path.expanduser(x) for x in p["cmd"]],
                                Path(p["dir"]).expanduser(), p.get("daily_max", 5),
                                p.get("suffix", "")))
    return tools


def tool_rules(tools: List[Tool]) -> str:
    names = {t.name for t in tools}
    lines = ["- 你有这些工具：" + "、".join(sorted(names)) + "。只在真的需要时用，闲聊不用。"]
    lines.append("- 工具以外的事（读写文件、查网页、发语音）你做不了，直说做不了，"
                 "**绝不假装已经做了或编造结果**；工具返回 ERROR 时也照实说。")
    return "\n".join(lines)


def dumps_args(args) -> str:
    return json.dumps(args, ensure_ascii=False)[:300]
