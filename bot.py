#!/usr/bin/env python3
"""
MovieManiaLK Hub Telegram Bot  -  single file, Python standard library only.

Works ONLY inside the allowed group (ALLOWED_CHAT_ID). Any other group -> the bot leaves; private chat -> polite notice.

Flow in the group:
    user types a title (or /s Title)  ->  bot asks  [Movie (green)] [Series (red)]
    wrong category  -> popup alert "not found in Movies, press Series"
    results list    -> titles that ARE on the site first (green, link button), titles NOT on the site below (red, Request button)

Environment variables:
    BOT_TOKEN, TMDB_API_KEY, ADMIN_ID, ALLOWED_CHAT_ID   (required)
    GROUP_LINK  SITE_URL  SEARCH_ON_PLAIN_TEXT=true  SITE_SERIES_TYPE=tv  SITE_SERIES_PATH=series  SITE_SERIES_DETAIL_PATH=/api/movie
    DATA_DIR  MIRROR_REQUESTS_TO_SITE=true  CATALOG_TTL_SECONDS=120  SEARCH_COOLDOWN_SECONDS=4  LOG_LEVEL=INFO
All bot messages auto-delete after AUTO_DELETE_SECONDS=1800 (30 min).
Welcome on join, goodbye on leave (WELCOME_DELETE_SECONDS=1800, LEAVE_DELETE_SECONDS=30, 0 = keep). /start, /help in private chat.
Admin: /id (anywhere, shows chat id)   /requests  /done <id>  (private chat)
"""

import html
import io
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

# ============================================================================ config


def _env(name, default=""):
    return os.environ.get(name, default).strip()


BOT_TOKEN = _env("BOT_TOKEN")
TMDB_KEY = _env("TMDB_API_KEY") or _env("TMDB_TOKEN")
ADMIN_IDS = [int(x) for x in re.split(r"[,\s]+", _env("ADMIN_ID")) if re.fullmatch(r"-?\d+", x)]
SITE = (_env("SITE_URL") or "https://www.moviemanialk.com").rstrip("/")
DATA_DIR = _env("DATA_DIR") or _env("RAILWAY_VOLUME_MOUNT_PATH") or "./data"
MIRROR = _env("MIRROR_REQUESTS_TO_SITE", "true").lower() != "false"
CATALOG_TTL = float(_env("CATALOG_TTL_SECONDS", "120") or 120)
COOLDOWN = float(_env("SEARCH_COOLDOWN_SECONDS", "4") or 4)
MAX_UPDATE_AGE = float(_env("MAX_UPDATE_AGE_SECONDS", "600") or 600)
TG_BASE = (_env("TELEGRAM_API_BASE") or "https://api.telegram.org").rstrip("/")
TMDB_BASE = (_env("TMDB_API_BASE") or "https://api.themoviedb.org/3").rstrip("/")
TMDB_IMG = (_env("TMDB_IMAGE_BASE") or "https://image.tmdb.org/t/p").rstrip("/")
ALLOWED_CHATS = {int(x) for x in re.split(r"[,\s]+", _env("ALLOWED_CHAT_ID")) if re.fullmatch(r"-?\d+", x)}
GROUP_LINK = _env("GROUP_LINK")
PLAIN_TEXT = _env("SEARCH_ON_PLAIN_TEXT", "true").lower() != "false"
SERIES_TYPE = _env("SITE_SERIES_TYPE", "tv")  # value of ?type= for series on /api/movies
SERIES_PATH = _env("SITE_SERIES_PATH", "series")  # page path: {SITE}/<path>/<id>-sinhala-subtitles
SERIES_DETAIL = _env("SITE_SERIES_DETAIL_PATH", "/api/movie")
AUTO_DELETE = float(_env("AUTO_DELETE_SECONDS", "1800") or 0)  # every bot message is deleted after this (default 30 min, 0 = never)
WELCOME_DELETE = float(_env("WELCOME_DELETE_SECONDS", "1800") or 0)
LEAVE_DELETE = float(_env("LEAVE_DELETE_SECONDS", "30") or 0)
ON_RAILWAY = bool(_env("RAILWAY_ENVIRONMENT") or _env("RAILWAY_PROJECT_ID"))

BRAND = "MOVIE MANIA LK"
EPHEMERAL_SECONDS = 20
ALLOWED_UPDATES = ["message", "callback_query", "my_chat_member"]

# ============================================================================ logging


class _Redact(logging.Filter):
    def filter(self, record):
        msg = record.getMessage()
        for secret in (BOT_TOKEN, TMDB_KEY):
            if secret and len(secret) >= 6:
                msg = msg.replace(secret, "[redacted]")
        record.msg, record.args = msg, ()
        return True


log = logging.getLogger("moviebot")


def setup_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-5s %(message)s"))
    handler.addFilter(_Redact())
    log.addHandler(handler)
    log.setLevel(getattr(logging, _env("LOG_LEVEL", "INFO").upper(), logging.INFO))
    log.propagate = False


# ============================================================================ http helpers


def http(url, *, method="GET", headers=None, data=None, timeout=15):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class TtlCache:
    def __init__(self, ttl, maxsize=400):
        self.ttl, self.maxsize, self._d, self._lock = ttl, maxsize, {}, threading.Lock()

    def get(self, key):
        with self._lock:
            hit = self._d.get(key)
            if hit and time.time() - hit[0] < self.ttl:
                return hit[1]
            self._d.pop(key, None)
            return None

    def set(self, key, value):
        with self._lock:
            if len(self._d) >= self.maxsize:
                self._d.pop(next(iter(self._d)))
            self._d[key] = (time.time(), value)
        return value


# ============================================================================ telegram client


class TgError(Exception):
    def __init__(self, method, code, description, parameters=None):
        super().__init__(f"Telegram {method} failed: {code} {description}")
        self.method, self.code, self.description, self.parameters = method, code, description, parameters or {}


_SAFE_RETRY = {"getMe", "answerCallbackQuery", "deleteMessage", "setMyCommands", "deleteWebhook", "sendChatAction", "editMessageReplyMarkup"}


def _multipart(params, files):
    boundary = uuid.uuid4().hex
    out = io.BytesIO()
    for k, v in params.items():
        if v is None:
            continue
        v = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
        out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, (filename, content, ctype) in files.items():
        out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode())
        out.write(content)
        out.write(b"\r\n")
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def tg(method, params=None, files=None, timeout=30):
    url = f"{TG_BASE}/bot{BOT_TOKEN}/{method}"
    for attempt in range(3):
        if files:
            body, ctype = _multipart(params or {}, files)
        else:
            body, ctype = json.dumps(params or {}).encode(), "application/json"
        try:
            status, raw = http(url, method="POST", headers={"Content-Type": ctype}, data=body, timeout=timeout)
        except (urllib.error.URLError, OSError, TimeoutError):
            if method in _SAFE_RETRY and attempt < 2:
                time.sleep(0.5 * 2**attempt)
                continue
            raise
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        if data and data.get("ok"):
            return data["result"]
        code = (data or {}).get("error_code", status)
        if code == 429 and attempt < 2:
            time.sleep(min(float(((data or {}).get("parameters") or {}).get("retry_after", 1)), 30))
            continue
        raise TgError(method, code, (data or {}).get("description", ""), (data or {}).get("parameters"))


def tg_quiet(method, params=None, **kw):
    """Fire-and-forget style call: errors are only logged at debug level."""
    try:
        return tg(method, params, **kw)
    except Exception as e:
        log.debug("%s ignored error: %s", method, e)
        return None


