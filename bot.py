"""
Movie Mania LK - Telegram notifier (runs on Railway).

Listens to the site's Firebase Realtime Database live (streaming, no heavy
polling) and posts to Telegram when a title is
  - ADDED  (new movie / TV series)        -> "🆕 NEW"
  - UPDATED (edited + re-published in admin) -> "🔄 UPDATED"
Detection uses the `publishedAt` timestamp the admin API sets on every publish,
so view/download counter changes never trigger a post.

Env vars:
  TG_BOT_TOKEN, FIREBASE_DB_URL                    (required)
  TG_CHAT_ID        one or more chat ids, comma separated: -100111,-100222 (required)
  TG_ADMIN_IDS      your Telegram user id(s), comma separated: enables commands + "Auto posted" DMs
  TG_JOIN_URL / WA_JOIN_URL   links for the "join" buttons
  SITE_URL          default https://www.moviemanialk.com
  STATE_PATH        default /data/posted_v2.json  (mount a Railway Volume at /data)
  POST_UPDATES      default 1   (0 = only new titles)
  UPDATE_COOLDOWN   default 30  minutes between UPDATED posts of the same title
  SKIP_ADULT        default 1
"""
import html
import json
import os
import sys
import threading
import time
from urllib.parse import quote

import requests

TOKEN = os.environ.get("TG_BOT_TOKEN", "")
CHAT_IDS = [c.strip() for c in os.environ.get("TG_CHAT_ID", "").split(",") if c.strip()]
TG_JOIN_URL = os.environ.get("TG_JOIN_URL", "https://t.me/m_mania_lk")
WA_JOIN_URL = os.environ.get("WA_JOIN_URL", "https://whatsapp.com/channel/0029Vb6dIi242DccwGQfTr2R")
DB_URL = os.environ.get("FIREBASE_DB_URL", "").rstrip("/")
SITE = os.environ.get("SITE_URL", "https://www.moviemanialk.com").rstrip("/")
STATE_PATH = os.environ.get("STATE_PATH", "/data/posted_v2.json")
POST_UPDATES = os.environ.get("POST_UPDATES", "1") != "0"
COOLDOWN = int(os.environ.get("UPDATE_COOLDOWN", "30")) * 60
SKIP_ADULT = os.environ.get("SKIP_ADULT", "1") != "0"
ADMIN_IDS = {int(x) for x in os.environ.get("TG_ADMIN_IDS", "").replace(" ", "").split(",") if x.lstrip("-").isdigit()}
META_PATH = os.environ.get("META_PATH", os.path.join(os.path.dirname(STATE_PATH) or ".", "meta.json"))
START_TIME = time.time()

S = requests.Session()
LOCK = threading.RLock()
state = {}        # movie id -> last seen publishedAt (ms)
waiting = {}      # movie id -> scheduledAt (ms), posted once due
last_post = {}    # movie id -> time of last Telegram post (this run)
state_loaded = False


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def save_state():
    try:
        os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        log("WARN cannot save state:", e)


META = {"autopost": True, "history": []}   # history: [{id,title,kind,at}]


def load_meta():
    try:
        with open(META_PATH) as f:
            META.update(json.load(f))
    except (FileNotFoundError, ValueError):
        pass


def save_meta():
    try:
        os.makedirs(os.path.dirname(META_PATH) or ".", exist_ok=True)
        tmp = META_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(META, f)
        os.replace(tmp, META_PATH)
    except OSError as e:
        log("WARN cannot save meta:", e)


def record_post(mid, m, kind):
    with LOCK:
        META["history"].append({"id": mid, "title": m.get("title", mid), "kind": kind, "at": now_ms_()})
        META["history"] = META["history"][-300:]
        save_meta()


def now_ms_():
    return int(time.time() * 1000)


def notify_admins(text):
    for uid in ADMIN_IDS:
        try:
            tg("sendMessage", {"chat_id": uid, "text": text})
        except Exception as e:
            log("admin DM failed:", uid, e)


