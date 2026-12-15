"""CLI:  python -m groundhog.runtime --home ~/.groundhog-runtime <command>

  login                      QR-bind a new bot (prints a URL to scan)
  import-openclaw <acct.json> take over an OpenClaw weixin account (token,
                             context_token, poll cursor) — stop OpenClaw first
  run                        start the always-on loop (P0: echo brain)
  send <text>                queue a proactive message to the owner
  status                     counts + send-window state
"""
from __future__ import annotations

import os

# python.org builds on macOS ship without a CA bundle, so every TLS handshake
# fails. aiohttp builds its SSL context at import time, so this must run
# before anything imports aiohttp.
if "SSL_CERT_FILE" not in os.environ:
    try:
        import certifi
        os.environ["SSL_CERT_FILE"] = certifi.where()
    except ImportError:
        pass

import argparse  # noqa: E402
import asyncio  # noqa: E402
import json  # noqa: E402
from datetime import datetime, timezone
from pathlib import Path

from wechatbot.auth import load_credentials, login, save_credentials
from wechatbot.protocol import ILinkApi
from wechatbot.types import Credentials

import time  # noqa: E402

from .app import EventLog, Runtime, echo_brain  # noqa: E402
from .brain import BrainConfig, ChatBrain, split_bubbles  # noqa: E402
from .ilink import Channel, window_state  # noqa: E402
from .importer import describe, load_pairs  # noqa: E402
from .jobs import DailyJob, letter_job, photo_job  # noqa: E402
from .store import Store  # noqa: E402
from .tools import ToolContext, build_tools  # noqa: E402
from .moltbook import MoltbookClient, session_job as mb_session_job  # noqa: E402
from .nightly import nightly_job  # noqa: E402


def _paths(home: Path) -> dict:
    return {"creds": home / "credentials.json", "db": home / "state.db",
            "log": home / "logs" / "events.jsonl"}


async def _creds(home: Path) -> Credentials:
    c = await load_credentials(_paths(home)["creds"])
    if c is None:
        raise SystemExit("no credentials — run `login` or `import-openclaw` first")
    return c


async def cmd_login(home: Path, _a) -> None:
    c = await login(ILinkApi(bot_agent="groundhog-runtime/0.1"),
                    cred_path=_paths(home)["creds"], force=True)
    print(f"bound bot {c.account_id} for user {c.user_id}")


async def cmd_import(home: Path, a) -> None:
    acct = Path(a.account_json).expanduser()
    data = json.loads(acct.read_text("utf-8"))
    stem = acct.name[: -len(".json")]                      # e.g. <hex>-im-bot
    account_id = stem.replace("-im-bot", "@im.bot")
    creds = Credentials(token=data["token"], base_url=data["baseUrl"],
                        account_id=account_id, user_id=data["userId"],
                        saved_at=datetime.now(timezone.utc).isoformat())
    await save_credentials(creds, _paths(home)["creds"])
    store = Store(_paths(home)["db"])
    ctx_file = acct.with_name(stem + ".context-tokens.json")
    if ctx_file.exists():
        for uid, tok in json.loads(ctx_file.read_text("utf-8")).items():
            store.put(f"ctx:{uid}", tok)
    sync_file = acct.with_name(stem + ".sync.json")
    if sync_file.exists():
        store.put("cursor", json.loads(sync_file.read_text("utf-8"))["get_updates_buf"])
    print(f"imported {account_id} → {home}  (owner {creds.user_id}; "
          f"ctx={'yes' if ctx_file.exists() else 'no'}, cursor={'yes' if sync_file.exists() else 'no'})")


