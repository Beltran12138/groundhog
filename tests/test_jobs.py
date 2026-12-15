"""Daily job scheduling + photo/letter delivery — no network."""
import asyncio
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("aiohttp")

from groundhog.runtime.jobs import DailyJob, letter_job, photo_job  # noqa: E402
from groundhog.runtime.store import Store  # noqa: E402

NY = ZoneInfo("America/New_York")
OWNER = "o@im.wechat"


def ts(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=NY).timestamp()


async def noop(day):
    return "ok"


def test_due_window_and_once_per_day(tmp_path):
    store = Store(tmp_path / "s.db")
    job = DailyJob("j", "08:00", "America/New_York", noop, grace_min=90)
    assert job.due_date(store, ts(2026, 12, 16, 7, 59)) is None
    assert job.due_date(store, ts(2026, 12, 16, 8, 0)) == "2026-12-16"
    assert job.due_date(store, ts(2026, 12, 16, 9, 29)) == "2026-12-16"
    assert job.due_date(store, ts(2026, 12, 16, 9, 31)) is None      # past grace: no stale send
    store.put("job:j:2026-12-16", "done")
    assert job.due_date(store, ts(2026, 12, 16, 8, 5)) is None       # already ran today


def test_photo_job_fail_closed(tmp_path):
    store = Store(tmp_path / "s.db")
    state = tmp_path / "photo_today.json"
    run = photo_job(store, OWNER, state, "America/New_York")
    assert asyncio.run(run("2026-12-16")).startswith("skip")         # no file
    img = tmp_path / "p.jpg"
    img.write_bytes(b"jpg")
    state.write_text(json.dumps({"date": "2026-12-15", "ok": True, "path": str(img)}))
    assert asyncio.run(run("2026-12-16")).startswith("skip")         # stale date
    state.write_text(json.dumps({"date": "2026-12-16", "ok": True, "path": str(img),
                                 "scene": {"place_zh": "咖啡店", "shot_zh": "自拍"}}))
    assert asyncio.run(run("2026-12-16")).startswith("queued")
    row = store.pending()[0]
    assert row["media_path"] == str(img)
    assert "咖啡店" in store.turns_since(0)[-1]["text"]


def test_letter_job_checks_staleness_and_records(tmp_path):
    store = Store(tmp_path / "s.db")
    prompt, persona, sent = tmp_path / "p.txt", tmp_path / "soul.md", tmp_path / "sent"
    persona.write_text("I am the persona", encoding="utf-8")
    prompt.write_text("写信" * 300, encoding="utf-8")
    seen = {}

    async def complete(messages, model=None, max_tokens=None):
        seen["model"], seen["sys"] = model, messages[0]["content"]
        return "good morning.", {"ms": 1}

    run = letter_job(store, OWNER, prompt, persona, sent, complete, "some-model",
                     "America/New_York")
    today = datetime.now(NY).strftime("%Y-%m-%d")
    os.utime(prompt, (1, 1))                                          # mtime in 1970 → stale
    assert asyncio.run(run(today)).startswith("skip: prompt is stale")
    prompt.write_text("写信" * 300, encoding="utf-8")                 # fresh mtime
    assert asyncio.run(run(today)).startswith("queued")
    assert seen == {"model": "some-model", "sys": "I am the persona"}
    assert store.pending(now=10**12)[0]["text"] == "good morning."
    assert (sent / f"{today}.txt").read_text(encoding="utf-8") == "good morning."
    assert store.turns_since(0)[-1]["text"] == "good morning."
