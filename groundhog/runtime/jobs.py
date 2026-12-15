"""Daily proactive jobs: the morning photo and the morning letter.

The prompt itself is still built by the companion's own pipeline (crontab
07:00 -> out/today_prompt.txt, state/photo_today.json). This module only
delivers: it is the part OpenClaw's cron used to do.

A job runs once per local day, inside a grace window after its time, so a
runtime restarted at 08:20 still sends the 08:00 letter but one restarted at
noon does not send a stale one.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable, Optional

from zoneinfo import ZoneInfo

from .store import Store

JobFn = Callable[[str], Awaitable[str]]   # (local_date) -> short result note


@dataclass
class DailyJob:
    name: str
    at: str            # "HH:MM"
    tz: str
    run: JobFn
    grace_min: int = 90

    def due_date(self, store: Store, now: float) -> Optional[str]:
        local = datetime.fromtimestamp(now, ZoneInfo(self.tz))
        hh, mm = map(int, self.at.split(":"))
        target = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if not (target <= local < target + timedelta(minutes=self.grace_min)):
            return None
        day = local.strftime("%Y-%m-%d")
        return None if store.get(f"job:{self.name}:{day}") else day


def _today(tz: str, now: Optional[float] = None) -> str:
    return datetime.fromtimestamp(time.time() if now is None else now,
                                  ZoneInfo(tz)).strftime("%Y-%m-%d")


def photo_job(store: Store, owner: str, state_json: Path, tz: str) -> JobFn:
    async def run(day: str) -> str:
        try:
            d = json.loads(state_json.read_text("utf-8"))
        except Exception as e:
            return f"skip: no photo state ({e!r})"
        img = Path(d.get("path") or "")
        if d.get("date") != day or not d.get("ok") or not img.is_file():
            return f"skip: date={d.get('date')} ok={d.get('ok')} exists={img.is_file()}"
        store.enqueue(owner, "", "proactive", media_path=str(img))
        scene = d.get("scene", {})
        note = f"[你发给他一张照片：{scene.get('place_zh', '')}，{scene.get('shot_zh', '')}]"
        store.add_turn("user", "(系统：早上你主动给他发了今天的照片)", source="proactive")
        store.add_turn("assistant", note, source="proactive")
        return f"queued {img.name}"
    return run


def letter_job(store: Store, owner: str, prompt_file: Path, persona_file: Path,
               sent_dir: Path, complete, model: str, tz: str) -> JobFn:
    """complete = ChatBrain.complete (messages, model=, max_tokens=) -> (text, usage)."""
    async def run(day: str) -> str:
        if not prompt_file.is_file():
            return "skip: no prompt file"
        mday = datetime.fromtimestamp(prompt_file.stat().st_mtime, ZoneInfo(tz)).strftime("%Y-%m-%d")
        if mday != day:
            return f"skip: prompt is stale ({mday})"
        prompt = prompt_file.read_text("utf-8")
        if len(prompt) < 500:
            return f"skip: prompt too short ({len(prompt)})"
        messages = [{"role": "system", "content": persona_file.read_text("utf-8")},
                    {"role": "user", "content": prompt}]
        text, usage = await complete(messages, model=model, max_tokens=8000)
        if not text.strip():
            raise RuntimeError(f"empty letter, usage={usage}")
        store.enqueue(owner, text, "proactive", not_before=time.time() + 30)
        store.add_turn("user", "(系统：早上你主动给他发了每日分享)", source="proactive")
        store.add_turn("assistant", text, source="proactive")
        sent_dir.mkdir(parents=True, exist_ok=True)
        (sent_dir / f"{day}.txt").write_text(text, encoding="utf-8")
        return f"queued {len(text)} chars, usage={usage}"
    return run