def _brain(home: Path, store: Store, log, owner: str = "", with_tools: bool = False):
    """ChatBrain if home/config.json names persona files, else the echo brain.
    Tools are only attached for the live runtime (`run`), never for dry runs."""
    cfg_path = home / "config.json"
    if not cfg_path.exists():
        return echo_brain
    cfg = json.loads(cfg_path.read_text("utf-8"))
    key = json.loads((home / "secrets.json").read_text("utf-8"))["deepseek_api_key"]
    tools = []
    if with_tools and "tools" in cfg:
        ctx = ToolContext(store=store, owner=owner, log=log,
                          tz=cfg.get("jobs", {}).get("tz", "America/New_York"))
        tools = build_tools(ctx, cfg["tools"])
        _brain.ctx = ctx  # so cmd_run can hand it the sender's wake-up
    return ChatBrain(BrainConfig(api_key=key, **cfg.get("brain", {})), store, log, tools=tools)


def _jobs(home: Path, store: Store, brain, owner: str) -> list:
    cfg_path = home / "config.json"
    if not cfg_path.exists() or brain is echo_brain:
        return []
    j = json.loads(cfg_path.read_text("utf-8")).get("jobs") or {}
    x = lambda s: Path(s).expanduser()  # noqa: E731
    tz, out = j.get("tz", "America/New_York"), []
    if "photo" in j:
        p = j["photo"]
        out.append(DailyJob("morning_photo", p["at"], tz,
                            photo_job(store, owner, x(p["state_json"]), tz)))
    if "letter" in j:
        L = j["letter"]
        out.append(DailyJob("morning_letter", L["at"], tz,
                            letter_job(store, owner, x(L["prompt_file"]), x(L["persona_file"]),
                                       x(L["sent_dir"]), brain.complete, L["model"], tz,
                                       diary_dir=x(L["diary_dir"]) if L.get("diary_dir") else None)))
    full = json.loads(cfg_path.read_text("utf-8"))
    nt = full.get("nightly")
    if nt:
        out.append(DailyJob("nightly", nt["at"], nt["tz"], nightly_job(
            store, brain.complete, x(nt["persona_file"]),
            x(nt["journal_dir"]) if nt.get("journal_dir") else None, x(nt["diary_dir"]),
            brain.cfg.owner_name, nt.get("content_tz", tz), log=brain.log),
            grace_min=nt.get("grace_min", 180)))
    mb = full.get("moltbook")
    if mb:
        ctx = getattr(_brain, "ctx", None) or ToolContext(store=store, owner=owner, log=brain.log)
        client = MoltbookClient(x(mb["key_file"]), proxy=mb.get("proxy"))
        owner_name = brain.cfg.owner_name
        for name, s in mb["sessions"].items():
            out.append(DailyJob(f"moltbook_{name}", s["at"], mb["tz"], mb_session_job(
                brain, ctx, client, s["task"], x(mb["persona_file"]), x(mb["journal_dir"]),
                owner_name, mb["account"], s["limits"], mb.get("max_rounds", 25), mb["tz"]),
                grace_min=s.get("grace_min", 120)))
    return out


async def cmd_run(home: Path, _a) -> None:
    p = _paths(home)
    creds = await _creds(home)
    store, log = Store(p["db"]), EventLog(p["log"])
    brain = _brain(home, store, log, owner=creds.user_id, with_tools=True)
    jobs = _jobs(home, store, brain, creds.user_id)
    log("jobs", names=[f"{j.name}@{j.at} {j.tz}" for j in jobs],
        tools=[t.name for t in getattr(brain, "tools", [])])
    rt = Runtime(store, Channel(creds, store, log), brain, log,
                 owner=creds.user_id, jobs=jobs)
    if getattr(brain, "tools", None):
        _brain.ctx.wake_sender = rt.wake_sender.set

        async def reminders():
            return await brain.fire_due_reminders(rt.enqueue_bubbles)
        rt.hooks.append(reminders)
    await rt.run()


async def cmd_run_job(home: Path, a) -> None:
    """Run one job immediately, outside its schedule. Side effects are real
    (Moltbook writes happen; letters/photos go to the outbox for `run` to send)."""
    p = _paths(home)
    creds = await _creds(home)
    store, log = Store(p["db"]), EventLog(p["log"])
    brain = _brain(home, store, log, owner=creds.user_id, with_tools=True)
    jobs = {j.name: j for j in _jobs(home, store, brain, creds.user_id)}
    if a.name not in jobs:
        raise SystemExit(f"no job {a.name}; have {sorted(jobs)}")
    day = time.strftime("%Y-%m-%d")
    print(await jobs[a.name].run(day))


