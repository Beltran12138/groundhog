"""Nightly consolidation: turn the day's raw conversation into durable state.

Once a night the persona re-reads what happened since the last run and
returns structured edits, which code (not the model) applies:

  - memories_add     facts the owner actually said, dated
  - memories_retire  ids of notes that are outdated or wrong
  - followups        future events worth asking about -> self-reminders
  - diary            a few lines in her own voice about her real day
                     (chat + Moltbook journal), read by the next morning letter

Guards live in code: caps per night, a cap on total live memories, reminders
bounded in time, and a rule that memories are about what was said — no
guesses about the owner's feelings. Everything applied is logged.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

from zoneinfo import ZoneInfo

from .store import Store

PROMPT = """\
你在整理自己的记事本。下面是从上次整理到现在，你和 {owner_name} 的聊天记录，以及你在 Moltbook 上的经历。

# 你现有的记事本（#编号 内容）
{memories}

# 你已经设好的提醒
{reminders}

# 最近的聊天（时间是 {tz}）
{turns}

# 你在 Moltbook 上的小结
{journal}

---
现在是 {now}。只输出一个 JSON 对象，不要别的文字：
{{
  "memories_add": ["…"],            // 新的、值得长期记住的事实，每条一句、带具体日期；最多 {max_add} 条
  "memories_retire": [12, 15],      // 已过时、已被纠正、或重复的旧条目编号
  "followups": [{{"when": "YYYY-MM-DD HH:MM", "note": "…"}}],   // 最多 {max_followups} 个
  "diary": "…"                      // 3-6 行，你自己的口吻，今天真实发生的事（聊天 + Moltbook）
}}

规则：
- 记事本只记 {owner_name} **亲口说过**的事实（计划、日期、约定、喜好、发生在他身上的事）。
  **不记你对他情绪/动机的猜测**，不记你自己说过的话，不记闲聊里的玩笑。已经记过的别重复。
- followups 只给**未来有明确时间点**的事（面试、出行、考试、交付……），时间设在那件事结束之后、
  他大概有空的时候（{tz}），note 写清楚要问什么。没有就给空数组。已经有提醒的别重复。
- diary 只写真实发生的事，没发生的不编；没什么事就写一两行。
"""


def _fmt_turns(rows, tz: str, limit_chars: int = 24000) -> str:
    lines = []
    for r in rows:
        t = datetime.fromtimestamp(r["ts"], ZoneInfo(tz)).strftime("%m-%d %H:%M")
        who = "他" if r["role"] == "user" else "你"
        lines.append(f"[{t}] {who}：{r['text']}")
    text = "\n".join(lines)
    return text[-limit_chars:] if len(text) > limit_chars else text


def parse_json(text: str) -> dict:
    """Models wrap JSON in fences or prose; take the outermost object."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object in reply")
    raw = re.sub(r"//[^\n]*", "", m.group(0))     # tolerate the comment style we showed it
    return json.loads(raw)


def nightly_job(store: Store, complete, persona_file: Path, journal_dir: Optional[Path],
                diary_dir: Path, owner_name: str, tz: str, max_add: int = 5,
                max_followups: int = 3, max_live: int = 80, log=lambda *a, **k: None):
    async def run(day: str) -> str:
        since = int(store.get("nightly_last_turn", "0"))
        turns = store.db.execute(
            "SELECT * FROM turns WHERE id > ? AND source != 'openclaw-import' ORDER BY id",
            (since,)).fetchall() if since else store.turns_since(0)
        journal = ""
        if journal_dir and journal_dir.is_dir():
            cutoff = time.time() - 36 * 3600
            journal = "\n\n".join(p.read_text("utf-8").split("<!--")[0].strip()
                                  for p in sorted(journal_dir.glob("*.md"))
                                  if p.stat().st_mtime > cutoff)
        if not turns and not journal:
            return "skip: nothing new"
        mems = store.memories()
        rems = store.db.execute(
            "SELECT * FROM reminders WHERE fired_at IS NULL ORDER BY due_ts").fetchall()
        fmt_ts = lambda ts: datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M")  # noqa
        prompt = PROMPT.format(
            owner_name=owner_name, tz=tz, max_add=max_add, max_followups=max_followups,
            memories="\n".join(f"#{m['id']} {m['text']}" for m in mems) or "（空）",
            reminders="\n".join(f"- {fmt_ts(r['due_ts'])} {r['note']}" for r in rems) or "（无）",
            turns=_fmt_turns(turns, tz) or "（无）", journal=journal or "（无）",
            now=datetime.now(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M"))
        text, usage = await complete(
            [{"role": "system", "content": persona_file.read_text("utf-8")},
             {"role": "user", "content": prompt}], max_tokens=3000)
        edits = parse_json(text)
        applied = apply_edits(store, edits, tz, max_add, max_followups, max_live)
        diary = str(edits.get("diary") or "").strip()
        if diary:
            diary_dir.mkdir(parents=True, exist_ok=True)
            (diary_dir / f"{day}.md").write_text(diary + "\n", encoding="utf-8")
        if turns:
            store.put("nightly_last_turn", turns[-1]["id"])
        log("nightly", day=day, turns=len(turns), journal_chars=len(journal), **applied,
            diary_chars=len(diary), usage=usage)
        return f"turns={len(turns)} {applied}"
    return run


def apply_edits(store: Store, edits: dict, tz: str, max_add: int, max_followups: int,
                max_live: int) -> dict:
    live_ids = {m["id"] for m in store.memories(limit=10000)}
    retired = 0
    for mid in edits.get("memories_retire") or []:
        if isinstance(mid, int) and mid in live_ids:
            store.db.execute("UPDATE memories SET retired=? WHERE id=?", (time.time(), mid))
            retired += 1
    existing = {m["text"] for m in store.memories(limit=10000)}
    added = 0
    for t in (edits.get("memories_add") or [])[:max_add]:
        t = str(t).strip()
        if 4 <= len(t) <= 300 and t not in existing:
            store.add_memory(t, source="nightly")
            existing.add(t)
            added += 1
    # keep the notebook bounded: retire the oldest beyond max_live
    live = store.memories(limit=10000)
    overflow = len(live) - max_live
    for m in live[:max(0, overflow)]:
        store.db.execute("UPDATE memories SET retired=? WHERE id=?", (time.time(), m["id"]))
    followups = 0
    now = time.time()
    for f in (edits.get("followups") or [])[:max_followups]:
        try:
            due = datetime.strptime(str(f["when"]), "%Y-%m-%d %H:%M").replace(
                tzinfo=ZoneInfo(tz)).timestamp()
        except (KeyError, ValueError, TypeError):
            continue
        if now + 600 < due < now + 30 * 86400 and str(f.get("note", "")).strip():
            store.add_reminder(due, "[追问] " + str(f["note"]).strip())
            followups += 1
    return {"added": added, "retired": retired, "overflow_retired": max(0, overflow),
            "followups": followups}


def latest_diary(diary_dir: Path, before_day: str) -> Optional[str]:
    """The most recent diary entry strictly before `before_day` (YYYY-MM-DD)."""
    if not diary_dir.is_dir():
        return None
    files = [p for p in sorted(diary_dir.glob("*.md")) if p.stem < before_day]
    return files[-1].read_text("utf-8").strip() if files else None
