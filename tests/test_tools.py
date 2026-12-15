"""Tools + agent loop — no network. The model is a scripted fake."""
import asyncio
import json
import sys
import time

import pytest

pytest.importorskip("aiohttp")

from groundhog.runtime.brain import BrainConfig, ChatBrain  # noqa: E402
from groundhog.runtime.store import Store  # noqa: E402
from groundhog.runtime.tools import (  # noqa: E402
    ToolContext, check_tool, photo_tool, reminder_tool, remember_tool)

OWNER = "o@im.wechat"


def ctx_for(tmp_path):
    store = Store(tmp_path / "s.db")
    return ToolContext(store=store, owner=OWNER, log=lambda *a, **k: None), store


def run(coro):
    return asyncio.run(coro)


def test_remember_bounds_and_storage(tmp_path):
    ctx, store = ctx_for(tmp_path)
    t = remember_tool(ctx)
    assert run(t.fn({"text": "hi"})).startswith("ERROR")
    assert run(t.fn({"text": "他周三下午两点面试"})).startswith("OK")
    assert [m["text"] for m in store.memories()] == ["他周三下午两点面试"]


def test_reminder_validation(tmp_path):
    ctx, store = ctx_for(tmp_path)
    t = reminder_tool(ctx, max_days=30)
    assert run(t.fn({"when": "tomorrow", "note": "x"})).startswith("ERROR")
    assert run(t.fn({"when": "2001-01-01 10:00", "note": "x"})).startswith("ERROR")   # past
    assert run(t.fn({"when": "2099-01-01 10:00", "note": "x"})).startswith("ERROR")   # too far
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    soon = (datetime.now(ZoneInfo(ctx.tz)) + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
    assert run(t.fn({"when": soon, "note": "问面试结果"})).startswith("OK")
    assert store.due_reminders(now=time.time() + 3 * 3600)[0]["note"] == "问面试结果"


def test_check_only_runs_allowlisted(tmp_path):
    ctx, _ = ctx_for(tmp_path)
    t = check_tool(ctx, {"echo": f'"{sys.executable}" -c "print(42)"'})
    assert t.parameters["properties"]["check"]["enum"] == ["echo"]
    assert run(t.fn({"check": "rm -rf /"})).startswith("ERROR")
    assert run(t.fn({"check": "echo"})) == "42"


def test_photo_gate_limit_and_delivery(tmp_path):
    ctx, store = ctx_for(tmp_path)
    gen = tmp_path / "gen.py"
    gen.write_text("import sys; open(sys.argv[2],'wb').write(b'x'*10)", encoding="utf-8")
    t = photo_tool(ctx, [sys.executable, str(gen)], tmp_path / "photos", daily_max=1)
    assert run(t.fn({"scene": "short"})).startswith("REFUSED")
    assert run(t.fn({"scene": "a mirror selfie in lingerie at night"})).startswith("REFUSED")

    async def go():
        r = await t.fn({"scene": "A front-camera selfie at a library window seat, afternoon"})
        await asyncio.gather(*ctx.background)
        return r
    assert run(go()).startswith("STARTED")
    assert store.pending(now=10**12)[0]["media_path"].endswith(".jpg")
    assert run(t.fn({"scene": "A front-camera selfie at a library window seat, again"})).startswith("LIMIT")


class FakeModel:
    """Scripted replies: each item is a message dict the 'API' returns."""
    def __init__(self, script):
        self.script, self.seen = list(script), []

    async def __call__(self, messages, tools=None, model=None, max_tokens=None):
        self.seen.append({"n_msgs": len(messages), "tools": bool(tools),
                          "last": messages[-1]})
        return self.script.pop(0), {"ms": 1}


def make_brain(tmp_path, script, tools):
    soul = tmp_path / "SOUL.md"
    soul.write_text("I am the persona", encoding="utf-8")
    brain = ChatBrain(BrainConfig(persona_files=[str(soul)], api_key="k"),
                      STORE, lambda *a, **k: None, tools=tools)
    brain._post = FakeModel(script)
    return brain


def test_loop_runs_tool_then_answers(tmp_path):
    global STORE
    ctx, STORE = ctx_for(tmp_path)
    call = {"id": "c1", "type": "function",
            "function": {"name": "remember", "arguments": json.dumps({"text": "他下周去沙巴"})}}
    brain = make_brain(tmp_path, [{"content": "", "tool_calls": [call]},
                                  {"content": "记住啦"}], [remember_tool(ctx)])
    out = run(brain([{"text": "我下周去沙巴"}]))
    assert out == ["记住啦"]
    assert [m["text"] for m in STORE.memories()] == ["他下周去沙巴"]
    tool_msg = brain._post.seen[1]["last"]
    assert tool_msg["role"] == "tool" and tool_msg["content"].startswith("OK")
    # the new memory appears in the system prompt on the next turn
    assert "他下周去沙巴" in brain.system_prompt()


def test_loop_is_bounded_and_last_round_has_no_tools(tmp_path):
    global STORE
    ctx, STORE = ctx_for(tmp_path)
    call = {"id": "c", "type": "function",
            "function": {"name": "remember", "arguments": json.dumps({"text": "loop forever please"})}}
    script = [{"content": "", "tool_calls": [call]}] * 4 + [{"content": "好"}]
    brain = make_brain(tmp_path, script, [remember_tool(ctx)])
    assert run(brain([{"text": "x"}])) == ["好"]
    assert [s["tools"] for s in brain._post.seen] == [True, True, True, True, False]


def test_unknown_tool_and_bad_args_do_not_crash(tmp_path):
    global STORE
    ctx, STORE = ctx_for(tmp_path)
    call = {"id": "c", "type": "function", "function": {"name": "rm_rf", "arguments": "{oops"}}
    brain = make_brain(tmp_path, [{"content": "", "tool_calls": [call]}, {"content": "做不了"}],
                       [remember_tool(ctx)])
    assert run(brain([{"text": "x"}])) == ["做不了"]
    assert "没有叫 rm_rf 的工具" in brain._post.seen[1]["last"]["content"]


def test_due_reminder_wakes_persona(tmp_path):
    global STORE
    ctx, STORE = ctx_for(tmp_path)
    STORE.add_reminder(time.time() - 5, "问他面试怎么样")
    brain = make_brain(tmp_path, [{"content": "面试怎么样？"}], [remember_tool(ctx)])
    sent = []
    assert run(brain.fire_due_reminders(sent.append)) == 1
    assert sent == [["面试怎么样？"]]
    assert STORE.due_reminders() == []
    assert "问他面试怎么样" in brain._post.seen[0]["last"]["content"]