# ============================================================================ TMDB


class TmdbError(Exception):
    pass


class TmdbNotFound(TmdbError):
    pass


_BEARER = TMDB_KEY.startswith("eyJ") or len(TMDB_KEY) > 60
_search_cache = TtlCache(600)
_detail_cache = TtlCache(6 * 3600)


def tmdb_get(path, **params):
    q = {k: v for k, v in params.items() if v is not None}
    headers = {"Accept": "application/json"}
    if _BEARER:
        headers["Authorization"] = f"Bearer {TMDB_KEY}"
    else:
        q["api_key"] = TMDB_KEY
    url = f"{TMDB_BASE}{path}?{urllib.parse.urlencode(q)}"
    last = None
    for _ in range(2):
        try:
            status, raw = http(url, headers=headers, timeout=10)
        except Exception as e:
            last = e
            time.sleep(0.4)
            continue
        if status == 404:
            raise TmdbNotFound(path)
        if status == 401:
            raise TmdbError("TMDB rejected the API key (401)")
        if status == 429 or status >= 500:
            last = TmdbError(f"TMDB temporary error {status}")
            time.sleep(0.4)
            continue
        if status != 200:
            raise TmdbError(f"TMDB error {status}")
        return json.loads(raw)
    raise TmdbError(f"TMDB request failed: {last}")


def tmdb_search(query, year=None, kind="movie"):
    query = (query or "").strip()
    if not query:
        return []
    key = f"{kind}|{query.lower()}|{year or ''}"
    hit = _search_cache.get(key)
    if hit is not None:
        return hit
    if kind == "tv":
        data = tmdb_get("/search/tv", query=query, first_air_date_year=year, include_adult="false", language="en-US", page=1)
        results = [{**r, "title": r.get("name"), "original_title": r.get("original_name"), "release_date": r.get("first_air_date")} for r in data.get("results") or []]
    else:
        data = tmdb_get("/search/movie", query=query, year=year, include_adult="false", language="en-US", page=1)
        results = data.get("results") or []
    return _search_cache.set(key, results)


def tmdb_details(item_id, kind="movie"):
    key = f"{kind}:{item_id}"
    hit = _detail_cache.get(key)
    if hit is not None:
        return hit
    try:
        d = tmdb_get(f"/{'tv' if kind == 'tv' else 'movie'}/{urllib.parse.quote(str(item_id))}", language="en-US", append_to_response="credits")
    except TmdbNotFound:
        return None
    tv = kind == "tv"
    date = d.get("first_air_date") if tv else d.get("release_date")
    credits = d.get("credits") or {}
    lang = next((l for l in d.get("spoken_languages") or [] if l.get("iso_639_1") == d.get("original_language")), None)
    runtime = int(d.get("runtime") or 0) if not tv else int((d.get("episode_run_time") or [0])[0] or 0)
    makers = [c["name"] for c in d.get("created_by") or []][:2] if tv else [c["name"] for c in credits.get("crew") or [] if c.get("job") == "Director"][:2]
    item = {
        "id": d["id"],
        "kind": kind,
        "key": f"tv:{d['id']}" if tv else str(d["id"]),
        "title": (d.get("name") if tv else d.get("title")) or d.get("original_title") or d.get("original_name") or "Untitled",
        "original_title": (d.get("original_name") if tv else d.get("original_title")) or "",
        "year": str(date or "")[:4],
        "overview": (d.get("overview") or "").strip(),
        "rating": float(d.get("vote_average") or 0),
        "votes": int(d.get("vote_count") or 0),
        "runtime": runtime,
        "seasons": int(d.get("number_of_seasons") or 0) if tv else 0,
        "episodes": int(d.get("number_of_episodes") or 0) if tv else 0,
        "genres": [g["name"] for g in d.get("genres") or []],
        "language": (lang or {}).get("english_name") or (d.get("original_language") or "").upper(),
        "poster_path": d.get("poster_path"),
        "maker_label": "Creator" if tv else "Director",
        "makers": ", ".join(makers),
        "cast": [c["name"] for c in (credits.get("cast") or [])[:4]],
    }
    return _detail_cache.set(key, item)


def tmdb_image_url(path, size="w500"):
    return f"{TMDB_IMG}/{size}{path}" if path else None


def tmdb_image(path, size="w500"):
    url = tmdb_image_url(path, size)
    if not url:
        return None
    try:
        status, raw = http(url, timeout=10)
        return raw if status == 200 else None
    except Exception as e:
        log.warning("poster download failed: %s", e)
        return None


# ============================================================================ fuzzy search


