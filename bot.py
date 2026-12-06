#!/usr/bin/env python3
"""
MovieManiaLK Telegram Bot  -  single file, Python standard library only.
(Pillow is optional: with it the card image gets the real MovieManiaLK logo header.)

    /s Movie Name         search (also /s@YourBot Movie Name in groups)
    admin (private chat): /requests   /done <tmdb id>

Reuses the EXISTING website backend (no database keys needed):
    GET  {SITE}/api/movies?type=movie   -> catalog  [{id,title,year,type}]   (header X-Frontend-Access: true)
    GET  {SITE}/api/movie/<id>          -> item.tmdbId (to confirm it is the same film)
    POST {SITE}/api/requests            -> mirrors each new request into the website request list
    Page URL                            -> {SITE}/movie/<id>-sinhala-subtitles
    Logo                                -> {SITE}/icons/icon-512.png

Environment variables:
    BOT_TOKEN, TMDB_API_KEY, ADMIN_ID            (required; ADMIN_ID may be a comma separated list)
    SITE_URL=https://www.moviemanialk.com        DATA_DIR=./data  (Railway Volume: RAILWAY_VOLUME_MOUNT_PATH)
    MIRROR_REQUESTS_TO_SITE=true  CATALOG_TTL_SECONDS=120  SEARCH_COOLDOWN_SECONDS=4  LOG_LEVEL=INFO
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

try:  # optional
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None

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
COMPOSE_IMAGES = _env("COMPOSE_IMAGES", "true").lower() != "false"
TG_BASE = (_env("TELEGRAM_API_BASE") or "https://api.telegram.org").rstrip("/")
TMDB_BASE = (_env("TMDB_API_BASE") or "https://api.themoviedb.org/3").rstrip("/")
TMDB_IMG = (_env("TMDB_IMAGE_BASE") or "https://image.tmdb.org/t/p").rstrip("/")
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


def tmdb_search(query, year=None):
    query = (query or "").strip()
    if not query:
        return []
    key = f"{query.lower()}|{year or ''}"
    hit = _search_cache.get(key)
    if hit is not None:
        return hit
    data = tmdb_get("/search/movie", query=query, year=year, include_adult="false", language="en-US", page=1)
    return _search_cache.set(key, data.get("results") or [])


def tmdb_details(movie_id):
    key = str(movie_id)
    hit = _detail_cache.get(key)
    if hit is not None:
        return hit
    try:
        d = tmdb_get(f"/movie/{urllib.parse.quote(str(movie_id))}", language="en-US", append_to_response="credits")
    except TmdbNotFound:
        return None
    credits = d.get("credits") or {}
    lang = next((l for l in d.get("spoken_languages") or [] if l.get("iso_639_1") == d.get("original_language")), None)
    movie = {
        "id": d["id"],
        "title": d.get("title") or d.get("original_title") or "Untitled",
        "original_title": d.get("original_title") or "",
        "year": str(d.get("release_date") or "")[:4],
        "overview": (d.get("overview") or "").strip(),
        "rating": float(d.get("vote_average") or 0),
        "votes": int(d.get("vote_count") or 0),
        "runtime": int(d.get("runtime") or 0),
        "genres": [g["name"] for g in d.get("genres") or []],
        "language": (lang or {}).get("english_name") or (d.get("original_language") or "").upper(),
        "poster_path": d.get("poster_path"),
        "director": ", ".join([c["name"] for c in credits.get("crew") or [] if c.get("job") == "Director"][:2]),
        "cast": [c["name"] for c in (credits.get("cast") or [])[:4]],
    }
    return _detail_cache.set(key, movie)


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


def run_search(query):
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

    add(tmdb_search(title, year))  # must succeed, otherwise the caller reports a temporary error
    if year and not strong():
        safe("no-year", lambda: tmdb_search(title))
    if not strong():
        try:
            suggestions = SITE_CLIENT.suggest(qn, year)
        except Exception:
            suggestions = []
        for s in suggestions[:2]:
            safe("site-suggest", lambda s=s: tmdb_search(s, year))
            if strong():
                break
    if not strong():
        words = qn.split()
        for n in range(len(words) - 1, 0, -1):
            if n < len(words) - 2:
                break
            safe("shorter", lambda n=n: tmdb_search(" ".join(words[:n])))
            if strong():
                break
    if not pool and len(qn) >= 5 and " " not in qn:
        for cut in (1, 2):
            safe("trim", lambda cut=cut: tmdb_search(qn[: len(qn) - cut]))
            if pool:
                break
    r = ranked()
    return {"title": title, "year": year, "ranked": r, "decision": decide(r)}


# ============================================================================ MovieManiaLK (existing backend)


class SiteDown(Exception):
    pass


_TV_TYPES = {"tv", "series", "tv-series", "tvseries", "tvshows", "tv_shows", "tv-shows", "tv show", "tvshow", "show", "tv shows"}


class SiteClient:
    def __init__(self):
        self._catalog = None  # (time, items)
        self._lock = threading.Lock()
        self._details = TtlCache(3600, 500)

    def movie_url(self, movie_id):
        return f"{SITE}/movie/{urllib.parse.quote(str(movie_id), safe='')}-sinhala-subtitles"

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

    def catalog(self):
        with self._lock:
            if self._catalog and time.time() - self._catalog[0] < CATALOG_TTL:
                return self._catalog[1]
            try:
                data = self._request("/api/movies?type=movie", timeout=25)
                if not isinstance(data, dict) or not isinstance(data.get("movies"), list):
                    raise RuntimeError("unexpected /api/movies response")
                items = []
                for m in data["movies"]:
                    if not m or m.get("id") is None or not m.get("title"):
                        continue
                    if str(m.get("type") or "").strip().lower() in _TV_TYPES:
                        continue
                    ym = re.search(r"(?:19|20)\d{2}", str(m.get("year") or ""))
                    items.append({"id": str(m["id"]), "title": str(m["title"]), "year": ym.group(0) if ym else "", "norm": normalize(m["title"])})
                self._catalog = (time.time(), items)
                return items
            except Exception as e:
                if self._catalog:
                    log.warning("catalog refresh failed, using cached copy: %s", e)
                    return self._catalog[1]
                raise SiteDown(str(e))

    def suggest(self, qnorm, year):
        out = []
        for it in self.catalog():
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

    def _detail(self, movie_id):
        hit = self._details.get(movie_id)
        if hit is not None:
            return hit or None
        try:
            data = self._request(f"/api/movie/{urllib.parse.quote(movie_id, safe='')}")
            item = data.get("item") or {}
            self._details.set(movie_id, item)
            return item
        except Exception as e:
            log.debug("detail lookup failed for %s: %s", movie_id, e)
            return None

    def find_movie(self, movie):
        """
        Is this TMDB movie REALLY on MovieManiaLK?
          - exact title + same year (and if the site record stores a tmdbId it must match), or
          - near-exact title + same year AND a matching stored tmdbId.
        Anything weaker counts as missing. Raises SiteDown if the catalog cannot be read.
        """
        items = self.catalog()
        titles = {t for t in (normalize(movie["title"]), normalize(movie["original_title"])) if t}
        year = str(movie["year"] or "")
        candidates = []
        for it in items:
            exact = it["norm"] in titles
            fuzzy = not exact and any(similarity(t, it["norm"]) >= 0.88 for t in titles)
            if not exact and not fuzzy:
                continue
            if year and it["year"] and it["year"] != year:
                continue
            candidates.append((it, exact, bool(year and it["year"] == year)))
        candidates.sort(key=lambda c: not (c[1] and c[2]))
        for it, exact, year_ok in candidates[:3]:
            detail = self._detail(it["id"]) or {}
            site_tmdb = str(detail.get("tmdbId") if detail.get("tmdbId") is not None else "").strip()
            if site_tmdb:
                if site_tmdb == str(movie["id"]):
                    return {"status": "available", "url": self.movie_url(it["id"]), "via": "tmdbId"}
                continue  # looks the same but is a different TMDB movie
            if exact and year_ok:
                return {"status": "available", "url": self.movie_url(it["id"]), "via": "title+year"}
        return {"status": "missing"}

    def submit_request(self, movie, user):
        try:
            self._request(
                "/api/requests",
                method="POST",
                body={
                    "movie": f"{movie['title']} ({movie['year']})" if movie["year"] else movie["title"],
                    "tmdbId": str(movie["id"]),
                    "mediaType": "movie",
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
            """
        )
        n = self.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        log.info("request store ready: %s request(s) in %s", n, self.path)

    def add_request(self, movie, user, chat):
        """Returns (status, count): status is 'created', 'added' or 'duplicate'."""
        tid, now = str(movie["id"]), datetime.now(timezone.utc).isoformat()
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


