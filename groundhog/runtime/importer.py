"""Seed conversation history from an OpenClaw agent database.

OpenClaw's sqlite uses STRICT tables that older Python sqlite builds cannot
open, so this shells out to the `sqlite3` CLI and parses its JSON output.
Only WeChat turns are taken: a user message that arrived over openclaw-weixin
(not a heartbeat or other internal prompt) plus the assistant text that
followed it in the same session. Thinking blocks and tool calls are dropped.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

QUERY = """
SELECT session_id, seq, created_at,
       json_extract(event_json,'$.message.role') AS role,
       json_extract(event_json,'$.message.__openclaw.transport.channel') AS channel,
       json_extract(event_json,'$.message.provenance.kind') AS prov,
       json_extract(event_json,'$.message.content') AS content
FROM transcript_events
WHERE json_extract(event_json,'$.type')='message'
  AND json_extract(event_json,'$.message.role') IN ('user','assistant')
  AND session_id IN (
      SELECT DISTINCT session_id FROM transcript_events
      WHERE json_extract(event_json,'$.message.__openclaw.transport.channel')='openclaw-weixin')
ORDER BY session_id, seq;
"""

SILENT = {"NO_REPLY", "HEARTBEAT_OK", ""}


def _text(content) -> str:
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (json.JSONDecodeError, TypeError):
            return content.strip()
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content
                         if isinstance(p, dict) and p.get("type") == "text").strip()
    return ""


def load_pairs(db: Path) -> List[Tuple[float, str, str]]:
    out = subprocess.run(["sqlite3", "-json", str(db), QUERY],
                         capture_output=True, text=True, check=True).stdout
    rows = json.loads(out or "[]")
    pairs, cur = [], None          # cur = [ts, user_text, [assistant texts]]
    for r in rows:
        if r["role"] == "user":
            if cur and cur[2]:
                pairs.append((cur[0], cur[1], "\n\n".join(cur[2])))
            is_wx = r["channel"] == "openclaw-weixin" and r["prov"] is None
            cur = [r["created_at"] / 1000, _text(r["content"]), []] if is_wx else None
        elif cur is not None:
            t = _text(r["content"])
            if t not in SILENT:
                cur[2].append(t)
    if cur and cur[2]:
        pairs.append((cur[0], cur[1], "\n\n".join(cur[2])))
    pairs.sort(key=lambda p: p[0])
    return pairs


def describe(pairs) -> str:
    if not pairs:
        return "0 pairs"
    f = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d")  # noqa: E731
    return f"{len(pairs)} pairs, {f(pairs[0][0])} → {f(pairs[-1][0])}"