# ------------------------------------------------------------- firebase
def fb(path, **params):
    r = S.get(f"{DB_URL}/{path}.json", params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def now_ms():
    return int(time.time() * 1000)


def num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def stamp(m):
    return max(num(m.get("publishedAt")), num(m.get("heroAt")))


# ------------------------------------------------------------- telegram
def esc(v):
    return html.escape(str(v or ""), quote=False)


def movie_url(mid, kind="movie"):
    path = "tv" if kind == "tv" else "movie"
    return f"{SITE}/{path}/{quote(mid, safe='')}-sinhala-subtitles"


def hashtag(v):
    t = "".join(ch for ch in str(v) if ch.isalnum() and ch.isascii())
    return f"#{t}" if t else ""


def caption(mid, m, kind="new"):
    head = "🔄 <b>UPDATED</b> 🔄" if kind == "updated" else "🔥 <b>NEW UPLOAD</b> 🔥"
    bar = "━━━━━━━━━━━━━━"
    year = f" ({esc(m.get('year'))})" if m.get("year") else ""
    L = [bar, head, bar, "", f"🎬 <b>{esc(m.get('title'))}{year}</b>"]
    if m.get("sinhalaTitle"):
        L.append(f"🇱🇰 {esc(m['sinhalaTitle'])}")
    info = []
    r = " • ".join(x for x in [
        f"⭐ {esc(m['rating'])}/10" if m.get("rating") else "",
        f"⏱ {esc(m['runtime'])}" if m.get("runtime") else "",
        "📺 TV Series" if m.get("type") == "tv" else ""] if x)
    if r:
        info.append(r)
    if m.get("genre"):
        info.append(f"🎭 {esc(m['genre'])}")
    r2 = " • ".join(x for x in [
        f"🗣 {esc(m['language'])}" if m.get("language") else "",
        f"📀 {esc(m['quality'])}" if m.get("quality") else ""] if x)
    if r2:
        info.append(r2)
    if info:
        L += ["", "<blockquote>" + "\n".join(info) + "</blockquote>"]
    tags = [hashtag(g) for g in str(m.get("genre") or "").split(",")]
    tags += [hashtag(m.get("title")), "#MovieManiaLK"]
    seen_t = []
    for t in tags:
        if t and t not in seen_t:
            seen_t.append(t)
    L += ["", " ".join(seen_t[:6])]
    return "\n".join(L)[:1020]


def tg(method, payload):
    r = S.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=payload, timeout=30)
    data = r.json() if r.content else {}
    if r.status_code == 429:
        time.sleep(int(data.get("parameters", {}).get("retry_after", 5)) + 1)
        return tg(method, payload)
    if not data.get("ok"):
        raise RuntimeError(data.get("description", f"HTTP {r.status_code}"))
    return data


def keyboard(mid, m):
    return {"inline_keyboard": [
        [{"text": "⬇️ Download / Watch", "url": movie_url(mid, m.get("type"))}],
        [{"text": "📢 Telegram", "url": TG_JOIN_URL}, {"text": "💬 WhatsApp", "url": WA_JOIN_URL}],
    ]}


def post_movie(mid, m, kind="new"):
    """Send to every chat in TG_CHAT_ID. Succeeds if at least one chat got it."""
    text = caption(mid, m, kind)
    poster = m.get("poster") or ""
    ok_count, last_err = 0, None
    for chat in CHAT_IDS:
        base = {"chat_id": chat, "parse_mode": "HTML", "reply_markup": keyboard(mid, m)}
        try:
            sent = False
            if poster.startswith("http"):
                try:
                    tg("sendPhoto", {**base, "photo": poster, "caption": text})
                    sent = True
                except RuntimeError as e:
                    log(f"photo failed for {chat}, sending text:", e)
            if not sent:
                tg("sendMessage", {**base, "text": text})
            ok_count += 1
        except Exception as e:
            last_err = e
            log(f"ERROR sending to {chat}:", e)
    if not ok_count:
        raise RuntimeError(last_err or "no chat configured")


