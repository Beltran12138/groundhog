"""ChatBrain context assembly — no network."""
import asyncio

import pytest

pytest.importorskip("aiohttp")

from groundhog.runtime.brain import BrainConfig, ChatBrain, bubble_delays, split_bubbles  # noqa: E402
from groundhog.runtime.importer import _text  # noqa: E402
from groundhog.runtime.store import Store  # noqa: E402


def make(tmp_path, **kw):
    soul = tmp_path / "SOUL.md"
    soul.write_text("I am the persona", encoding="utf-8")
    store = Store(tmp_path / "s.db")
    cfg = BrainConfig(persona_files=[str(soul)], api_key="k", **kw)
    return ChatBrain(cfg, store, lambda *a, **k: None), store, soul


def test_split_bubbles():
    assert split_bubbles("a\n\nb\n\nc", 4) == ["a", "b", "c"]
    assert split_bubbles("1\n\n2\n\n3\n\n4\n\n5", 3) == ["1", "2", "3\n\n4\n\n5"]
    assert split_bubbles("x\n\n```py\ncode\n```", 4) == ["x\n\n```py\ncode\n```"]
    assert split_bubbles("  ", 4) == []


def test_bubble_delays_increase():
    t = bubble_delays(["hi", "a longer second bubble", "x"], 100.0)
    assert t[0] == 100.0 and t[0] < t[1] < t[2]


def test_prefix_is_stable_and_clock_is_last(tmp_path):
    brain, store, _ = make(tmp_path)
    store.add_turn("user", "在吗", ts=1000)
    store.add_turn("assistant", "在", ts=1001)
    m1 = brain.build_messages("早", now=5000)
    m2 = brain.build_messages("早", now=9000)
    assert m1[:-1] == m2[:-1]                      # everything but the last msg identical
    assert m1[-1]["content"] != m2[-1]["content"]  # clock lives only in the last msg
    assert m1[0]["role"] == "system" and "I am the persona" in m1[0]["content"]
    assert "没有任何工具" in m1[0]["content"]


def test_system_reloads_when_file_changes(tmp_path):
    import os
    brain, _, soul = make(tmp_path)
    a = brain.system_prompt()
    soul.write_text("I am the new persona", encoding="utf-8")
    os.utime(soul, (1, 1))
    assert brain.system_prompt() != a


def test_history_window_jumps_in_steps(tmp_path):
    brain, store, _ = make(tmp_path, history_max_turns=10, history_trim_step=4)
    for i in range(6):
        store.add_turn("user", f"u{i}")
        store.add_turn("assistant", f"a{i}")
    h = brain.history()                            # 12 turns > 10 → drop 6 at once
    assert len(h) == 6 and h[0] == {"role": "user", "content": "u3"}
    store.add_turn("user", "u6")
    store.add_turn("assistant", "a6")
    assert brain.history()[0]["content"] == "u3"   # prefix unchanged on next turn


def test_call_records_turns_only_on_success(tmp_path):
    brain, store, _ = make(tmp_path)

    async def ok(messages, **kw):
        return {"content": "嗯\n\n你呢"}, {"ms": 1}

    async def boom(messages, **kw):
        raise RuntimeError("down")

    brain._post = boom
    with pytest.raises(RuntimeError):
        asyncio.run(brain([{"text": "hi"}]))
    assert store.turns_since(0) == []
    brain._post = ok
    assert asyncio.run(brain([{"text": "hi"}, {"text": "在吗"}])) == ["嗯", "你呢"]
    assert [(r["role"], r["text"]) for r in store.turns_since(0)] == [
        ("user", "hi\n在吗"), ("assistant", "嗯\n\n你呢")]


def test_importer_text_extraction():
    assert _text("你好") == "你好"
    parts = [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": "去呀"},
             {"type": "toolCall", "name": "exec"}]
    assert _text(parts) == "去呀"
    import json
    assert _text(json.dumps(parts)) == "去呀"
