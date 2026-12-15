"""Nightly consolidation + diary hand-off + forget tool — no network."""
import asyncio
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from groundhog.runtime.jobs import with_diary
from groundhog.runtime.nightly import apply_edits, latest_diary, nightly_job, parse_json
from groundhog.runtime.store import Store
from groundhog.runtime.tools import ToolContext, forget_tool

TZ = "America/New_York"


def future(hours):
    return (datetime.now(ZoneInfo(TZ)) + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")


def test_parse_json_tolerates_fences_and_comments():
    raw = '好的\n```json\n{"memories_add": ["a"], // note\n "diary": "x"}\n```'
    assert parse_json(raw) == {"memories_add": ["a"], "diary": "x"}


def test_apply_edits_caps_and_bounds(tmp_path):
    s = Store(tmp_path / "s.db")
    old = s.add_memory("他住在旧公寓")
    edits = {"memories_add": ["他周三面试", "他周三面试", "x", "a" * 400, "他下月去沙巴"],
             "memories_retire": [old, 9999, "bad"],
             "followups": [{"when": future(30), "note": "问面试"},
                           {"when": "2001-01-01 10:00", "note": "past"},
                           {"when": future(24 * 60), "note": "too far"},
                           {"when": "garbage", "note": "x"}]}
    r = apply_edits(s, edits, TZ, max_add=5, max_followups=5, max_live=80)
    assert r["added"] == 2 and r["retired"] == 1 and r["followups"] == 1
    assert [m["text"] for m in s.memories()] == ["他周三面试", "他下月去沙巴"]
    assert s.due_reminders(now=time.time() + 31 * 3600)[0]["note"] == "[追问] 问面试"


def test_live_memory_cap_retires_oldest(tmp_path):
    s = Store(tmp_path / "s.db")
    for i in range(5):
        s.add_memory(f"fact number {i}")
    apply_edits(s, {"memories_add": ["fact number new"]}, TZ, 5, 3, max_live=3)
    assert [m["text"] for m in s.memories()] == ["fact number 3", "fact number 4", "fact number new"]


def test_nightly_run_end_to_end(tmp_path):
    s = Store(tmp_path / "s.db")
    s.add_turn("user", "我周三下午两点面试")
    s.add_turn("assistant", "加油")
    persona = tmp_path / "soul.md"
    persona.write_text("persona", encoding="utf-8")
    journal = tmp_path / "journal"
    journal.mkdir()
    (journal / "x.md").write_text("在 Moltbook 上回了两条评论\n<!-- used -->", encoding="utf-8")
    seen = {}

    async def complete(messages, max_tokens=None, model=None):
        seen["prompt"] = messages[-1]["content"]
        return json.dumps({"memories_add": ["他 12-16 周三 14:00 面试"], "memories_retire": [],
                           "followups": [{"when": future(20), "note": "问面试结果"}],
                           "diary": "今天他说要面试。"}, ensure_ascii=False), {}

    run = nightly_job(s, complete, persona, journal, tmp_path / "diary", "他", TZ)
    out = asyncio.run(run("2026-12-16"))
    assert "added': 1" in out and "followups': 1" in out
    assert "我周三下午两点面试" in seen["prompt"] and "回了两条评论" in seen["prompt"]
    assert (tmp_path / "diary" / "2026-12-16.md").read_text(encoding="utf-8").strip() == "今天他说要面试。"
    # second night with nothing new: no model call
    seen.clear()
    (journal / "x.md").unlink()
    assert asyncio.run(run("2026-12-17")) == "skip: nothing new" and not seen


def test_diary_goes_before_output_instruction(tmp_path):
    p = "前文\n\n只输出消息正文。不要输出解释。"
    out = with_diary(p, "昨天去了画廊")
    assert out.index("昨天去了画廊") < out.index("只输出消息正文")
    assert with_diary(p, None) == p
    d = tmp_path / "diary"
    d.mkdir()
    (d / "2026-12-15.md").write_text("A", encoding="utf-8")
    (d / "2026-12-16.md").write_text("B", encoding="utf-8")
    assert latest_diary(d, "2026-12-16") == "A"


def test_forget_tool(tmp_path):
    s = Store(tmp_path / "s.db")
    mid = s.add_memory("记错的事")
    t = forget_tool(ToolContext(store=s, owner="o", log=lambda *a, **k: None))
    assert asyncio.run(t.fn({"id": mid})).startswith("OK")
    assert asyncio.run(t.fn({"id": mid})).startswith("ERROR")
    assert s.memories() == []