# ----------------------------------------------------------------- core
def consider(mid, m, seeding=False):
    """Decide whether this record needs a Telegram post."""
    with LOCK:
        if not isinstance(m, dict) or not m.get("title"):
            return
        ts = stamp(m)
        if num(m.get("scheduledAt")) > now_ms():      # not public yet
            waiting[mid] = num(m["scheduledAt"])
            return
        waiting.pop(mid, None)

        prev = state.get(mid)
        if prev is None and seeding:                  # first run: learn silently
            state[mid] = ts
            return
        if prev is not None and ts <= prev:
            return                                    # nothing changed
        kind = "new" if prev is None else "updated"

        skip = (
            not META["autopost"]
            or (m.get("publishStatus") and m["publishStatus"] != "published")
            or (SKIP_ADULT and m.get("adult") is True)
            or (kind == "updated" and not POST_UPDATES)
            or (kind == "updated" and time.time() - last_post.get(mid, 0) < COOLDOWN)
        )
        if skip:
            state[mid] = ts
            save_state()
            return
        try:
            post_movie(mid, m, kind)
        except Exception as e:                        # not recorded -> retried on next event/restart
            log("ERROR posting", mid, e)
            return
        log(f"posted {kind}:", mid)
        record_post(mid, m, kind)
        notify_admins(f"✅ Auto posted: {m.get('title')}" + (" (updated)" if kind == "updated" else ""))
        state[mid] = ts
        last_post[mid] = time.time()
        save_state()
        time.sleep(3)                                 # Telegram group rate limit


def refetch(mid):
    try:
        consider(mid, fb(f"movies/{quote(mid, safe='')}"))
    except Exception as e:
        log("refetch error", mid, e)


def handle_event(event, payload):
    global state_loaded
    if event in ("cancel", "auth_revoked"):
        raise RuntimeError(f"stream {event}")
    if event not in ("put", "patch"):
        return
    d = json.loads(payload)
    path, data = d.get("path", "/"), d.get("data")
    parts = [p for p in path.split("/") if p]

    if not parts:                                     # whole catalog (initial snapshot)
        seeding = not state_loaded
        for mid, m in (data or {}).items():
            consider(mid, m, seeding=seeding)
        if seeding:
            state_loaded = True
            save_state()
            log(f"Learned {len(state)} existing titles (nothing posted).")
        return
    mid = parts[0]
    if len(parts) == 1:
        if event == "put":
            consider(mid, data)                       # full record written
        elif isinstance(data, dict) and ("publishedAt" in data or "heroAt" in data):
            refetch(mid)
    elif parts[1] in ("publishedAt", "heroAt"):
        refetch(mid)
    # views / downloads_count / other field writes are ignored


def stream_forever():
    url = f"{DB_URL}/movies.json"
    backoff = 2
    while True:
        try:
            with S.get(url, headers={"Accept": "text/event-stream"}, stream=True,
                       timeout=(10, 90)) as r:
                r.raise_for_status()
                log("Connected to Firebase live stream.")
                backoff = 2
                event = None
                for raw in r.iter_lines(decode_unicode=True):
                    if raw is None:
                        continue
                    if raw.startswith("event:"):
                        event = raw[6:].strip()
                    elif raw.startswith("data:"):
                        handle_event(event, raw[5:].strip())
        except Exception as e:
            log(f"stream dropped ({e}); reconnecting in {backoff}s")
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)


def scheduled_worker():
    while True:
        time.sleep(30)
        with LOCK:
            due = [mid for mid, t in waiting.items() if t <= now_ms()]
        for mid in due:
            refetch(mid)


# ------------------------------------------------------------- commands
COMMANDS = [
    ("start", "Start / help"),
    ("autopost", "Auto post on/off"),
    ("stats", "Statistics"),
    ("last", "Last posts"),
    ("repost", "Repost a movie: /repost name"),
    ("id", "Show this chat id"),
]
LK = 5.5 * 3600


def day_key(ms):
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000 + LK))


