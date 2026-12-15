"""The always-on loop: three cooperating tasks around one SQLite file.

    poller  ── getupdates ──▶ inbox
    worker  ── inbox ──▶ brain ──▶ outbox
    sender  ── outbox ──▶ sendmessage

They never call each other; they only read and write the Store. That keeps
each one restartable and makes every step replayable from the database.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Awaitable, Callable, List, Optional  # noqa: F401

from wechatbot.errors import ApiError

from .brain import bubble_delays
from .ilink import Channel, SessionExpired, window_state
from .store import Store

# A brain gets the unhandled inbox rows for one user and returns replies.
Brain = Callable[[List], Awaitable[List[str]]]

MAX_SEND_ATTEMPTS = 3
# iLink accepts at most this many bot messages per user turn: measured
# 2026-12-15, the 11th send after one user message came back ret=-2.
SEND_CAP_PER_TURN = 10


async def echo_brain(rows: List) -> List[str]:
    """P0 brain: proves the plumbing, nothing else."""
    return ["echo: " + "\n".join(r["text"] for r in rows)]


class EventLog:
    """Append-only JSONL trace — the raw material for replay and eval later."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, "a", encoding="utf-8")

    def __call__(self, event: str, **fields) -> None:
        rec = {"t": round(time.time(), 3), "event": event, **fields}
        self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.f.flush()
        print(json.dumps(rec, ensure_ascii=False), flush=True)


