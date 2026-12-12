#!/usr/bin/env python3
"""
Moonwell USDC (Base) liquidity -> Telegram bot.

Checks the chain every --interval seconds. When available liquidity (USDC sitting in the
mUSDC market, i.e. what can be withdrawn right now) goes ABOVE --threshold, it sends:

    Moonwell USDC liquidity available
    Liquidity 4,980 USDC

Python 3.8+ standard library only. No API keys except your own Telegram bot token.

Setup:
  1. In Telegram, talk to @BotFather -> /newbot -> copy the token.
  2. Send any message to your new bot, then run:
         python moonwell_liquidity_bot.py --token <TOKEN> --get-chat-id
  3. Test:   python moonwell_liquidity_bot.py --token <TOKEN> --chat <CHAT_ID> --test
  4. Run:    python moonwell_liquidity_bot.py --token <TOKEN> --chat <CHAT_ID>
     (or set env vars TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID and omit the flags)

Replies: send the bot any message from your chat and it answers with current
liquidity, supplied, borrowed and utilization (only your TELEGRAM_CHAT_ID is answered).

Modes ("above" means liquidity >= threshold):
  --mode repeat  (default) message when liquidity rises above threshold, repeat every
                 --repeat-minutes (default 15) while it stays above, and send one final
                 message when it drops below. Then wait for the next rise.
  --mode cross   message once each time liquidity rises above threshold
  --mode always  message on every check while liquidity is above threshold (noisy)
  --step 50      in cross mode, also message again if liquidity grows a further 50 %+ while above
"""

import argparse, json, os, sys, time, urllib.request, urllib.parse
from datetime import datetime, timezone

MUSDC = "0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22"   # Moonwell mUSDC (native USDC) on Base
USDC  = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"   # native USDC on Base, 6 decimals
SEL_GETCASH, SEL_UNDERLYING = "0x3b1d21a2", "0x6f307dc3"
SEL_TOTALBORROWS, SEL_TOTALRESERVES = "0x47bd3718", "0x8f840ddd"
RPCS = ["https://mainnet.base.org", "https://base-rpc.publicnode.com",
        "https://base.llamarpc.com", "https://base.drpc.org"]
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "moonwell_bot_state.json")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def http_json(url, payload=None, timeout=15):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json", "User-Agent": "moonwell-liquidity-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def eth_call(to, data):
    last = None
    for url in RPCS:
        try:
            res = http_json(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                  "params": [{"to": to, "data": data}, "latest"]})
            if "error" in res:
                raise RuntimeError(res["error"])
            return res["result"]
        except Exception as e:
            last = f"{url}: {e}"
    raise RuntimeError(f"all RPCs failed ({last})")


def available_usdc():
    return int(eth_call(MUSDC, SEL_GETCASH), 16) / 1e6


def verify_market():
    u = "0x" + eth_call(MUSDC, SEL_UNDERLYING)[-40:]
    if u.lower() != USDC.lower():
        sys.exit(f"Safety stop: market underlying {u} is not native USDC.")


def tg_send(token, chat, text):
    res = http_json(f"https://api.telegram.org/bot{token}/sendMessage",
                    {"chat_id": chat, "text": text, "disable_web_page_preview": True})
    if not res.get("ok"):
        raise RuntimeError(f"Telegram error: {res}")


def market_stats():
    """Extra numbers for on-demand replies: available, supplied, borrowed, utilization."""
    cash = int(eth_call(MUSDC, SEL_GETCASH), 16)
    borrows = int(eth_call(MUSDC, SEL_TOTALBORROWS), 16)
    reserves = int(eth_call(MUSDC, SEL_TOTALRESERVES), 16)
    supplied = cash + borrows - reserves
    util = borrows / supplied * 100 if supplied > 0 else 0.0
    return cash / 1e6, supplied / 1e6, borrows / 1e6, util


def reply_text(threshold):
    cash, supplied, borrowed, util = market_stats()
    status = "ABOVE" if cash >= threshold else "below"
    return (f"Current Moonwell USDC liquidity\nLiquidity {cash:,.0f} USDC ({status} {threshold:,.0f})\n"
            f"Supplied {supplied:,.0f} | Borrowed {borrowed:,.0f} | Utilization {util:.2f}%")


