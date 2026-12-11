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

Modes:
  --mode cross   (default) message once each time liquidity rises from <= threshold to > threshold
  --mode always  message on every check while liquidity is above threshold (noisy)
  --step 50      in cross mode, also message again if liquidity grows a further 50 %+ while above
"""

import argparse, json, os, sys, time, urllib.request, urllib.parse
from datetime import datetime, timezone

MUSDC = "0xEdc817A28E8B93B03976FBd4a3dDBc9f7D176c22"   # Moonwell mUSDC (native USDC) on Base
USDC  = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"   # native USDC on Base, 6 decimals
SEL_GETCASH, SEL_UNDERLYING = "0x3b1d21a2", "0x6f307dc3"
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


def message(amount):
    return f"Moonwell USDC liquidity available\nLiquidity {amount:,.0f} USDC"


def decide(amount, state, a):
    """Return True if we should send a message now; mutates state."""
    above = amount > a.threshold
    send = False
    if above:
        if a.mode == "always":
            send = True
        elif not state["above"]:
            send = True                                       # crossed upward
        elif a.step > 0 and state["last_alert_amount"] > 0 and \
                amount >= state["last_alert_amount"] * (1 + a.step / 100):
            send = True                                       # grew a lot more while above
    state["above"] = above
    if send:
        state["last_alert_amount"] = amount
    if not above:
        state["last_alert_amount"] = 0
    return send


def main():
    p = argparse.ArgumentParser(description="Moonwell USDC (Base) liquidity Telegram bot")
    p.add_argument("--token", default=os.getenv("TELEGRAM_BOT_TOKEN"))
    p.add_argument("--chat", default=os.getenv("TELEGRAM_CHAT_ID"))
    p.add_argument("--threshold", type=float, default=1000)
    p.add_argument("--interval", type=int, default=20, help="seconds between checks (default 20)")
    p.add_argument("--mode", choices=["cross", "always"], default="cross")
    p.add_argument("--step", type=float, default=0, help="cross mode: re-alert after +N%% growth")
    p.add_argument("--once", action="store_true", help="single check then exit (cron/Actions)")
    p.add_argument("--test", action="store_true", help="send current liquidity once and exit")
    p.add_argument("--get-chat-id", action="store_true")
    a = p.parse_args()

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
    state = load_state()
    while True:
        try:
            amt = available_usdc()
            if decide(amt, state, a):
                tg_send(a.token, a.chat, message(amt))
                print(f"[{now()}] ALERT sent: {amt:,.2f} USDC", flush=True)
            else:
                print(f"[{now()}] {amt:,.2f} USDC", flush=True)
            save_state(state)
        except Exception as e:
            print(f"[{now()}] error: {e}", file=sys.stderr, flush=True)
        if a.once:
            break
        time.sleep(a.interval)


if __name__ == "__main__":
    main()