# ============================================================================ message formatting

esc = lambda s: html.escape(str(s if s is not None else ""), quote=False)


def truncate(text, limit):
    s = re.sub(r"\s+", " ", text or "").strip()
    if len(s) <= limit:
        return s
    cut = s[: max(1, limit - 1)]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > limit * 0.6 else cut).rstrip(" .,;:!-") + "…"


def _visible_len(h):
    return len(re.sub(r"&(amp|lt|gt);", "x", re.sub(r"<[^>]+>", "", h)))


def build_caption(m, status, limit=1024):
    lines = [f"<b>{esc(m['title'])}</b>" + (f" <i>({esc(m['year'])})</i>" if m["year"] else "")]
    if m["original_title"] and m["original_title"] != m["title"] and len(m["original_title"]) <= 60:
        lines.append(f"<i>{esc(m['original_title'])}</i>")
    lines.append("")
    if m["votes"] > 0:
        v = m["votes"]
        votes = f"{v / 1e6:.1f}M" if v >= 1e6 else (f"{v / 1000:.0f}K" if v >= 10000 else f"{v / 1000:.1f}K") if v >= 1000 else str(v)
        rows = [("Rating", f"{m['rating']:.1f}/10  ·  {votes} votes")]
    else:
        rows = [("Rating", "Not rated yet")]
    if m["runtime"]:
        h, mi = divmod(m["runtime"], 60)
        rows.append(("Runtime", f"{h}h {mi:02d}m" if h else f"{mi}m"))
    if m["genres"]:
        rows.append(("Genre", ", ".join(m["genres"][:3])))
    if m["language"]:
        rows.append(("Language", m["language"]))
    if m["director"]:
        rows.append(("Director", m["director"]))
    if m["cast"]:
        rows.append(("Cast", ", ".join(m["cast"])))
    lines += [f"<b>{k}</b>  {esc(v)}" for k, v in rows]

    footer = [""]
    if status == "available":
        footer.append("<b>Available on MovieManiaLK</b>")
    elif status == "missing":
        footer += ["<b>Not available on MovieManiaLK yet.</b>", "Tap the button below to request this movie."]
    else:
        footer += ["<b>Availability could not be checked.</b>", "MovieManiaLK did not respond. Please try again in a moment."]

    def compose(omax):
        parts = list(lines)
        if m["overview"] and omax > 0:
            parts += ["", f"<blockquote>{esc(truncate(m['overview'], omax))}</blockquote>"]
        return "\n".join(parts + footer)

    omax = 420
    text = compose(omax)
    while _visible_len(text) > limit - 10 and omax > 0:
        omax -= 40
        text = compose(omax)
    return text


