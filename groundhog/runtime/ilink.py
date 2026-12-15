"""WeChat iLink channel: long-poll in, sendmessage out.

Uses only the protocol layer of `wechatbot-sdk` (HTTP calls, QR login,
message parsing). The SDK's own run loop keeps the poll cursor and the
context_token in memory, so a restart loses both; here they are persisted in
the Store after every poll.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Optional

from wechatbot import WeChatBot
from wechatbot.errors import ApiError
from wechatbot.protocol import ILinkApi
from wechatbot.types import Credentials, MessageType

from .store import Store

Log = Callable[..., None]


class SessionExpired(Exception):
    """errcode -14: the bot token is dead; a new QR login is needed."""


class Channel:
    def __init__(self, creds: Credentials, store: Store, log: Log,
                 api: Optional[ILinkApi] = None):
        self.creds = creds
        self.store = store
        self.log = log
        self.api = api or ILinkApi(bot_agent="groundhog-runtime/0.1")
        # Borrow the SDK's parser; it is pure apart from the instance it hangs on.
        self._parser = WeChatBot(message_cache_size=0)

    # ── presence (non-fatal, as in the SDK) ───────────────────────────
    async def online(self) -> None:
        try:
            await self.api.notify_start(self.creds.base_url, self.creds.token)
        except Exception as e:
            self.log("notify_start_failed", error=repr(e))

    async def offline(self) -> None:
        try:
            await self.api.notify_stop(self.creds.base_url, self.creds.token)
        except Exception as e:
            self.log("notify_stop_failed", error=repr(e))

    # ── inbound ───────────────────────────────────────────────────────
    async def poll_once(self) -> int:
        """One long-poll (server holds up to ~35s). Returns new message count."""
        cursor = self.store.get("cursor", "")
        try:
            updates = await self.api.get_updates(self.creds.base_url, self.creds.token, cursor)
        except ApiError as e:
            if e.is_session_expired:
                raise SessionExpired(str(e)) from e
            raise
        buf = updates.get("get_updates_buf")
        new = 0
        for raw in updates.get("msgs", []) or []:
            new += self._ingest(raw)
        if buf:  # advance the cursor only after the batch is safely stored
            self.store.put("cursor", buf)
        return new

    def _ingest(self, raw: dict) -> int:
        mt = raw.get("message_type")
        uid = raw.get("from_user_id") if mt == MessageType.USER else raw.get("to_user_id")
        if uid and raw.get("context_token"):
            self.store.put(f"ctx:{uid}", raw["context_token"])
        msg = self._parser._parse_message(raw)
        if msg is None:  # bot-side echo of our own message, etc.
            return 0
        msg_id = msg.message_id or f"{msg.user_id}:{raw.get('create_time_ms')}:{raw.get('seq')}"
        added = self.store.add_inbound(msg_id, msg.user_id, msg.type, msg.text, raw)
        self.log("inbound", msg_id=msg_id, user=msg.user_id, kind=msg.type,
                 chars=len(msg.text), dup=not added)
        return int(added)

    # ── outbound ──────────────────────────────────────────────────────
    async def send_text(self, user_id: str, text: str) -> Optional[str]:
        """Send one text message. Raises ApiError on rejection."""
        ctx = self.store.get(f"ctx:{user_id}", "")
        msg = self.api.build_text_message(user_id, ctx, text)
        try:
            resp = await self.api.send_message(self.creds.base_url, self.creds.token, msg)
        except ApiError as e:
            if e.is_session_expired:
                raise SessionExpired(str(e)) from e
            raise
        mid = resp.get("message_id")
        return None if mid is None else str(mid)

    async def send_image(self, user_id: str, path: str) -> Optional[str]:
        """Encrypt (AES-128-ECB) -> getuploadurl -> CDN POST -> sendmessage.

        Written here rather than via the SDK because wechatbot-sdk 0.5.0's
        Python uploader only understands `upload_param`, while the server now
        answers with `upload_full_url` alone (protocol.md: prefer full URL).
        """
        import hashlib
        from pathlib import Path
        from urllib.parse import quote

        import aiohttp
        from wechatbot.crypto import encode_aes_key_base64, encode_aes_key_hex, \
            encrypt_aes_ecb, generate_aes_key
        from wechatbot.protocol import CDN_BASE_URL
        from wechatbot.types import MediaType, MessageItemType

        data = Path(path).read_bytes()
        key = generate_aes_key()
        cipher = encrypt_aes_ecb(data, key)
        filekey = os.urandom(16).hex()
        try:
            info = await self.api.get_upload_url(
                self.creds.base_url, self.creds.token, filekey=filekey,
                media_type=int(MediaType.IMAGE), to_user_id=user_id, rawsize=len(data),
                rawfilemd5=hashlib.md5(data).hexdigest(), filesize=len(cipher),
                no_need_thumb=True, aeskey=encode_aes_key_hex(key))
        except ApiError as e:
            if e.is_session_expired:
                raise SessionExpired(str(e)) from e
            raise
        url = (info.get("upload_full_url") or "").strip()
        if not url:
            if not info.get("upload_param"):
                raise RuntimeError(f"getuploadurl returned no upload URL: keys={sorted(info)}")
            url = (f"{CDN_BASE_URL}/upload?encrypted_query_param={quote(info['upload_param'])}"
                   f"&filekey={quote(filekey)}")
        param, err = None, None
        for _ in range(3):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                    async with s.post(url, data=cipher,
                                      headers={"Content-Type": "application/octet-stream"}) as r:
                        if 400 <= r.status < 500:
                            raise RuntimeError("CDN upload %s: %s" % (
                                r.status, r.headers.get("x-error-message", "")))
                        param = r.headers.get("x-encrypted-param") if r.status == 200 else None
                        if param:
                            break
                        err = f"CDN upload HTTP {r.status}, no x-encrypted-param"
            except RuntimeError:
                raise
            except Exception as e:  # network: retry
                err = repr(e)
        if not param:
            raise RuntimeError(err or "CDN upload failed")
        item = {"type": int(MessageItemType.IMAGE), "image_item": {
            "media": {"encrypt_query_param": param, "aes_key": encode_aes_key_base64(key),
                      "encrypt_type": 1},
            "mid_size": len(cipher)}}
        ctx = self.store.get(f"ctx:{user_id}", "")
        msg = self.api.build_media_message(user_id, ctx, [item])
        try:
            resp = await self.api.send_message(self.creds.base_url, self.creds.token, msg)
        except ApiError as e:
            if e.is_session_expired:
                raise SessionExpired(str(e)) from e
            raise
        self.log("image_uploaded", bytes=len(data), full_url=bool(info.get("upload_full_url")))
        mid = resp.get("message_id")
        return None if mid is None else str(mid)


def window_state(store: Store, user_id: str, now: Optional[float] = None) -> dict[str, Any]:
    """Where we stand in iLink's send window for this user.

    The 24h rule is documented; the per-turn message cap is not. It was
    measured at 10 (see app.SEND_CAP_PER_TURN), counted here as sent_since_user.
    """
    now = time.time() if now is None else now
    last = store.get(f"last_user_at:{user_id}")
    age = None if last is None else now - float(last)
    return {
        "hours_since_user": None if age is None else round(age / 3600, 2),
        "open": age is not None and age < 24 * 3600,
        "sent_since_user": int(store.get(f"sent_since_user:{user_id}", "0")),
    }