class Runtime:
    def __init__(self, store: Store, channel: Channel, brain: Brain, log: EventLog,
                 owner: str, debounce_s: float = 2.0, jobs: Optional[list] = None):
        self.store, self.channel, self.brain, self.log = store, channel, brain, log
        self.owner = owner            # only this WeChat user may talk to the bot
        self.debounce_s = debounce_s  # wait for a burst of messages to finish
        self.jobs = jobs or []        # DailyJob list (see jobs.py)
        self.hooks: list = []         # async callables polled by the scheduler (e.g. reminders)
        self.wake_worker = asyncio.Event()
        self.wake_sender = asyncio.Event()
        self.stopped = False

    # ── tasks ─────────────────────────────────────────────────────────
    async def poller(self) -> None:
        backoff = 1.0
        while not self.stopped:
            try:
                if await self.channel.poll_once():
                    self.wake_worker.set()
                backoff = 1.0
            except SessionExpired as e:
                self.log("session_expired", error=str(e))
                self.stopped = True
                return
            except Exception as e:  # network blips: back off, keep going
                self.log("poll_error", error=repr(e), backoff=backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    async def worker(self) -> None:
        while not self.stopped:
            await self._wait(self.wake_worker, 5.0)
            rows = self.store.unhandled()
            if not rows:
                continue
            # Debounce: people send several short messages in a row.
            newest = max(r["received_at"] for r in rows)
            if time.time() - newest < self.debounce_s:
                await asyncio.sleep(self.debounce_s)
                self.wake_worker.set()
                continue
            mine = [r for r in rows if r["user_id"] == self.owner]
            strangers = [r["id"] for r in rows if r["user_id"] != self.owner]
            if strangers:
                self.log("ignored_stranger", ids=strangers)
                self.store.mark_handled(strangers)
            if not mine:
                continue
            t0 = time.time()
            try:
                replies = await self.brain(mine)
            except Exception as e:
                self.log("brain_error", error=repr(e), inbox_ids=[r["id"] for r in mine])
                await asyncio.sleep(10)
                continue  # rows stay unhandled; retried next round
            replies = [t for t in replies if t.strip()]
            for text, at in zip(replies, bubble_delays(replies, time.time())):
                self.store.enqueue(self.owner, text, "reply", not_before=at)
            self.store.mark_handled([r["id"] for r in mine])
            self.log("brain", inbox_ids=[r["id"] for r in mine], replies=len(replies),
                     ms=int((time.time() - t0) * 1000))
            self.wake_sender.set()

    async def sender(self) -> None:
        while not self.stopped:
            await self._wait(self.wake_sender, 1.0)  # 1s: bubbles carry not_before
            for row in self.store.pending():
                await self._send_one(row)

    async def _send_one(self, row) -> None:
        uid = row["user_id"]
        win = window_state(self.store, uid)
        if win["hours_since_user"] is not None and not win["open"]:
            self.store.finish(row["id"], "skipped_window", error=json.dumps(win))
            self.log("send_skipped_window", out_id=row["id"], **win)
            return
        if win["sent_since_user"] >= SEND_CAP_PER_TURN:
            self.store.finish(row["id"], "skipped_cap", error=json.dumps(win))
            self.log("send_skipped_cap", out_id=row["id"], **win)
            return
        try:
            if row["media_path"]:
                mid = await self.channel.send_image(uid, row["media_path"])
            else:
                mid = await self.channel.send_text(uid, row["text"])
        except SessionExpired as e:
            self.log("session_expired", error=str(e))
            self.stopped = True
            return
        except ApiError as e:
            if e.is_send_rejected:
                self.store.finish(row["id"], "rejected", error=str(e))
                self.log("send_rejected", out_id=row["id"], **win)
                return
            self._retry_or_fail(row, repr(e))
            return
        except Exception as e:
            self._retry_or_fail(row, repr(e))
            return
        self.store.finish(row["id"], "sent", server_msg_id=mid)
        self.store.put(f"sent_since_user:{uid}", win["sent_since_user"] + 1)
        self.log("sent", out_id=row["id"], chars=len(row["text"]),
                 sent_since_user=win["sent_since_user"] + 1,
                 hours_since_user=win["hours_since_user"])

    async def scheduler(self) -> None:
        while not self.stopped:
            for job in self.jobs:
                day = job.due_date(self.store, time.time())
                if not day:
                    continue
                # Mark before running, so a crash mid-job can never send twice.
                self.store.put(f"job:{job.name}:{day}", "running")
                try:
                    note = await job.run(day)
                    self.store.put(f"job:{job.name}:{day}", "done: " + note[:200])
                    self.log("job", name=job.name, day=day, result=note)
                    self.wake_sender.set()
                except Exception as e:
                    self.store.put(f"job:{job.name}:{day}", "failed: " + repr(e)[:200])
                    self.log("job_failed", name=job.name, day=day, error=repr(e))
            for hook in self.hooks:
                try:
                    if await hook():
                        self.wake_sender.set()
                except Exception as e:
                    self.log("hook_failed", hook=getattr(hook, "__name__", "?"), error=repr(e))
            await asyncio.sleep(20)

    def enqueue_bubbles(self, bubbles: List[str], source: str = "proactive") -> None:
        for text, at in zip(bubbles, bubble_delays(bubbles, time.time())):
            self.store.enqueue(self.owner, text, source, not_before=at)
        self.wake_sender.set()

    def _retry_or_fail(self, row, err: str) -> None:
        n = self.store.bump_attempt(row["id"], err)
        if n >= MAX_SEND_ATTEMPTS:
            self.store.finish(row["id"], "failed", error=err)
            self.log("send_failed", out_id=row["id"], attempts=n, error=err)
            if row["media_path"]:  # the persona already promised a photo: don't go silent
                self.store.enqueue(row["user_id"], "（照片拍好了但发不出去……等会儿再试）", "system")
        else:
            self.log("send_retry", out_id=row["id"], attempts=n, error=err)

    # ── plumbing ──────────────────────────────────────────────────────
    @staticmethod
    async def _wait(ev: asyncio.Event, timeout: float) -> None:
        try:
            await asyncio.wait_for(ev.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        ev.clear()

    async def run(self) -> None:
        self.log("start", owner=self.owner)
        await self.channel.online()
        tasks = [asyncio.ensure_future(c())
                 for c in (self.poller, self.worker, self.sender, self.scheduler)]
        try:
            while not self.stopped:
                await asyncio.sleep(1)
        finally:
            for t in tasks:
                t.cancel()
            await self.channel.offline()
            self.log("stop")
