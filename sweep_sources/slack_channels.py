"""Slack channels the operator chose to WATCH (not answer): new top-level messages since the last
sweep, read with the chosen identity's token. Never posts, reacts or moves the listener's cursors."""
import time

from ui import trace

NAME = "slack"
LABEL = "Slack"
HELP = "New messages in Slack channels you list here (watched only; Otto never replies from the sweep)."
_LIMIT = 100


def normalize(opts):
    import slack
    opts = opts or {}
    chans = opts.get("channels") or []
    if isinstance(chans, str):
        chans = chans.replace(",", "\n").splitlines()
    ids = [slack.entry_id(c) for c in chans]
    return {"channels": sorted({c for c in ids if c}),
            "identity": "bot" if opts.get("identity") == "bot" else "user"}


def _fmt(ts):
    return f"{float(ts):.6f}"       # a Slack ts: 10 digits + exactly 6 decimals (slack._slack_ts)


def collect(opts, cursor):
    import slack
    identity = slack.BOT if (opts or {}).get("identity") == "bot" else slack.USER
    cur = dict(cursor or {})
    first = time.time() - 3600
    me, items, ok = slack.whoami(identity), [], False
    for ch in (opts or {}).get("channels") or []:
        oldest = cur.get(ch) or _fmt(first)
        res = slack._api("conversations.history", identity=identity, channel=ch,
                         oldest=oldest, limit=_LIMIT)
        if not res.get("ok"):
            continue                 # this channel's cursor stays; the others still advance
        ok = True
        if res.get("has_more"):
            trace("SWEEP", f"slack {ch}: over {_LIMIT} new messages — only the newest {_LIMIT} read")
        newest = oldest
        for m in res.get("messages") or []:
            ts = m.get("ts")
            if not ts or float(ts) <= float(oldest):
                continue
            newest = max(newest, ts, key=float)
            if m.get("subtype") or (me and m.get("user") == me) or not (m.get("text") or "").strip():
                continue
            text = " ".join(m["text"].split())
            items.append({"ref": f"{ch}:{ts}", "ts": float(ts),
                          "title": f"message in {ch}",
                          "text": f"in channel {ch}, from {m.get('user') or m.get('bot_id') or '?'}: {text}"[:600]})
        cur[ch] = _fmt(newest)
    if (opts or {}).get("channels") and not ok:
        return None
    return items, cur