def reply(chat, text):
    try:
        tg("sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                           "disable_web_page_preview": True})
    except Exception as e:
        log("reply failed:", e)


def cmd_stats():
    h = META["history"]
    today = day_key(now_ms_())
    t_today = [x for x in h if day_key(x["at"]) == today]
    n_new = sum(1 for x in h if x["kind"] == "new")
    up = int(time.time() - START_TIME)
    return (
        "📊 <b>Statistics</b>\n\n"
        f"Auto post: {'ON ✅' if META['autopost'] else 'OFF ⛔'}\n"
        f"Known titles: {len(state)}\n"
        f"Chats: {len(CHAT_IDS)}\n\n"
        f"Posted today: {len(t_today)}\n"
        f"Posted (last {len(h)}): {n_new} new, {len(h) - n_new} updated\n"
        f"Scheduled waiting: {len(waiting)}\n\n"
        f"Uptime: {up // 3600}h {up % 3600 // 60}m"
    )


def cmd_last():
    h = META["history"][-10:][::-1]
    if not h:
        return "No posts yet."
    lines = ["🕘 <b>Last posts</b>\n"]
    for x in h:
        t = time.strftime("%m-%d %H:%M", time.gmtime(x["at"] / 1000 + LK))
        mark = "🔄" if x["kind"] == "updated" else "🆕"
        lines.append(f"{mark} {esc(x['title'])} <i>({t})</i>")
    return "\n".join(lines)


def cmd_repost(arg):
    q = arg.strip().lower()
    if not q:
        return "Usage: /repost movie name (or movie id)"
    try:
        all_m = fb("movies") or {}
    except Exception as e:
        return f"Could not read the catalog: {e}"
    hits = [(i, m) for i, m in all_m.items()
            if isinstance(m, dict) and (q == i.lower() or q in str(m.get("title", "")).lower() or q in i.lower())]
    exact = [h for h in hits if h[0].lower() == q or str(h[1].get("title", "")).lower() == q]
    hits = exact or hits
    if not hits:
        return f"Nothing found for: {esc(arg)}"
    if len(hits) > 1:
        lst = "\n".join(f"• {esc(m.get('title'))} <code>{esc(i)}</code>" for i, m in hits[:8])
        return "Several matches, send the exact id:\n" + lst
    mid, m = hits[0]
    try:
        post_movie(mid, m, "new")
    except Exception as e:
        return f"❌ Failed: {e}"
    record_post(mid, m, "new")
    return f"🔁 Reposted: {esc(m.get('title'))}"


def handle_message(msg):
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    chat = msg["chat"]["id"]
    uid = (msg.get("from") or {}).get("id")
    cmd, _, arg = text.partition(" ")
    cmd = cmd[1:].split("@")[0].lower()
    if cmd == "id":
        reply(chat, f"Chat id: <code>{chat}</code>\nYour id: <code>{uid}</code>")
        return
    if ADMIN_IDS and uid not in ADMIN_IDS:
        reply(chat, "⛔ Admins only.")
        return
    if not ADMIN_IDS:
        reply(chat, f"Set TG_ADMIN_IDS={uid} in Railway to enable commands.")
        return
    if cmd == "start":
        reply(chat, "🎬 <b>MovieMania LK bot</b>\n\n" + "\n".join(f"/{c} - {d}" for c, d in COMMANDS))
    elif cmd == "autopost":
        with LOCK:
            a = arg.strip().lower()
            META["autopost"] = (a == "on") if a in ("on", "off") else not META["autopost"]
            save_meta()
        reply(chat, f"Auto post is now {'ON ✅' if META['autopost'] else 'OFF ⛔'}")
    elif cmd == "stats":
        reply(chat, cmd_stats())
    elif cmd == "last":
        reply(chat, cmd_last())
    elif cmd == "repost":
        reply(chat, cmd_repost(arg))


def commands_worker():
    try:
        tg("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
    except Exception as e:
        log("setMyCommands failed:", e)
    offset = None
    while True:
        try:
            p = {"timeout": 50, "allowed_updates": ["message"]}
            if offset:
                p["offset"] = offset
            r = S.post(f"https://api.telegram.org/bot{TOKEN}/getUpdates", json=p, timeout=70).json()
            if not r.get("ok"):
                raise RuntimeError(r.get("description"))
            for u in r["result"]:
                offset = u["update_id"] + 1
                if "message" in u:
                    try:
                        handle_message(u["message"])
                    except Exception as e:
                        log("command error:", e)
        except Exception as e:
            log("commands poll error:", e)
            time.sleep(10)


def main():
    global state_loaded
    missing = [n for n, v in [("TG_BOT_TOKEN", TOKEN), ("TG_CHAT_ID", ",".join(CHAT_IDS)),
                              ("FIREBASE_DB_URL", DB_URL)] if not v]
    if missing:
        sys.exit("Missing env vars: " + ", ".join(missing))
    saved = load_state()
    if saved is not None:
        state.update(saved)
        state_loaded = True
        log(f"Loaded {len(state)} known titles.")
    else:
        log("No saved state: first run will learn existing titles without posting.")
    load_meta()
    threading.Thread(target=scheduled_worker, daemon=True).start()
    threading.Thread(target=commands_worker, daemon=True).start()
    stream_forever()


if __name__ == "__main__":
    main()
