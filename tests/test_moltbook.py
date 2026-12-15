"""Moltbook tool guard: allowlist, write budget, trimming — fake client, no network."""
import asyncio
import json

import pytest

pytest.importorskip("aiohttp")

from groundhog.runtime.moltbook import Budget, _allowed, _trim, moltbook_tool  # noqa: E402
from groundhog.runtime.store import Store  # noqa: E402
from groundhog.runtime.tools import ToolContext  # noqa: E402

U = "37f85fb2-856b-4891-b5ab-95bb6f8c0a35"


class FakeClient:
    def __init__(self):
        self.calls = []

    async def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        return 200, {"ok": True, "avatar_url": "x", "content": "y" * 5000}


def tool(tmp_path, limits):
    ctx = ToolContext(store=Store(tmp_path / "s.db"), owner="o", log=lambda *a, **k: None)
    client = FakeClient()
    return moltbook_tool(ctx, client, Budget(limits)), client


def test_allowlist():
    assert _allowed("GET", "/home")
    assert _allowed("GET", f"/posts/{U}/comments?sort=new&limit=20")
    assert _allowed("POST", f"/posts/{U}/comments")
    assert _allowed("DELETE", f"/comments/{U}")
    assert not _allowed("DELETE", "/agents/me")
    assert not _allowed("POST", "/agents/me/settings")
    assert not _allowed("GET", "/posts/abc")          # truncated id rejected


def test_budget_and_blocked_paths(tmp_path):
    t, client = tool(tmp_path, {"comment": 1, "post": 0})
    run = lambda a: asyncio.run(t.fn(a))  # noqa: E731
    assert run({"method": "PATCH", "path": "/agents/me"}).startswith("ERROR")
    assert json.loads(run({"method": "POST", "path": f"/api/v1/posts/{U}/comments",
                           "body": {"content": "hi"}}))["status"] == 200
    assert "额度已用完" in run({"method": "POST", "path": f"/posts/{U}/comments",
                             "body": {"content": "again"}})
    assert "额度已用完" in run({"method": "POST", "path": "/posts", "body": {"title": "t"}})
    assert [c[0] for c in client.calls] == ["POST"]   # blocked calls never hit the network


def test_get_drops_body_and_trims():
    out = _trim({"a": "z" * 3000, "avatar_url": "u", "l": list(range(50))})
    assert "avatar_url" not in out and len(out["a"]) < 1300 and len(out["l"]) == 20
