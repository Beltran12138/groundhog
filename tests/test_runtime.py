"""Runtime tests against a fake iLink API — no network, no WeChat."""
import asyncio
import time

import pytest

pytest.importorskip("wechatbot")

from wechatbot.errors import ApiError  # noqa: E402
from wechatbot.types import Credentials  # noqa: E402

from groundhog.runtime.app import Runtime, echo_brain  # noqa: E402
from groundhog.runtime.ilink import Channel, window_state  # noqa: E402
from groundhog.runtime.store import Store  # noqa: E402

OWNER = "owner@im.wechat"


def raw_msg(mid, text, user=OWNER, ctx="CTX1"):
    return {"message_id": mid, "from_user_id": user, "to_user_id": "bot@im.bot",
            "message_type": 1, "create_time_ms": int(time.time() * 1000),
            "context_token": ctx,
            "item_list": [{"type": 1, "text_item": {"text": text}}]}


class FakeApi:
    def __init__(self, batches, reject_texts=()):
        self.batches = list(batches)
        self.sent = []
        self.cursors = []
        self.reject_texts = set(reject_texts)

    async def get_updates(self, base_url, token, cursor):
        self.cursors.append(cursor)
        if self.batches:
            return {"msgs": self.batches.pop(0), "get_updates_buf": f"buf{len(self.cursors)}"}
        await asyncio.sleep(0.05)
        return {"msgs": [], "get_updates_buf": ""}

    @staticmethod
    def build_text_message(user_id, ctx, text):
        return {"to_user_id": user_id, "context_token": ctx, "text": text}

    async def notify_start(self, base_url, token):
        return {}

    async def notify_stop(self, base_url, token):
        return {}

    async def send_message(self, base_url, token, msg):
        if msg["text"] in self.reject_texts:
            raise ApiError("rejected", errcode=-2)
        self.sent.append(msg)
        return {"message_id": 100 + len(self.sent)}


def make(tmp_path, api):
    store = Store(tmp_path / "s.db")
    log = lambda *a, **k: None  # noqa: E731
    creds = Credentials(token="t", base_url="http://x", account_id="b", user_id=OWNER)
    return store, Channel(creds, store, log, api=api), log


def test_dedupe_and_window(tmp_path):
    store = Store(tmp_path / "s.db")
    assert store.add_inbound("m1", OWNER, "text", "hi", {}, now=1000)
    assert not store.add_inbound("m1", OWNER, "text", "hi", {}, now=1001)
    assert window_state(store, OWNER, now=1000 + 3600)["open"]
    assert not window_state(store, OWNER, now=1000 + 25 * 3600)["open"]
    assert window_state(store, "nobody")["hours_since_user"] is None


def test_poll_persists_cursor_and_context(tmp_path):
    api = FakeApi([[raw_msg("m1", "hello")]])
    store, ch, _ = make(tmp_path, api)
    assert asyncio.run(ch.poll_once()) == 1
    assert store.get("cursor") == "buf1"
    assert store.get(f"ctx:{OWNER}") == "CTX1"
    # a restarted channel resumes from the stored cursor
    assert Store(tmp_path / "s.db").get("cursor") == "buf1"


def test_end_to_end_echo_with_debounce_and_stranger(tmp_path):
    api = FakeApi([[raw_msg("m1", "a"), raw_msg("m2", "b"),
                    raw_msg("m3", "spam", user="stranger@im.wechat")]])
    store, ch, log = make(tmp_path, api)
    rt = Runtime(store, ch, echo_brain, log, owner=OWNER, debounce_s=0.1)

    async def go():
        task = asyncio.ensure_future(rt.run())
        for _ in range(100):
            await asyncio.sleep(0.05)
            if api.sent:
                break
        rt.stopped = True
        await task

    asyncio.run(go())
    assert [m["text"] for m in api.sent] == ["echo: a\nb"]      # two msgs merged
    assert api.sent[0]["to_user_id"] == OWNER                     # stranger ignored
    assert store.unhandled() == []
    assert window_state(store, OWNER)["sent_since_user"] == 1


def test_rejected_send_is_not_retried(tmp_path):
    api = FakeApi([], reject_texts={"nope"})
    store, ch, log = make(tmp_path, api)
    store.add_inbound("m1", OWNER, "text", "x", {})
    oid = store.enqueue(OWNER, "nope", "manual")
    rt = Runtime(store, ch, echo_brain, log, owner=OWNER)
    asyncio.run(rt._send_one(store.pending()[0]))
    row = store.db.execute("SELECT status FROM outbox WHERE id=?", (oid,)).fetchone()
    assert row["status"] == "rejected" and api.sent == []


def test_cap_skips_and_user_message_resets_it(tmp_path):
    api = FakeApi([])
    store, ch, log = make(tmp_path, api)
    store.add_inbound("m1", OWNER, "text", "x", {})
    store.put(f"sent_since_user:{OWNER}", 10)
    oid = store.enqueue(OWNER, "eleventh", "manual")
    rt = Runtime(store, ch, echo_brain, log, owner=OWNER)
    asyncio.run(rt._send_one(store.pending()[0]))
    row = store.db.execute("SELECT status FROM outbox WHERE id=?", (oid,)).fetchone()
    assert row["status"] == "skipped_cap" and api.sent == []
    store.add_inbound("m2", OWNER, "text", "back", {})
    assert window_state(store, OWNER)["sent_since_user"] == 0


def test_closed_window_skips_without_calling_api(tmp_path):
    api = FakeApi([])
    store, ch, log = make(tmp_path, api)
    store.put(f"last_user_at:{OWNER}", time.time() - 30 * 3600)
    oid = store.enqueue(OWNER, "good morning", "proactive")
    rt = Runtime(store, ch, echo_brain, log, owner=OWNER)
    asyncio.run(rt._send_one(store.pending()[0]))
    row = store.db.execute("SELECT status FROM outbox WHERE id=?", (oid,)).fetchone()
    assert row["status"] == "skipped_window" and api.sent == []