def card_keyboard(m, avail, user_id):
    if avail["status"] == "available":
        return [[{"text": "WATCH ON MOVIEMANIALK", "url": avail["url"]}]]
    if avail["status"] == "missing":
        return [[{"text": "REQUEST THIS MOVIE", "callback_data": f"req:{m['id']}"}]]
    return [[{"text": "CHECK AGAIN", "callback_data": f"pick:{m['id']}:{user_id}"}]]


def picker_text(query):
    return f"<b>Select a movie</b>\nResults for “{esc(truncate(query, 60))}”"


def picker_keyboard(options, user_id):
    rows = [[{"text": truncate(f"{r['title']}" + (f" ({r['_year']})" if r["_year"] else ""), 56), "callback_data": f"pick:{r['id']}:{user_id}"}] for r in options]
    rows.append([{"text": "Cancel", "callback_data": f"x:{user_id}"}])
    return rows


def help_text(username):
    lines = [f"<b>{BRAND}</b>", "Search any movie and see instantly whether it is on MovieManiaLK.", "", "<b>Usage</b>", "/s Movie Name", "/s Dude 2025", ""]
    if username:
        lines.append(f"In groups you can also use /s@{esc(username)} Movie Name")
    lines.append("Add the release year to be more precise.")
    return "\n".join(lines)


# ============================================================================ card image (optional Pillow)

_logo_cache = {"loaded": False, "img": None}
_logo_lock = threading.Lock()