def handle_messages(a, state, wait):
    """Long-poll Telegram for up to `wait` seconds. If YOUR chat sent anything,
    reply once with current liquidity. Messages from other chats are ignored."""
    offset = state.get("tg_offset", 0)
    url = (f"https://api.telegram.org/bot{a.token}/getUpdates?timeout={int(wait)}"
           f"&offset={offset}&allowed_updates=%5B%22message%22%5D")
    res = http_json(url, timeout=int(wait) + 15)
    if not res.get("ok"):
        raise RuntimeError(f"getUpdates failed: {res}")
    asked = False
    for u in res.get("result", []):
        state["tg_offset"] = u["update_id"] + 1          # mark as handled
        msg = u.get("message") or {}
        cid = str(msg.get("chat", {}).get("id"))
        if cid == str(a.chat).strip() and msg.get("text"):
            asked = True
            print(f"[{now()}] message received from your chat {cid}", flush=True)
        else:
            print(f"[{now()}] IGNORED message from chat {cid} "
                  f"(TELEGRAM_CHAT_ID secret is set to a different value)", flush=True)
    if asked:                                              # one reply even if you sent several
        tg_send(a.token, a.chat, reply_text(a.threshold))
        print(f"[{now()}] replied to your message", flush=True)
    return asked


def tg_chat_ids(token):
    res = http_json(f"https://api.telegram.org/bot{token}/getUpdates")
    seen = {}
    for u in res.get("result", []):
        msg = u.get("message") or u.get("channel_post") or {}
        c = msg.get("chat")
        if c:
            seen[c["id"]] = c.get("username") or c.get("title") or c.get("first_name")
    return seen


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {"above": False, "last_alert_amount": 0}


def save_state(s):
    try:
        with open(STATE, "w") as f:
            json.dump(s, f)
    except Exception as e:
        print(f"[{now()}] could not save state: {e}", file=sys.stderr)


def message(amount, kind="start", threshold=1000):
    if kind == "repeat":
        return f"Moonwell USDC liquidity still available\nLiquidity {amount:,.0f} USDC"
    if kind == "stop":
        return (f"Moonwell USDC liquidity gone (below {threshold:,.0f} USDC)\n"
                f"Liquidity {amount:,.0f} USDC. Alerts paused until it rises again.")
    return f"Moonwell USDC liquidity available\nLiquidity {amount:,.0f} USDC"


def decide(amount, state, a, t=None):
    """Return the message to send now (or None); mutates state.
    'Above' means liquidity >= threshold."""
    t = time.time() if t is None else t
    above = amount >= a.threshold
    was_above = state.get("above", False)
    kind = None
    if a.mode == "repeat":
        if above and not was_above:
            kind = "start"                                    # crossed upward
        elif above and t - state.get("last_sent_ts", 0) >= a.repeat_minutes * 60 - 5:
            kind = "repeat"                                   # still above, 15 min since last msg
        elif not above and was_above:
            kind = "stop"                                     # dropped below: final message
    elif above:
        if a.mode == "always":
            kind = "start"
        elif not was_above:
            kind = "start"
        elif a.step > 0 and state.get("last_alert_amount", 0) > 0 and \
                amount >= state["last_alert_amount"] * (1 + a.step / 100):
            kind = "start"
    state["above"] = above
    if kind:
        state["last_sent_ts"] = t
        state["last_alert_amount"] = amount
    if not above:
        state["last_alert_amount"] = 0
    return message(amount, kind, a.threshold) if kind else None