def normalize(s):
    s = unicodedata.normalize("NFKD", str(s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("&", " and ")
    s = re.sub(r"\(\s*(?:19|20)\d{2}\s*\)", " ", s)
    s = re.sub(r"\bsinhala\s+subs?(?:titles?)?\b", " ", s)
    s = re.sub(r"[\W_]+", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def levenshtein(a, b):
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _ratio(a, b):
    return 1 - levenshtein(a, b) / max(len(a), len(b))


def similarity(a, b):
    """0..1 similarity of two NORMALIZED titles (typos + partial names)."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    lev = _ratio(a, b)
    at, bt = a.split(), b.split()
    total = 0.0
    for x in at:
        best = 0.0
        for y in bt:
            if x == y:
                s = 1.0
            elif len(x) >= 3 and y.startswith(x):
                s = 0.9
            else:
                s = _ratio(x, y)
            best = max(best, s)
        total += best
    coverage = (len(at) / max(len(at), len(bt))) ** 0.35
    token_score = (total / len(at)) * 0.95 * coverage
    contain = 0.0
    if b.startswith(a + " "):
        contain = 0.7 + 0.25 * (len(a) / len(b))
    elif f" {a} " in f" {b} ":
        contain = 0.6 + 0.2 * (len(a) / len(b))
    return max(lev, token_score, contain)


_MAX_YEAR = datetime.now().year + 1


def parse_query(text):
    """'Dude 2025' -> ('Dude', 2025). Years only count at the end or inside (parentheses)."""
    t = re.sub(r"\s+", " ", text or "").strip()
    year = None
    m = re.search(r"\(\s*((?:19|20)\d{2})\s*\)", t)
    if m and int(m.group(1)) <= _MAX_YEAR:
        year = int(m.group(1))
        t = re.sub(r"\s+", " ", t.replace(m.group(0), " ")).strip()
    else:
        m = re.match(r"^(.*\S)\s+((?:19|20)\d{2})$", t)
        if m and int(m.group(2)) <= _MAX_YEAR:
            year, t = int(m.group(2)), m.group(1).strip()
    return (t or (text or "").strip()), year


def rank_results(results, qnorm, year):
    import math

    ranked = []
    for r in results:
        ry = str(r.get("release_date") or "")[:4]
        sim = max(similarity(qnorm, normalize(r.get("title"))), similarity(qnorm, normalize(r.get("original_title"))))
        score = sim
        if year:
            if ry == str(year):
                score += 0.25
            elif ry and abs(int(ry) - year) == 1:
                score += 0.08
            elif ry:
                score -= 0.05
        score += min(0.08, math.log10(1 + (r.get("popularity") or 0)) / 50)
        if not r.get("poster_path"):
            score -= 0.03
        if not ry:
            score -= 0.05
        ranked.append({**r, "_year": ry, "_sim": sim, "_score": score})
    return sorted(ranked, key=lambda x: -x["_score"])


def decide(ranked):
    good = [r for r in ranked if r["_sim"] >= 0.35]
    if not good:
        return {"mode": "none"}
    if len(good) == 1:
        return {"mode": "single", "pick": good[0]} if good[0]["_sim"] >= 0.55 else {"mode": "choose", "options": good}
    a, b = good[0], good[1]
    if a["_sim"] >= 0.9 and a["_score"] - b["_score"] >= 0.12:
        return {"mode": "single", "pick": a}
    return {"mode": "choose", "options": good[:6]}


def run_search(query, kind="movie"):
    title, year = parse_query(query)
    qn = normalize(title)
    pool = {}

    def add(items):
        for r in items or []:
            if r.get("id") is not None and r["id"] not in pool:
                pool[r["id"]] = r

    def ranked():
        return rank_results(list(pool.values()), qn, year)

    def strong():
        r = ranked()
        return bool(r) and r[0]["_sim"] >= 0.9 and (not year or r[0]["_year"] == str(year))

    def safe(label, fn):
        try:
            add(fn())
        except Exception as e:
            log.debug("search step %s failed: %s", label, e)

    add(tmdb_search(title, year, kind))  # must succeed, otherwise the caller reports a temporary error
    if year and not strong():
        safe("no-year", lambda: tmdb_search(title, None, kind))
    if not strong():
        try:
            suggestions = SITE_CLIENT.suggest(qn, year, kind)
        except Exception:
            suggestions = []
        for s in suggestions[:2]:
            safe("site-suggest", lambda s=s: tmdb_search(s, year, kind))
            if strong():
                break
    if not strong():
        words = qn.split()
        for n in range(len(words) - 1, 0, -1):
            if n < len(words) - 2:
                break
            safe("shorter", lambda n=n: tmdb_search(" ".join(words[:n]), None, kind))
            if strong():
                break
    if not pool and len(qn) >= 5 and " " not in qn:
        for cut in (1, 2):
            safe("trim", lambda cut=cut: tmdb_search(qn[: len(qn) - cut], None, kind))
            if pool:
                break
    r = ranked()
    return {"title": title, "year": year, "ranked": r, "decision": decide(r)}


# ============================================================================ MovieManiaLK (existing backend)


class SiteDown(Exception):
    pass


_TV_TYPES = {"tv", "series", "tv-series", "tvseries", "tvshows", "tv_shows", "tv-shows", "tv show", "tvshow", "show", "tv shows"}


class SiteClient:
    """Catalog lookups for BOTH movies and series."""

    def __init__(self):
        self._catalog = {}  # kind -> (time, items)
        self._lock = threading.Lock()
        self._details = TtlCache(3600, 800)

    def item_url(self, item_id, kind="movie"):
        base = "movie" if kind == "movie" else SERIES_PATH
        return f"{SITE}/{base}/{urllib.parse.quote(str(item_id), safe='')}-sinhala-subtitles"

    def _request(self, path, *, method="GET", body=None, timeout=15):
        headers = {"X-Frontend-Access": "true", "Accept": "application/json", "User-Agent": "MovieManiaLK-TelegramBot/1.0"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        status, raw = http(f"{SITE}{path}", method=method, headers=headers, data=data, timeout=timeout)
        if status >= 400:
            raise RuntimeError(f"MovieManiaLK responded {status} for {method} {path.split('?')[0]}")
        return json.loads(raw)

    def catalog(self, kind="movie"):
        with self._lock:
            hit = self._catalog.get(kind)
            if hit and time.time() - hit[0] < CATALOG_TTL:
                return hit[1]
            try:
                param = "movie" if kind == "movie" else SERIES_TYPE
                data = self._request(f"/api/movies?type={urllib.parse.quote(param)}", timeout=25)
                if not isinstance(data, dict) or not isinstance(data.get("movies"), list):
                    raise RuntimeError("unexpected /api/movies response")
                items = []
                for m in data["movies"]:
                    if not m or m.get("id") is None or not m.get("title"):
                        continue
                    typ = str(m.get("type") or "").strip().lower()
                    is_tv = typ in _TV_TYPES
                    if kind == "movie" and is_tv:
                        continue
                    if kind == "tv" and typ and not is_tv:
                        continue
                    ym = re.search(r"(?:19|20)\d{2}", str(m.get("year") or ""))
                    items.append({"id": str(m["id"]), "title": str(m["title"]), "year": ym.group(0) if ym else "", "norm": normalize(m["title"])})
                self._catalog[kind] = (time.time(), items)
                return items
            except Exception as e:
                if hit:
                    log.warning("catalog refresh failed (%s), using cached copy: %s", kind, e)
                    return hit[1]
                raise SiteDown(str(e))

    def suggest(self, qnorm, year, kind="movie"):
        out = []
        for it in self.catalog(kind):
            s = similarity(qnorm, it["norm"])
            if year and it["year"] and it["year"] != str(year):
                s -= 0.1
            if s >= 0.75:
                out.append((s, it["title"]))
        titles = []
        for _, t in sorted(out, key=lambda x: -x[0]):
            if t not in titles:
                titles.append(t)
        return titles[:3]

    def _detail(self, item_id, kind):
        key = f"{kind}:{item_id}"
        hit = self._details.get(key)
        if hit is not None:
            return hit or None
        try:
            path = "/api/movie" if kind == "movie" else SERIES_DETAIL
            data = self._request(f"{path}/{urllib.parse.quote(item_id, safe='')}")
            item = data.get("item") or {}
            self._details.set(key, item)
            return item
        except Exception as e:
            log.debug("detail lookup failed for %s: %s", key, e)
            return None

    def find_item(self, item, kind="movie"):
        """
        Is this TMDB title REALLY on the site?  item = {id,title,original_title,year}
        Raises SiteDown when the catalog cannot be read.
        """
        items = self.catalog(kind)
        titles = {t for t in (normalize(item["title"]), normalize(item["original_title"])) if t}
        year = str(item["year"] or "")

        def year_ok(site_year):
            if not year or not site_year:
                return True
            if site_year == year:
                return True
            return kind == "tv" and abs(int(site_year) - int(year)) <= 1

        candidates = []
        for it in items:
            exact = it["norm"] in titles
            fuzzy = not exact and any(similarity(t, it["norm"]) >= 0.88 for t in titles)
            if not exact and not fuzzy:
                continue
            if not year_ok(it["year"]):
                continue
            candidates.append((it, exact, bool(year and it["year"] == year)))
        candidates.sort(key=lambda c: not (c[1] and c[2]))
        for it, exact, same_year in candidates[:3]:
            detail = self._detail(it["id"], kind) or {}
            site_tmdb = str(detail.get("tmdbId") if detail.get("tmdbId") is not None else "").strip()
            if site_tmdb:
                if site_tmdb == str(item["id"]):
                    return {"status": "available", "url": self.item_url(it["id"], kind)}
                continue  # same-looking title but a different TMDB entry
            if exact and (same_year or kind == "tv"):
                return {"status": "available", "url": self.item_url(it["id"], kind)}
        return {"status": "missing"}

    def submit_request(self, movie, user):
        try:
            self._request(
                "/api/requests",
                method="POST",
                body={
                    "movie": f"{movie['title']} ({movie['year']})" if movie["year"] else movie["title"],
                    "tmdbId": str(movie["id"]),
                    "mediaType": movie.get("kind", "movie"),
                    "posterPath": movie["poster_path"] or "",
                    "user": f"{user.name or 'Telegram user'} (Telegram)"[:80],
                    "email": f"tg-{user.id}@telegram.invalid",
                },
            )
            return True
        except Exception as e:
            log.warning("could not mirror request to website: %s", e)
            return False


SITE_CLIENT = SiteClient()

# ============================================================================ persistent storage (SQLite)


class Store:
    def __init__(self, directory):
        os.makedirs(directory, exist_ok=True)
        self.path = os.path.join(directory, "requests.db")
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS requests(
                tmdb_id TEXT PRIMARY KEY, title TEXT, year TEXT, poster_path TEXT,
                status TEXT DEFAULT 'pending', created_at TEXT, updated_at TEXT);
            CREATE TABLE IF NOT EXISTS request_users(
                tmdb_id TEXT, user_id INTEGER, username TEXT, name TEXT,
                chat_id INTEGER, chat_type TEXT, chat_title TEXT, at TEXT,
                PRIMARY KEY(tmdb_id, user_id));
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS deletions(chat_id INTEGER, message_id INTEGER, due REAL, PRIMARY KEY(chat_id, message_id));
            """
        )
        n = self.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        log.info("request store ready: %s request(s) in %s", n, self.path)

    def add_request(self, movie, user, chat):
        """Returns (status, count): status is 'created', 'added' or 'duplicate'."""
        tid, now = str(movie.get("key", movie["id"])), datetime.now(timezone.utc).isoformat()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT status FROM requests WHERE tmdb_id=?", (tid,)).fetchone()
                if row and self.db.execute("SELECT 1 FROM request_users WHERE tmdb_id=? AND user_id=?", (tid, user.id)).fetchone():
                    count = self.db.execute("SELECT COUNT(*) FROM request_users WHERE tmdb_id=?", (tid,)).fetchone()[0]
                    self.db.execute("ROLLBACK")
                    return "duplicate", count
                if row:
                    status = "added"
                    self.db.execute("UPDATE requests SET updated_at=?, status='pending' WHERE tmdb_id=?", (now, tid))
                else:
                    status = "created"
                    self.db.execute(
                        "INSERT INTO requests(tmdb_id,title,year,poster_path,status,created_at,updated_at) VALUES(?,?,?,?,'pending',?,?)",
                        (tid, movie["title"], movie["year"], movie["poster_path"] or "", now, now),
                    )
                self.db.execute(
                    "INSERT INTO request_users VALUES(?,?,?,?,?,?,?,?)",
                    (tid, user.id, user.username, user.name, chat.id, chat.type, chat.title, now),
                )
                count = self.db.execute("SELECT COUNT(*) FROM request_users WHERE tmdb_id=?", (tid,)).fetchone()[0]
                self.db.execute("COMMIT")
                return status, count
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def pending(self, limit=25):
        with self.lock:
            return self.db.execute(
                """SELECT r.tmdb_id, r.title, r.year, COUNT(u.user_id) AS n FROM requests r
                   LEFT JOIN request_users u ON u.tmdb_id=r.tmdb_id WHERE r.status='pending'
                   GROUP BY r.tmdb_id ORDER BY n DESC, r.created_at LIMIT ?""",
                (limit,),
            ).fetchall()

    def pending_total(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM requests WHERE status='pending'").fetchone()[0]

    def mark_done(self, tmdb_id):
        with self.lock:
            row = self.db.execute("SELECT title FROM requests WHERE tmdb_id=?", (str(tmdb_id),)).fetchone()
            if row:
                self.db.execute("UPDATE requests SET status='fulfilled', updated_at=? WHERE tmdb_id=?", (datetime.now(timezone.utc).isoformat(), str(tmdb_id)))
            return row[0] if row else None

    def schedule_delete(self, chat_id, message_id, due):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO deletions VALUES(?,?,?)", (chat_id, message_id, due))

    def due_deletions(self, now, limit=50):
        with self.lock:
            return self.db.execute("SELECT chat_id, message_id FROM deletions WHERE due<=? ORDER BY due LIMIT ?", (now, limit)).fetchall()

    def drop_deletion(self, chat_id, message_id):
        with self.lock:
            self.db.execute("DELETE FROM deletions WHERE chat_id=? AND message_id=?", (chat_id, message_id))

    def get_offset(self, bot_id):
        with self.lock:
            r = dict(self.db.execute("SELECT key,value FROM meta").fetchall())
        return int(r.get("offset", 0)) if r.get("bot_id") == str(bot_id) else 0

    def set_offset(self, bot_id, offset):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('bot_id',?)", (str(bot_id),))
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('offset',?)", (str(offset),))

    def close(self):
        with self.lock:
            self.db.close()


# ============================================================================ helpers

esc = lambda s: html.escape(str(s if s is not None else ""), quote=False)


def truncate(text, limit):
    s = re.sub(r"\s+", " ", text or "").strip()
    if len(s) <= limit:
        return s
    cut = s[: max(1, limit - 1)]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > limit * 0.6 else cut).rstrip(" .,;:!-") + "…"


ME = {}
STORE = None
_cooldowns = {"search": {}, "request": {}, "blocked": {}}
_cooldown_lock = threading.Lock()
_timers = set()
SESSIONS = {}  # (chat_id, prompt_message_id) -> {"q": query, "uid": user id}
_sess_lock = threading.Lock()
POOL_AVAIL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="avail")
_warned = set()

KIND_ICON = {"movie": "🎬", "tv": "📺"}
KIND_LABEL = {"movie": "🎬 Movie (චිත්‍රපට)", "tv": "📺 Series (කතාමාලා)"}
KIND_BTN = {"movie": "🎬  Movie  •  චිත්‍රපට", "tv": "📺  Series  •  කතාමාලා"}
KIND_PLURAL = {"movie": "Movies", "tv": "Series"}


def cooldown_ok(kind, user_id, seconds):
    now = time.time()
    with _cooldown_lock:
        d = _cooldowns[kind]
        if now - d.get(user_id, 0) < seconds:
            return False
        d[user_id] = now
        if len(d) > 5000:
            for k in [k for k, t in d.items() if now - t > 60]:
                d.pop(k, None)
    return True


def display_name(u):
    return " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x).strip() or u.get("username") or str(u["id"])


def user_of(u):
    return SimpleNamespace(id=u["id"], username=u.get("username") or "", name=display_name(u))


def base_params(ctx):
    p = {"chat_id": ctx.chat_id}
    if ctx.thread_id:
        p["message_thread_id"] = ctx.thread_id
    if ctx.reply_to and ctx.chat_type != "private":
        p["reply_parameters"] = {"message_id": ctx.reply_to, "allow_sending_without_reply": True}
    return p


def delete_later(chat_id, message_id, seconds):
    """Persistent (SQLite) delayed delete: survives bot restarts."""
    if seconds > 0 and STORE is not None:
        STORE.schedule_delete(chat_id, message_id, time.time() + seconds)


def auto_delete(ctx, sent):
    """Bot messages vanish after AUTO_DELETE seconds (admin private chats are kept)."""
    if not sent or not AUTO_DELETE:
        return
    if ctx.chat_type == "private" and ctx.user is not None and ctx.user.id in ADMIN_IDS:
        return
    delete_later(ctx.chat_id, sent["message_id"], AUTO_DELETE)


def send_text(ctx, text, **extra):
    sent = tg("sendMessage", {**base_params(ctx), "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}, **extra})
    auto_delete(ctx, sent)
    return sent


def notice(ctx, text):
    """Short hints vanish by themselves in groups so the chat stays clean."""
    sent = send_text(ctx, text)
    if ctx.chat_type != "private":
        delete_later(ctx.chat_id, sent["message_id"], EPHEMERAL_SECONDS)
    return sent


def make_ctx(msg, user, reply_to):
    chat = msg["chat"]
    return SimpleNamespace(
        chat_id=chat["id"],
        chat_type=chat["type"],
        chat_title=chat.get("title", ""),
        thread_id=msg.get("message_thread_id") if msg.get("is_topic_message") else None,
        reply_to=reply_to,
        user=user,
    )


def chat_allowed(chat_id):
    return chat_id in ALLOWED_CHATS


def sess_put(chat_id, msg_id, query, uid):
    with _sess_lock:
        if len(SESSIONS) >= 1000:
            SESSIONS.pop(next(iter(SESSIONS)))
        SESSIONS[(chat_id, msg_id)] = {"q": query, "uid": uid}


def sess_get(msg):
    with _sess_lock:
        s = SESSIONS.get((msg["chat"]["id"], msg["message_id"]))
    if s:
        return s
    # after a restart: fall back to the message the prompt replied to
    orig = msg.get("reply_to_message") or {}
    text = re.sub(r"^/\w+(?:@\w+)?\s*", "", str(orig.get("text") or "")).strip()
    if text and orig.get("from"):
        return {"q": text[:100], "uid": orig["from"]["id"]}
    return None


# ============================================================================ messages & keyboards


def prompt_text(query, name):
    return (
        f"🔍 <b>ඔබ සොයන්නේ (Search Query):</b> {esc(truncate(query, 80))}\n"
        f"👤 <b>සෙවුම (Requested by):</b> {esc(name)}\n\n"
        "👇 ඔබ සොයන්නේ Movie එකක්ද Series එකක්ද?\n"
        "<i>(Please select Movie or Series below)</i>"
    )


def category_keyboard(uid):
    return [
        [
            {"text": KIND_BTN["movie"], "callback_data": f"c:movie:{uid}", "style": "success"},  # green
            {"text": KIND_BTN["tv"], "callback_data": f"c:tv:{uid}", "style": "danger"},  # red
        ],
        [{"text": "✖️  වසන්න  •  Close", "callback_data": f"x:{uid}", "style": "primary"}],
    ]


def results_text(query, kind, n_site, n_missing):
    return (
        f"🔍 <b>සෙවුම (Query):</b> {esc(truncate(query, 80))}\n"
        f"📂 <b>වර්ගය (Category):</b> {KIND_LABEL[kind]}\n\n"
        "👇 ඔබට අවශ්‍ය නිර්මාණය පහළින් තෝරන්න:\n"
        "<i>(Select your title from the list below)</i>\n\n"
        + (f"✅ Site එකේ ඇත (On site): {n_site}\n" if n_site else "")
        + (f"➕ Site එකේ නැත – Request කරන්න (Not on site): {n_missing}" if n_missing else "")
    ).strip()


def results_keyboard(rows, kind, uid):
    kb = []
    for item, av in rows:
        label = truncate(f"{item['title']}" + (f" ({item['year']})" if item["year"] else ""), 40)
        if av["status"] == "available":
            kb.append([{"text": f"✅  {KIND_ICON[kind]}  {label}  ▶️", "callback_data": f"v:{kind}:{item['id']}:{uid}", "style": "success"}])
        else:
            kb.append([{"text": f"📥  {label}  •  Request", "callback_data": f"r:{kind}:{item['id']}:{uid}", "style": "danger"}])
    kb.append(
        [
            {"text": "⬅️  ආපසු  •  Back", "callback_data": f"b:{uid}", "style": "primary"},
            {"text": "✖️  වසන්න  •  Close", "callback_data": f"x:{uid}", "style": "danger"},
        ]
    )
    return kb


def mention(u):
    if u.get("username"):
        return f"@{esc(u['username'])}"
    name = display_name(u)
    return f'<a href="tg://user?id={u["id"]}">{esc(truncate(name, 40))}</a>'


def welcome_body(who=""):
    return (
        (f"🎉 හායි {who} !\n\n" if who else "")
        + "<b>🎬 Welcome to MovieManiaLK!</b>\n"
        + "\nඅපගේ Community එකට සාදරයෙන් පිළිගන්නවා!\n\n"
        "දැන් ඔයාට Movie සහ TV Series සොයාගැනීමට අපේ Finder Bot භාවිතා කරන්න පුළුවන්.\n\n"
        "🔎 <b>Search Commands</b>\n"
        "• <code>/s Avatar</code>\n"
        "• <code>/s Stranger Things</code>\n\n"
        "✨ <b>Available Features</b>\n"
        "• Movie Finder\n• TV Series Finder\n• Sinhala Subtitle Information\n• Direct Website Access\n\n"
        "Welcome aboard! 💖"
    )


def site_markup(with_group=False):
    rows = [[{"text": "🎞  MOVIEMANIALK  •  Discover  •  Search  •  Explore", "url": SITE, "style": "primary"}]]
    if with_group and GROUP_LINK:
        rows.append([{"text": "👥  Join our Community", "url": GROUP_LINK, "style": "success"}])
    return {"inline_keyboard": rows}


def help_text(is_admin=False):
    t = (
        "<b>📖 Commands</b>\n"
        "/s <i>නම</i> – Movie / TV Series සොයන්න (Search)\n"
        "   උදා: <code>/s Avatar</code>\n"
        "/start – Bot ගැන හැඳින්වීම\n"
        "/help – මෙම උදව් පණිවිඩය\n\n"
        "💡 Group එකේ නම type කළත් හරි. ඉන්පසු <b>Movie</b> හෝ <b>Series</b> තෝරන්න.\n"
        "✅ = Site එකේ ඇත  •  ➕ = Site එකේ නැත, Request කළ හැක\n\n"
        "<i>Bot works only inside our community group.</i>"
    )
    if is_admin:
        t += "\n\n<b>Admin</b>\n/id – chat id\n/requests – pending requests\n/done &lt;id&gt; – mark as added"
    return t


def on_membership(msg):
    """Join -> welcome message, leave -> goodbye. Only in the allowed group."""
    chat = msg["chat"]
    if not chat_allowed(chat["id"]) or time.time() - msg.get("date", 0) > MAX_UPDATE_AGE:
        return
    ctx = make_ctx(msg, None, None)
    joined = [u for u in msg.get("new_chat_members") or [] if not u.get("is_bot")]
    if joined:
        who = ", ".join(mention(u) for u in joined[:5])
        try:
            sent = send_text(ctx, welcome_body(who), reply_markup=site_markup())
            delete_later(chat["id"], sent["message_id"], WELCOME_DELETE)
        except Exception as e:
            log.warning("welcome failed: %s", e)
    left = msg.get("left_chat_member")
    if left and not left.get("is_bot"):
        try:
            sent = send_text(ctx, f"👋 <b>{esc(truncate(display_name(left), 40))}</b> group එකෙන් ඉවත් වුණා.\nනැවත හමුවෙමු! 💔")
            delete_later(chat["id"], sent["message_id"], LEAVE_DELETE)
        except Exception as e:
            log.warning("leave message failed: %s", e)


def build_caption(m, limit=1024):
    kind = m.get("kind", "movie")
    lines = [f"{KIND_ICON[kind]} <b>{esc(m['title'])}</b>" + (f" <i>({esc(m['year'])})</i>" if m["year"] else "")]
    if m["original_title"] and m["original_title"] != m["title"] and len(m["original_title"]) <= 60:
        lines.append(f"<i>{esc(m['original_title'])}</i>")
    lines.append("")
    if m["votes"] > 0:
        v = m["votes"]
        votes = f"{v / 1e6:.1f}M" if v >= 1e6 else (f"{v / 1000:.0f}K" if v >= 10000 else f"{v / 1000:.1f}K") if v >= 1000 else str(v)
        rows = [("⭐ Rating", f"{m['rating']:.1f}/10 · {votes} votes")]
    else:
        rows = [("⭐ Rating", "Not rated yet")]
    if m["runtime"]:
        h, mi = divmod(m["runtime"], 60)
        rows.append(("⏱ Runtime" if kind == "movie" else "⏱ Episode", f"{h}h {mi:02d}m" if h else f"{mi}m"))
    if m["seasons"]:
        rows.append(("📺 Seasons", f"{m['seasons']}" + (f" · {m['episodes']} episodes" if m["episodes"] else "")))
    if m["genres"]:
        rows.append(("🎭 Genre", ", ".join(m["genres"][:3])))
    if m["language"]:
        rows.append(("🗣 Language", m["language"]))
    if m["makers"]:
        rows.append((f"🎬 {m['maker_label']}", m["makers"]))
    if m["cast"]:
        rows.append(("👥 Cast", ", ".join(m["cast"])))
    lines += [f"<b>{k}:</b> {esc(v)}" for k, v in rows]
    footer = ["", "✅ <b>Sinhala Subtitles – Available on MovieManiaLK</b>", "👇 පහළ බටන් එක ඔබා බලන්න / බාගන්න (Tap below to watch or download)"]

    def compose(omax):
        parts = list(lines)
        if m["overview"] and omax > 0:
            parts += ["", f"<blockquote>{esc(truncate(m['overview'], omax))}</blockquote>"]
        return "\n".join(parts + footer)

    omax = 420
    text = compose(omax)
    while len(re.sub(r"<[^>]+>", "", text)) > limit - 20 and omax > 0:
        omax -= 40
        text = compose(omax)
    return text


def send_details(ctx, msg, kind, tmdb_id, answer):
    try:
        movie = tmdb_details(tmdb_id, kind)
    except Exception:
        log.exception("details: TMDB failed for %s", tmdb_id)
        return answer("Could not load details. Please try again.", True)
    if not movie:
        return answer("That title could not be found.", True)
    try:
        avail = SITE_CLIENT.find_item(movie, kind)
    except SiteDown:
        return answer("Site එක සමඟ සම්බන්ධ විය නොහැකි විය. පසුව උත්සාහ කරන්න.", True)
    if avail["status"] != "available":
        return answer("මෙය Site එකේ දැන් නැත. (Not on the site.)", True)
    answer()
    uid = ctx.user.id
    rows = [[{"text": "📩  මෙතනින් ලබාගන්න  •  Download / Watch", "url": avail["url"], "style": "success"}]]
    extra = [{"text": "🌐  Website", "url": SITE, "style": "primary"}]
    if GROUP_LINK:
        extra.append({"text": "👥  Community", "url": GROUP_LINK, "style": "primary"})
    rows.append(extra)
    rows.append([{"text": "✖️  වසන්න  •  Close", "callback_data": f"x:{uid}", "style": "danger"}])
    markup = {"inline_keyboard": rows}
    ctx.reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    caption = build_caption(movie)
    base = {**base_params(ctx), "caption": caption, "parse_mode": "HTML", "reply_markup": markup}
    tg_quiet("deleteMessage", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"]})
    if movie["poster_path"]:
        try:
            auto_delete(ctx, tg("sendPhoto", {**base, "photo": tmdb_image_url(movie["poster_path"])}))
            return
        except Exception as e:
            log.warning("poster send failed for %s: %s", tmdb_id, e)
    send_text(ctx, caption, reply_markup=markup)


# ============================================================================ search


def search_kind(query, kind):
    r = run_search(query, kind)
    return [x for x in r["ranked"] if x["_sim"] >= 0.35][:8]


def annotate(results, kind):
    def one(r):
        item = {"id": r["id"], "title": r.get("title") or "", "original_title": r.get("original_title") or "", "year": r["_year"]}
        try:
            av = SITE_CLIENT.find_item(item, kind)
        except SiteDown as e:
            log.warning("availability unknown for %s: %s", item["id"], e)
            av = {"status": "unknown"}
        return item, av

    rows = list(POOL_AVAIL.map(one, results))
    rows.sort(key=lambda ia: 0 if ia[1]["status"] == "available" else 1)  # on-site first, stable otherwise
    return rows


# ============================================================================ bot logic


def on_message(msg):
    if msg.get("new_chat_members") or msg.get("left_chat_member"):
        return on_membership(msg)
    frm = msg.get("from")
    text = msg.get("text")
    if not frm or frm.get("is_bot") or not isinstance(text, str):
        return
    if time.time() - msg.get("date", 0) > MAX_UPDATE_AGE:
        return  # stale backlog after a restart
    ctx = make_ctx(msg, user_of(frm), msg.get("message_id"))
    is_admin = ctx.user.id in ADMIN_IDS

    m = re.match(r"^/([A-Za-z0-9_]+)(?:@([A-Za-z0-9_]+))?(?:\s+([\s\S]*))?$", text)
    name = target = args = ""
    if m:
        name, target, args = m.group(1).lower(), (m.group(2) or "").lower(), (m.group(3) or "").strip()
        if target and target != ME["username"].lower():
            return  # addressed to another bot

    # ---- admin tools (work anywhere for admins) ----
    if name == "id" and is_admin:
        send_text(ctx, f"Chat ID: <code>{ctx.chat_id}</code>\nType: {esc(ctx.chat_type)}")
        return
    if name == "requests":
        return admin_requests(ctx)
    if name == "done":
        return admin_done(ctx, args)

    # ---- /start and /help (private chat for everyone, group only when addressed) ----
    if name in ("start", "help"):
        if ctx.chat_type == "private":
            if name == "start":
                send_text(ctx, welcome_body(), reply_markup=site_markup(with_group=True))
            else:
                send_text(ctx, help_text(is_admin), reply_markup=site_markup(with_group=True))
            return
        if chat_allowed(ctx.chat_id) and target:
            send_text(ctx, help_text(is_admin))
        return

    # ---- group lock ----
    if not chat_allowed(ctx.chat_id):
        if is_admin and ctx.chat_type != "private":  # admin testing in some other group: explain instead of staying silent / leaving
            if not ALLOWED_CHATS:
                send_text(ctx, f"⚙️ Bot configure කර නැහැ.\nENV එකට මෙය දාන්න:\n<code>ALLOWED_CHAT_ID={ctx.chat_id}</code>")
            else:
                send_text(ctx, f"⚠️ මෙම group එක allowed නැහැ.\nමෙහි ID: <code>{ctx.chat_id}</code>\nAllowed: <code>{', '.join(map(str, sorted(ALLOWED_CHATS)))}</code>\n(Admin නිසා leave වුණේ නැහැ. අනිත් අයට bot වැඩ කරන්නේ නැහැ.)")
            return
        if not ALLOWED_CHATS:
            if ctx.chat_id not in _warned:
                _warned.add(ctx.chat_id)
                log.warning("ALLOWED_CHAT_ID is not set. Message seen in chat %s (%s). Set ALLOWED_CHAT_ID=%s", ctx.chat_id, ctx.chat_type, ctx.chat_id)
            return
        if ctx.chat_type != "private":
            log.info("leaving unauthorised chat %s (%s)", ctx.chat_id, ctx.chat_title)
            tg_quiet("leaveChat", {"chat_id": ctx.chat_id})
        elif cooldown_ok("blocked", ctx.user.id, 30):
            link = f'\n👉 <a href="{esc(GROUP_LINK)}">Join the group</a>' if GROUP_LINK else ""
            send_text(ctx, "⚠️ මෙම Bot වැඩ කරන්නේ Moviemanialk Hub group එකේ පමණි.\n<i>(This bot only works inside our Telegram group.)</i>" + link)
        return

    # ---- allowed group ----
    if name in ("s", "search"):
        return handle_search(ctx, args)
    if name:
        return
    if PLAIN_TEXT and 2 <= len(text.strip()) <= 100 and not re.search(r"https?://|t\.me/", text):
        handle_search(ctx, text.strip())


def handle_search(ctx, raw):
    query = raw[:100].strip()
    if not query:
        notice(ctx, "නම ටයිප් කරන්න. උදා: /s Dude 2025")
        return
    if not cooldown_ok("search", ctx.user.id, COOLDOWN):
        return
    sent = send_text(ctx, prompt_text(query, ctx.user.name), reply_markup={"inline_keyboard": category_keyboard(ctx.user.id)})
    sess_put(ctx.chat_id, sent["message_id"], query, ctx.user.id)
    log.info('search "%s" by %s', query, ctx.user.id)


def on_callback(cq):
    def answer(text=None, alert=False):
        params = {"callback_query_id": cq["id"]}
        if text:
            params.update(text=text, show_alert=alert)
        tg_quiet("answerCallbackQuery", params)

    msg = cq.get("message")
    if not msg or not chat_allowed(msg["chat"]["id"]):
        return answer()
    uid = cq["from"]["id"]
    ctx = make_ctx(msg, user_of(cq["from"]), None)
    data = str(cq.get("data") or "")
    parts = data.split(":")
    kind = parts[0]
    owner = parts[-1] if len(parts) > 1 else ""
    owns = (owner.lstrip("-").isdigit() and int(owner) == uid) or uid in ADMIN_IDS
    mid = {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"]}

    if kind in ("c", "b", "x", "r", "v") and not owns:
        return answer("මෙම menu එක වෙනත් අයෙකුගේ. ඔබට සෙවීමට නම type කරන්න. (This menu belongs to someone else.)", True)

    if kind == "x":
        answer()
        return tg_quiet("deleteMessage", mid)

    if kind == "b":
        sess = sess_get(msg)
        if not sess:
            return answer("⚠️ කාලය ඉකුත් විය. නැවත සොයන්න. (Expired, please search again.)", True)
        answer()
        return tg_quiet("editMessageText", {**mid, "text": prompt_text(sess["q"], ctx.user.name), "parse_mode": "HTML", "reply_markup": {"inline_keyboard": category_keyboard(sess["uid"])}})

    if kind == "c" and len(parts) == 3 and parts[1] in ("movie", "tv"):
        k = parts[1]
        sess = sess_get(msg)
        if not sess:
            return answer("⚠️ කාලය ඉකුත් විය. නැවත සොයන්න. (Expired, please search again.)", True)
        query = sess["q"]
        try:
            good = search_kind(query, k)
            if not good:
                other = "tv" if k == "movie" else "movie"
                try:
                    alt = search_kind(query, other)
                except Exception:
                    alt = []
                if alt:  # wrong category -> popup alert like the screenshot
                    return answer(f"⚠️ මෙම නමින් {KIND_PLURAL[k]} හමු නොවීය!\nකරුණාකර {KIND_LABEL[other]} බටන් එක ඔබා බලන්න.", True)
                return answer("⚠️ කිසිවක් හමු නොවීය! නම හෝ වර්ෂය පරීක්ෂා කර නැවත උත්සාහ කරන්න.\n(No results found)", True)
            rows = annotate(good, k)
        except Exception:
            log.exception('search failed for "%s"', query)
            return answer("Search is temporarily unavailable. Please try again in a moment.", True)
        answer()
        n_site = sum(1 for _, av in rows if av["status"] == "available")
        try:
            tg("editMessageText", {**mid, "text": results_text(query, k, n_site, len(rows) - n_site), "parse_mode": "HTML", "reply_markup": {"inline_keyboard": results_keyboard(rows, k, sess["uid"])}})
        except TgError as e:
            log.warning("could not show results: %s", e)
        return

    if kind == "v" and len(parts) == 4 and parts[1] in ("movie", "tv") and parts[2].isdigit():
        return send_details(ctx, msg, parts[1], int(parts[2]), answer)

    if kind == "r" and len(parts) == 4 and parts[1] in ("movie", "tv") and parts[2].isdigit():
        return handle_request(cq, msg, ctx, parts[1], int(parts[2]), data, answer)
    answer()


def handle_request(cq, msg, ctx, kind, tmdb_id, data, answer):
    if not cooldown_ok("request", cq["from"]["id"], 1.5):
        return answer("One moment, please.")
    try:
        movie = tmdb_details(tmdb_id, kind)
    except Exception:
        log.exception("request: TMDB failed for %s", tmdb_id)
        return answer("Could not load that title. Please try again.", True)
    if not movie:
        return answer("That title could not be found.", True)

    # It may have been added since the list was posted - never file a pointless request.
    try:
        avail = SITE_CLIENT.find_item(movie, kind)
    except SiteDown:
        return answer("Site එක සමඟ සම්බන්ධ විය නොහැකි විය. පසුව උත්සාහ කරන්න. (Could not verify, try again shortly.)", True)
    if avail["status"] == "available":
        answer(f"සුභ ආරංචියක්! \"{movie['title']}\" දැනටමත් Site එකේ ඇත. (Already on the site.)", True)
        return swap_button(msg, data, {"text": f"✅  {truncate(movie['title'], 34)}  ▶️", "url": avail["url"], "style": "success"})

    try:
        status, count = STORE.add_request(movie, ctx.user, SimpleNamespace(id=ctx.chat_id, type=ctx.chat_type, title=ctx.chat_title))
    except Exception:
        log.exception("could not save request")
        return answer("Your request could not be saved right now. Please try again later.", True)

    label = f"{movie['title']} ({movie['year']})" if movie["year"] else movie["title"]
    if status == "duplicate":
        return answer(f"ඔබ දැනටමත් {label} request කර ඇත. (Already requested.)", True)

    answer(f"✅ {label} සඳහා request එක ලැබුණා. ස්තුතියි! (Request received.)", True)
    swap_button(msg, data, {"text": f"✔️  Requested  •  {truncate(movie['title'], 30)}", "callback_data": "noop", "style": "primary"})
    notify_admins(movie, ctx, count)
    if status == "created" and MIRROR:
        threading.Thread(target=SITE_CLIENT.submit_request, args=(movie, ctx.user), daemon=True).start()


def swap_button(msg, data, new_button):
    rows = ((msg.get("reply_markup") or {}).get("inline_keyboard")) or []
    out = [[new_button if b.get("callback_data") == data else b for b in row] for row in rows]
    tg_quiet("editMessageReplyMarkup", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"], "reply_markup": {"inline_keyboard": out}})


def notify_admins(movie, ctx, count):
    where = "Private chat" if ctx.chat_type == "private" else f"{esc(ctx.chat_title or 'Group')} ({esc(ctx.chat_type)})"
    who = f'<a href="tg://user?id={ctx.user.id}">{esc(ctx.user.name)}</a>' + (f" @{esc(ctx.user.username)}" if ctx.user.username else "")
    kind = movie.get("kind", "movie")
    text = "\n".join(
        [
            f"<b>New {'series' if kind == 'tv' else 'movie'} request</b>",
            f"<b>{esc(movie['title'])}</b>" + (f" ({esc(movie['year'])})" if movie["year"] else ""),
            f'TMDB: <a href="https://www.themoviedb.org/{kind}/{movie["id"]}">{kind}:{movie["id"]}</a>',
            f"By: {who}",
            f"From: {where}",
            f"Requests for this title: {count}",
        ]
    )
    for admin in ADMIN_IDS:
        try:
            tg("sendMessage", {"chat_id": admin, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}})
        except TgError as e:
            hint = " (the admin must open the bot and press Start)" if e.code in (400, 403) else ""
            log.warning("could not notify admin %s: %s%s", admin, e, hint)
        except Exception as e:
            log.warning("could not notify admin %s: %s", admin, e)


def admin_requests(ctx):
    if ctx.chat_type != "private" or ctx.user.id not in ADMIN_IDS:
        return
    rows = STORE.pending(25)
    if not rows:
        send_text(ctx, "No pending requests.")
        return
    lines = [f"{i}. <b>{esc(t)}</b>" + (f" ({esc(y)})" if y else "") + f" · {n} request{'s' if n > 1 else ''} · <code>{tid}</code>" for i, (tid, t, y, n) in enumerate(rows, 1)]
    total = STORE.pending_total()
    more = f"\n…and {total - len(rows)} more" if total > len(rows) else ""
    send_text(ctx, f"<b>Pending requests ({total})</b>\n" + "\n".join(lines) + more + "\n\nMark one as added: /done &lt;id&gt;  (series ids look like tv:1234)")


def admin_done(ctx, args):
    if ctx.chat_type != "private" or ctx.user.id not in ADMIN_IDS:
        return
    tid = (args.split() or [""])[0].lower()
    if not re.fullmatch(r"(?:tv:)?\d+", tid):
        send_text(ctx, "Usage: /done &lt;id&gt;  e.g. /done 603 or /done tv:1399")
        return
    title = STORE.mark_done(tid)
    send_text(ctx, f"Marked as added: <b>{esc(title)}</b>" if title else "No request with that id.")


# ============================================================================ runtime

STOP = threading.Event()
EXIT_CODE = 0
POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="upd")


def safe_handle(update):
    try:
        if "message" in update:
            on_message(update["message"])
        elif "callback_query" in update:
            on_callback(update["callback_query"])
        elif "my_chat_member" in update:
            m = update["my_chat_member"]
            if ALLOWED_CHATS and m["chat"]["type"] != "private" and m["chat"]["id"] not in ALLOWED_CHATS and m["new_chat_member"]["status"] in ("member", "administrator"):
                tg_quiet("leaveChat", {"chat_id": m["chat"]["id"]})
            log.info('membership change in "%s" (%s): %s -> %s', m["chat"].get("title") or m["chat"]["id"], m["chat"]["type"], m["old_chat_member"]["status"], m["new_chat_member"]["status"])
    except Exception:
        log.exception("update %s failed", update.get("update_id"))


def deletion_loop():
    while not STOP.is_set():
        try:
            for chat_id, mid in STORE.due_deletions(time.time()):
                tg_quiet("deleteMessage", {"chat_id": chat_id, "message_id": mid})
                STORE.drop_deletion(chat_id, mid)
        except Exception as e:
            log.debug("deletion loop: %s", e)
        STOP.wait(10)


def poll_loop():
    global EXIT_CODE
    offset = STORE.get_offset(ME["id"])
    log.info("polling for updates (offset %s)", offset)
    backoff = 1
    while not STOP.is_set():
        try:
            updates = tg("getUpdates", {"offset": offset, "timeout": 30, "allowed_updates": ALLOWED_UPDATES}, timeout=45)
            backoff = 1
            for u in updates:
                offset = u["update_id"] + 1
                POOL.submit(safe_handle, u)
            if updates:
                STORE.set_offset(ME["id"], offset)
        except TgError as e:
            if e.code == 401:
                log.error("Telegram rejected the BOT_TOKEN (401). Check the variable and redeploy.")
                EXIT_CODE = 1
                STOP.set()
                return
            if e.code == 409:
                log.error("Telegram 409 conflict: another instance of this bot is running. Retrying in 5s.")
                STOP.wait(5)
                continue
            log.warning("getUpdates failed: %s. Retrying in %ss", e, backoff)
            STOP.wait(backoff)
            backoff = min(backoff * 2, 30)
        except Exception as e:
            log.warning("getUpdates failed: %s. Retrying in %ss", e, backoff)
            STOP.wait(backoff)
            backoff = min(backoff * 2, 30)


def main():
    global STORE, EXIT_CODE
    setup_logging()
    missing = [n for n, v in (("BOT_TOKEN", BOT_TOKEN), ("TMDB_API_KEY", TMDB_KEY), ("ADMIN_ID (numeric)", ADMIN_IDS)) if not v]
    if missing:
        log.error("Missing required environment variable(s): %s", ", ".join(missing))
        sys.exit(1)
    if ON_RAILWAY and not _env("RAILWAY_VOLUME_MOUNT_PATH") and not _env("DATA_DIR"):
        log.warning("No Railway Volume detected: requests.db will be lost on every redeploy. Attach a Volume (mount path /data).")

    STORE = Store(DATA_DIR)
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())

    try:
        ME.update(tg("getMe"))
        log.info("logged in as @%s (id %s)", ME["username"], ME["id"])
        tg("deleteWebhook", {"drop_pending_updates": False})
        base = [{"command": "s", "description": "Search a movie or series, e.g. /s Dude 2025"}, {"command": "start", "description": "About the bot"}, {"command": "help", "description": "Commands and help"}]
        tg_quiet("setMyCommands", {"commands": base})
        tg_quiet("setMyCommands", {"commands": [base[0], base[2]], "scope": {"type": "all_group_chats"}})
        if not ALLOWED_CHATS:
            log.warning("ALLOWED_CHAT_ID is not set: the bot will stay silent everywhere. Add the bot to your group, send /id as admin and set ALLOWED_CHAT_ID.")
        for admin in ADMIN_IDS:
            if tg_quiet("getChat", {"chat_id": admin}) is None:
                log.warning("Admin %s has not started this bot yet - open @%s and press Start, otherwise request alerts cannot be delivered.", admin, ME["username"])
    except TgError as e:
        log.error("startup failed: %s", e)
        STORE.close()
        sys.exit(1)

    threading.Thread(target=poll_loop, daemon=True, name="poller").start()
    threading.Thread(target=deletion_loop, daemon=True, name="cleaner").start()
    STOP.wait()

    log.info("shutting down gracefully")
    t = threading.Thread(target=POOL.shutdown, kwargs={"wait": True})
    t.start()
    t.join(10)
    for timer in list(_timers):
        timer.cancel()
    STORE.close()
    log.info("bye")
    sys.exit(EXIT_CODE)


if __name__ == "__main__":
    main()