def _get_logo():
    with _logo_lock:
        if not _logo_cache["loaded"]:
            _logo_cache["loaded"] = True
            for path in ("/icons/icon-512.png", "/logo.png"):  # the site's own assets
                try:
                    status, raw = http(f"{SITE}{path}", timeout=10)
                    if status == 200:
                        _logo_cache["img"] = Image.open(io.BytesIO(raw)).convert("RGBA")
                        break
                except Exception as e:
                    log.warning("logo download failed (%s): %s", path, e)
        return _logo_cache["img"]


def compose_card(poster_bytes):
    """Black header with the real MovieManiaLK logo + crimson rule, then the official poster."""
    if Image is None or not COMPOSE_IMAGES:
        return None
    logo = _get_logo()
    if logo is None:
        return None
    W, HEADER, RULE = 500, 76, 3
    if poster_bytes:
        poster = Image.open(io.BytesIO(poster_bytes)).convert("RGB")
        poster = poster.resize((W, max(1, round(poster.height * W / poster.width))), Image.LANCZOS)
        body_h = poster.height
    else:
        poster, body_h = None, 320
    canvas = Image.new("RGB", (W, HEADER + RULE + body_h), (10, 9, 8))
    small = logo.resize((48, 48), Image.LANCZOS)
    canvas.paste(small, ((W - 48) // 2, (HEADER - 48) // 2), small)
    canvas.paste((232, 38, 42), (0, HEADER, W, HEADER + RULE))
    if poster is not None:
        canvas.paste(poster, (0, HEADER + RULE))
    else:
        canvas.paste((20, 18, 17), (0, HEADER + RULE, W, HEADER + RULE + body_h))
        big = logo.resize((140, 140), Image.LANCZOS)
        canvas.paste(big, ((W - 140) // 2, HEADER + RULE + (body_h - 140) // 2), big)
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=88)
    return out.getvalue()


# ============================================================================ bot logic

ME = {}
STORE = None
_cooldowns = {"search": {}, "request": {}}
_cooldown_lock = threading.Lock()
_file_ids = {}
_timers = set()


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


def send_text(ctx, text, **extra):
    return tg("sendMessage", {**base_params(ctx), "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}, **extra})


def notice(ctx, text):
    """Short hints vanish by themselves in groups so the chat stays clean."""
    sent = send_text(ctx, text)
    if ctx.chat_type != "private":
        t = threading.Timer(EPHEMERAL_SECONDS, lambda: tg_quiet("deleteMessage", {"chat_id": ctx.chat_id, "message_id": sent["message_id"]}))
        t.daemon = True
        _timers.add(t)
        t.start()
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


def on_message(msg):
    frm = msg.get("from")
    text = msg.get("text")
    if not frm or frm.get("is_bot") or not isinstance(text, str):
        return
    if time.time() - msg.get("date", 0) > MAX_UPDATE_AGE:
        return  # stale backlog after a restart
    ctx = make_ctx(msg, user_of(frm), msg.get("message_id"))

    m = re.match(r"^/([A-Za-z0-9_]+)(?:@([A-Za-z0-9_]+))?(?:\s+([\s\S]*))?$", text)
    if m:
        name, target, args = m.group(1).lower(), (m.group(2) or "").lower(), (m.group(3) or "").strip()
        if target and target != ME["username"].lower():
            return  # addressed to another bot
        addressed = ctx.chat_type == "private" or bool(target)
        if name in ("s", "search"):
            return handle_search(ctx, args)
        if name in ("start", "help"):
            if addressed:
                send_text(ctx, help_text(ME["username"]))
            return
        if name == "requests":
            return admin_requests(ctx)
        if name == "done":
            return admin_done(ctx, args)
        return
    if ctx.chat_type == "private" and text.strip():
        handle_search(ctx, text.strip())  # plain text in private chat = search


def handle_search(ctx, raw):
    query = raw[:100].strip()
    if not query:
        notice(ctx, "Send the movie name after the command, for example:\n/s Dude 2025")
        return
    if not cooldown_ok("search", ctx.user.id, COOLDOWN):
        if ctx.chat_type == "private":
            notice(ctx, "Please wait a few seconds before searching again.")
        return
    tg_quiet("sendChatAction", {"chat_id": ctx.chat_id, "action": "typing", **({"message_thread_id": ctx.thread_id} if ctx.thread_id else {})})
    try:
        result = run_search(query)
    except Exception:
        log.exception('search failed for "%s"', query)
        notice(ctx, "Search is temporarily unavailable. Please try again in a moment.")
        return
    d = result["decision"]
    log.info('search "%s" by %s in %s: %s', query, ctx.user.id, ctx.chat_type, d["mode"])
    if d["mode"] == "none":
        send_text(ctx, f"No movies found for “{esc(query)}”.\nCheck the spelling or add the release year, for example <code>/s Dune 2021</code>.")
    elif d["mode"] == "single":
        send_card(ctx, d["pick"]["id"])
    else:
        send_text(ctx, picker_text(query), reply_markup={"inline_keyboard": picker_keyboard(d["options"], ctx.user.id)})


def send_card(ctx, tmdb_id):
    try:
        movie = tmdb_details(tmdb_id)
    except Exception:
        log.exception("TMDB details failed for %s", tmdb_id)
        notice(ctx, "Could not load that movie right now. Please try again in a moment.")
        return
    if not movie:
        notice(ctx, "That movie could not be found.")
        return
    try:
        avail = SITE_CLIENT.find_movie(movie)
    except SiteDown as e:
        log.warning("availability unknown for %s: %s", movie["id"], e)
        avail = {"status": "unknown"}

    caption = build_caption(movie, avail["status"])
    markup = {"inline_keyboard": card_keyboard(movie, avail, ctx.user.id)}
    base = {**base_params(ctx), "caption": caption, "parse_mode": "HTML", "reply_markup": markup}

    def remember(sent):
        photos = (sent or {}).get("photo") or []
        if photos:
            if len(_file_ids) > 500:
                _file_ids.pop(next(iter(_file_ids)))
            _file_ids[movie["id"]] = photos[-1]["file_id"]

    try:
        cached = _file_ids.get(movie["id"])
        if cached:
            try:
                remember(tg("sendPhoto", {**base, "photo": cached}))
                return
            except Exception as e:
                log.debug("cached photo rejected (%s); rebuilding", e)
                _file_ids.pop(movie["id"], None)
        if Image is not None and COMPOSE_IMAGES:
            poster = tmdb_image(movie["poster_path"]) if movie["poster_path"] else None
            card = compose_card(poster)
            if card:
                remember(tg("sendPhoto", base, files={"photo": (f"movie-{movie['id']}.jpg", card, "image/jpeg")}))
                return
        if movie["poster_path"]:
            remember(tg("sendPhoto", {**base, "photo": tmdb_image_url(movie["poster_path"])}))
            return
    except Exception as e:
        log.warning("photo card failed for %s, sending text instead: %s", movie["id"], e)
    send_text(ctx, caption, reply_markup=markup)


def on_callback(cq):
    def answer(text=None, alert=False):
        params = {"callback_query_id": cq["id"]}
        if text:
            params.update(text=text, show_alert=alert)
        tg_quiet("answerCallbackQuery", params)

    msg = cq.get("message")
    if not msg:
        return answer()
    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    ctx = make_ctx(msg, user_of(cq["from"]), reply_to)
    parts = str(cq.get("data") or "").split(":")
    kind = parts[0]
    owner = parts[-1] if len(parts) > 1 else ""
    owns = owner.lstrip("-").isdigit() and int(owner) == cq["from"]["id"]
    delete = lambda: tg_quiet("deleteMessage", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"]})

    if kind == "pick":
        if not owns:
            return answer("This menu belongs to someone else. Send /s Movie Name to search.")
        answer()
        delete()
        return send_card(ctx, int(parts[1]))
    if kind == "x":
        if not owns:
            return answer("This menu belongs to someone else.")
        answer()
        return delete()
    if kind == "req" and len(parts) > 1 and parts[1].isdigit():
        return handle_request(cq, msg, ctx, int(parts[1]), answer)
    answer()


def handle_request(cq, msg, ctx, tmdb_id, answer):
    if not cooldown_ok("request", cq["from"]["id"], 1.5):
        return answer("One moment, please.")
    try:
        movie = tmdb_details(tmdb_id)
    except Exception:
        log.exception("request: TMDB failed for %s", tmdb_id)
        return answer("Could not load that movie. Please try again.", True)
    if not movie:
        return answer("That movie could not be found.", True)

    # It may have been added since the card was posted - never file a pointless request.
    try:
        avail = SITE_CLIENT.find_movie(movie)
    except SiteDown:
        return answer("MovieManiaLK could not be reached to verify this request. Please try again shortly.", True)
    if avail["status"] == "available":
        answer(f"Good news: \"{movie['title']}\" is already on MovieManiaLK.", True)
        tg_quiet("editMessageReplyMarkup", {"chat_id": ctx.chat_id, "message_id": msg["message_id"], "reply_markup": {"inline_keyboard": [[{"text": "WATCH ON MOVIEMANIALK", "url": avail["url"]}]]}})
        return

    try:
        status, count = STORE.add_request(movie, ctx.user, SimpleNamespace(id=ctx.chat_id, type=ctx.chat_type, title=ctx.chat_title))
    except Exception:
        log.exception("could not save request")
        return answer("Your request could not be saved right now. Please try again later.", True)

    label = f"{movie['title']} ({movie['year']})" if movie["year"] else movie["title"]
    if status == "duplicate":
        return answer(f"You have already requested {label}. It will be added as soon as possible.", True)

    answer(f"Request received for {label}. Thank you!", True)
    if ctx.chat_type == "private":
        tg_quiet("editMessageReplyMarkup", {"chat_id": ctx.chat_id, "message_id": msg["message_id"], "reply_markup": {"inline_keyboard": [[{"text": "REQUEST SUBMITTED", "callback_data": "noop"}]]}})

    notify_admins(movie, ctx, count)
    if status == "created" and MIRROR:
        threading.Thread(target=SITE_CLIENT.submit_request, args=(movie, ctx.user), daemon=True).start()


def notify_admins(movie, ctx, count):
    where = "Private chat" if ctx.chat_type == "private" else f"{esc(ctx.chat_title or 'Group')} ({esc(ctx.chat_type)})"
    who = f'<a href="tg://user?id={ctx.user.id}">{esc(ctx.user.name)}</a>' + (f" @{esc(ctx.user.username)}" if ctx.user.username else "")
    text = "\n".join(
        [
            "<b>New movie request</b>",
            f"<b>{esc(movie['title'])}</b>" + (f" ({esc(movie['year'])})" if movie["year"] else ""),
            f'TMDB: <a href="https://www.themoviedb.org/movie/{movie["id"]}">{movie["id"]}</a>',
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
    send_text(ctx, f"<b>Pending requests ({total})</b>\n" + "\n".join(lines) + more + "\n\nMark one as added: /done &lt;tmdb id&gt;")


def admin_done(ctx, args):
    if ctx.chat_type != "private" or ctx.user.id not in ADMIN_IDS:
        return
    tid = (args.split() or [""])[0]
    if not tid.isdigit():
        send_text(ctx, "Usage: /done &lt;tmdb id&gt;")
        return
    title = STORE.mark_done(tid)
    send_text(ctx, f"Marked as added: <b>{esc(title)}</b>" if title else "No request with that TMDB id.")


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
            log.info('membership change in "%s" (%s): %s -> %s', m["chat"].get("title") or m["chat"]["id"], m["chat"]["type"], m["old_chat_member"]["status"], m["new_chat_member"]["status"])
    except Exception:
        log.exception("update %s failed", update.get("update_id"))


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
    if Image is None:
        log.info("Pillow not installed: cards use the plain TMDB poster (add Pillow to requirements.txt for the logo header).")

    STORE = Store(DATA_DIR)
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())

    try:
        ME.update(tg("getMe"))
        log.info("logged in as @%s (id %s)", ME["username"], ME["id"])
        tg("deleteWebhook", {"drop_pending_updates": False})
        base = [{"command": "s", "description": "Search a movie, e.g. /s Dude 2025"}, {"command": "help", "description": "How to use the bot"}]
        tg_quiet("setMyCommands", {"commands": base})
        tg_quiet("setMyCommands", {"commands": base[:1], "scope": {"type": "all_group_chats"}})
        for admin in ADMIN_IDS:
            if tg_quiet("getChat", {"chat_id": admin}) is None:
                log.warning("Admin %s has not started this bot yet - open @%s and press Start, otherwise request alerts cannot be delivered.", admin, ME["username"])
    except TgError as e:
        log.error("startup failed: %s", e)
        STORE.close()
        sys.exit(1)

    threading.Thread(target=poll_loop, daemon=True, name="poller").start()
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
