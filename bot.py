"""
Movie Mania LK - Telegram new-movie notifier (runs on Railway).

Polls the site's Firebase Realtime Database (movies/ is publicly readable),
and posts every NEW movie/TV title to a Telegram group with poster, details
and a Download / Watch button.

Env vars:
  TG_BOT_TOKEN   bot token from @BotFather            (required)
  TG_CHAT_ID     group/channel id, e.g. -1001234567890 (required)
  FIREBASE_DB_URL  e.g. https://xxxx-default-rtdb.firebaseio.com (required)
  SITE_URL       default https://www.moviemanialk.com
  POLL_SECONDS   default 60
  STATE_PATH     default /data/posted.json  (mount a Railway Volume at /data)
  SKIP_ADULT     default 1
"""
import html
import json
import os
import sys
import time
from urllib.parse import quote

import requests

TOKEN = os.environ.get("TG_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TG_CHAT_ID", "")
DB_URL = os.environ.get("FIREBASE_DB_URL", "").rstrip("/")
SITE = os.environ.get("SITE_URL", "https://www.moviemanialk.com").rstrip("/")
POLL = int(os.environ.get("POLL_SECONDS", "60"))
STATE_PATH = os.environ.get("STATE_PATH", "/data/posted.json")
SKIP_ADULT = os.environ.get("SKIP_ADULT", "1") != "0"

S = requests.Session()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_PATH) as f:
            return set(json.load(f))
    except (FileNotFoundError, ValueError):
        return None  # None = first run


def save_state(seen):
    try:
        os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(sorted(seen), f)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        log("WARN cannot save state:", e)


# ------------------------------------------------------------- firebase
def fb(path, **params):
    r = S.get(f"{DB_URL}/{path}.json", params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def is_future(m):
    try:
        return bool(m.get("scheduledAt")) and int(m["scheduledAt"]) > time.time() * 1000
    except (TypeError, ValueError):
        return False


# ------------------------------------------------------------- telegram
def esc(v):
    return html.escape(str(v or ""), quote=False)


def movie_url(mid, kind="movie"):
    path = "tv" if kind == "tv" else "movie"
    return f"{SITE}/{path}/{quote(mid, safe='')}-sinhala-subtitles"


def caption(mid, m):
    year = f" ({esc(m.get('year'))})" if m.get("year") else ""
    L = [f"🎬 <b>{esc(m.get('title'))}{year}</b>"]
    if m.get("sinhalaTitle"):
        L.append(f"🇱🇰 {esc(m['sinhalaTitle'])}")
    L.append("")
    for icon, label, key in [
        ("📀", "Quality", "quality"), ("🗣", "Language", "language"),
        ("🎭", "Genre", "genre"), ("⭐", "Rating", "rating"),
        ("⏱", "Runtime", "runtime"), ("📝", "Sinhala Sub", "subBy"),
    ]:
        if m.get(key):
            L.append(f"{icon} {label}: {esc(m[key])}")
    desc = str(m.get("description") or "").strip()
    if desc:
        desc = desc if len(desc) <= 350 else desc[:347] + "…"
        L += ["", f"📖 {esc(desc)}"]
    kind = "📺 TV Series" if m.get("type") == "tv" else "🎞 Movie"
    link = movie_url(mid, m.get("type"))
    L += ["", f'{kind} • <a href="{link}">moviemanialk.com</a>']
    return "\n".join(L)[:1020]


def tg(method, payload):
    r = S.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=payload, timeout=30)
    data = r.json() if r.content else {}
    if r.status_code == 429:  # rate limited
        time.sleep(int(data.get("parameters", {}).get("retry_after", 5)) + 1)
        return tg(method, payload)
    if not data.get("ok"):
        raise RuntimeError(data.get("description", f"HTTP {r.status_code}"))
    return data


def post_movie(mid, m):
    base = {
        "chat_id": CHAT_ID,
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [[{"text": "⬇️ Download / Watch", "url": movie_url(mid, m.get("type"))}]]},
    }
    poster = m.get("poster") or ""
    if poster.startswith("http"):
        try:
            tg("sendPhoto", {**base, "photo": poster, "caption": caption(mid, m)})
            return
        except RuntimeError as e:
            log("photo failed, sending text:", e)
    tg("sendMessage", {**base, "text": caption(mid, m)})


# ----------------------------------------------------------------- main
def should_skip(m):
    if not isinstance(m, dict) or not m.get("title"):
        return True
    if m.get("publishStatus") and m["publishStatus"] != "published":
        return True
    return SKIP_ADULT and m.get("adult") is True


def seed():
    """First run: mark everything already on the site as seen (no spam)."""
    log("First run - seeding existing movies (nothing will be posted).")
    all_movies = fb("movies") or {}
    seen = {k for k, m in all_movies.items() if not (isinstance(m, dict) and is_future(m))}
    save_state(seen)
    log(f"Seeded {len(seen)} titles.")
    return seen


def tick(seen, waiting):
    keys = set((fb("movies", shallow="true") or {}).keys())
    for mid in sorted(keys - seen):
        if waiting.get(mid, 0) > time.time() * 1000:
            continue  # scheduled for later
        m = fb(f"movies/{quote(mid, safe='')}")
        if is_future(m or {}):
            waiting[mid] = int(m["scheduledAt"])
            log("scheduled for later:", mid)
            continue
        waiting.pop(mid, None)
        if should_skip(m):
            seen.add(mid)
            continue
        try:
            post_movie(mid, m)
            log("posted:", mid)
        except Exception as e:  # keep unseen -> retried next poll
            log("ERROR posting", mid, e)
            continue
        seen.add(mid)
        save_state(seen)
        time.sleep(3)  # stay under Telegram group rate limits
    seen &= keys | seen  # (deleted titles stay in seen; harmless)


def main():
    missing = [n for n, v in [("TG_BOT_TOKEN", TOKEN), ("TG_CHAT_ID", CHAT_ID), ("FIREBASE_DB_URL", DB_URL)] if not v]
    if missing:
        sys.exit("Missing env vars: " + ", ".join(missing))
    seen = load_state()
    if seen is None:
        seen = seed()
    waiting = {}
    log(f"Watching for new movies every {POLL}s ({len(seen)} known).")
    while True:
        try:
            tick(seen, waiting)
        except Exception as e:
            log("poll error:", e)
        time.sleep(POLL)


if __name__ == "__main__":
    main()