def main():
    p = argparse.ArgumentParser(description="Moonwell USDC (Base) liquidity Telegram bot")
    p.add_argument("--token", default=os.getenv("TELEGRAM_BOT_TOKEN"))
    p.add_argument("--chat", default=os.getenv("TELEGRAM_CHAT_ID"))
    p.add_argument("--threshold", type=float, default=1000)
    p.add_argument("--interval", type=int, default=20, help="seconds between checks (default 20)")
    p.add_argument("--mode", choices=["repeat", "cross", "always"], default="repeat")
    p.add_argument("--repeat-minutes", type=float, default=15,
                   help="repeat mode: resend every N minutes while liquidity stays >= threshold")
    p.add_argument("--step", type=float, default=0, help="cross mode: re-alert after +N%% growth")
    p.add_argument("--once", action="store_true", help="single check then exit (cron)")
    p.add_argument("--run-for", type=int, default=0,
                   help="run for N seconds then exit (GitHub Actions); 0 = forever")
    p.add_argument("--announce", action="store_true",
                   help="send a 'Bot is running' message when the run starts")
    p.add_argument("--tz", default="Europe/Amsterdam", help="time zone for the announce message")
    p.add_argument("--no-replies", action="store_true",
                   help="do not answer messages you send to the bot")
    p.add_argument("--test", action="store_true", help="send current liquidity once and exit")
    p.add_argument("--get-chat-id", action="store_true")
    a = p.parse_args()
    a.token = (a.token or "").strip()
    a.chat = (a.chat or "").strip()

    if not a.token:
        sys.exit("Missing bot token (--token or TELEGRAM_BOT_TOKEN).")
    if a.get_chat_id:
        ids = tg_chat_ids(a.token)
        if not ids:
            print("No chats found. Send any message to your bot in Telegram first, then rerun.")
        for cid, name in ids.items():
            print(f"chat_id {cid}  ({name})")
        return
    if not a.chat:
        sys.exit("Missing chat id (--chat or TELEGRAM_CHAT_ID). Use --get-chat-id.")

    verify_market()
    if a.test:
        amt = available_usdc()
        tg_send(a.token, a.chat, message(amt))
        print(f"[{now()}] test sent: {amt:,.2f} USDC")
        return

    print(f"[{now()}] watching mUSDC, threshold {a.threshold:,.0f} USDC, every {a.interval}s, mode {a.mode}")
    try:
        me = http_json(f"https://api.telegram.org/bot{a.token}/getMe")
        print(f"[{now()}] Telegram bot OK: @{me['result']['username']}; "
              f"replying only to chat id ending ...{a.chat[-4:]}", flush=True)
    except Exception as e:
        print(f"[{now()}] Telegram token check FAILED: {e}", file=sys.stderr, flush=True)
    state = load_state()
    end = time.time() + a.run_for if a.run_for else None
    if a.announce:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(a.tz)
            until = (datetime.fromtimestamp(end, tz).strftime("%H:%M") + f" ({a.tz} time)") if end else "you stop me"
            tg_send(a.token, a.chat,
                    f"Bot is running\nWatching until {until}\n"
                    f"Liquidity now {available_usdc():,.0f} USDC. Send me any message for an update.")
        except Exception as e:
            print(f"[{now()}] announce failed: {e}", file=sys.stderr, flush=True)
    next_check = 0
    while True:
        if time.time() >= next_check:
            next_check = time.time() + a.interval
            try:
                amt = available_usdc()
                msg = decide(amt, state, a)
                if msg:
                    tg_send(a.token, a.chat, msg)
                    print(f"[{now()}] ALERT sent: {amt:,.2f} USDC", flush=True)
                else:
                    print(f"[{now()}] {amt:,.2f} USDC", flush=True)
            except Exception as e:
                print(f"[{now()}] error: {e}", file=sys.stderr, flush=True)
            save_state(state)
        if end and time.time() >= end:
            break
        # Wait until the next check, but answer your Telegram messages instantly meanwhile.
        wait = 0 if a.once else max(0, next_check - time.time())
        if end:
            wait = min(wait, max(0, end - time.time()))
        try:
            if a.no_replies:
                time.sleep(wait)
            else:
                handle_messages(a, state, wait)
                save_state(state)
        except Exception as e:
            print(f"[{now()}] telegram error: {e}", file=sys.stderr, flush=True)
            time.sleep(min(wait, 5))
        if a.once:
            break


if __name__ == "__main__":
    main()