async def cmd_letter_dry(home: Path, _a) -> None:
    """Write today's letter without sending or recording it."""
    store = Store(_paths(home)["db"])
    brain = _brain(home, store, lambda *x, **k: None)
    L = json.loads((home / "config.json").read_text("utf-8"))["jobs"]["letter"]
    prompt = Path(L["prompt_file"]).expanduser().read_text("utf-8")
    persona = Path(L["persona_file"]).expanduser().read_text("utf-8")
    text, usage = await brain.complete(
        [{"role": "system", "content": persona}, {"role": "user", "content": prompt}],
        model=L["model"], max_tokens=8000)
    print(json.dumps(usage, ensure_ascii=False))
    print(f"--- {len(text)} chars ---")
    print(text)


async def cmd_try(home: Path, a) -> None:
    """Dry run: what would she answer? Nothing is stored or sent."""
    store = Store(_paths(home)["db"])
    brain = _brain(home, store, lambda *x, **k: None)
    if brain is echo_brain:
        raise SystemExit("no config.json — echo brain only")
    messages = brain.build_messages(a.text, time.time())
    reply, usage = await brain.complete(messages)
    print(json.dumps(usage, ensure_ascii=False))
    for b in split_bubbles(reply, brain.cfg.max_bubbles):
        print("▸", b)


async def cmd_import_history(home: Path, a) -> None:
    store = Store(_paths(home)["db"])
    if store.db.execute("SELECT COUNT(*) AS n FROM turns").fetchone()["n"]:
        raise SystemExit("turns table not empty — refusing to import twice")
    pairs = load_pairs(Path(a.agent_db).expanduser())
    print("found", describe(pairs))
    for ts, u, r in pairs[-a.last:]:
        store.add_turn("user", u, source="openclaw-import", ts=ts)
        store.add_turn("assistant", r, source="openclaw-import", ts=ts + 1)
    print(f"imported last {min(a.last, len(pairs))} pairs")


async def cmd_send(home: Path, a) -> None:
    creds = await _creds(home)
    out_id = Store(_paths(home)["db"]).enqueue(creds.user_id, a.text, "manual")
    print(f"queued outbox #{out_id}; a running `run` sends it within ~5s")


async def cmd_status(home: Path, _a) -> None:
    creds = await _creds(home)
    store = Store(_paths(home)["db"])
    print(json.dumps({"bot": creds.account_id, "owner": creds.user_id,
                      **store.counts(), "window": window_state(store, creds.user_id)},
                     ensure_ascii=False, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser(prog="groundhog.runtime")
    ap.add_argument("--home", default=os.environ.get("GROUNDHOG_HOME", "~/.groundhog-runtime"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    imp = sub.add_parser("import-openclaw")
    imp.add_argument("account_json")
    sub.add_parser("run")
    s = sub.add_parser("send")
    s.add_argument("text")
    sub.add_parser("status")
    t = sub.add_parser("try")
    t.add_argument("text")
    ih = sub.add_parser("import-history")
    ih.add_argument("agent_db")
    ih.add_argument("--last", type=int, default=30)
    sub.add_parser("letter-dry")
    rj = sub.add_parser("run-job", help="run one daily job now (real side effects)")
    rj.add_argument("name")
    a = ap.parse_args()
    home = Path(a.home).expanduser()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    fn = {"login": cmd_login, "import-openclaw": cmd_import, "run": cmd_run,
          "send": cmd_send, "status": cmd_status, "try": cmd_try,
          "import-history": cmd_import_history, "letter-dry": cmd_letter_dry,
          "run-job": cmd_run_job}[a.cmd]
    try:
        asyncio.run(fn(home, a))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
