import os
import re
import time
import uuid
import shutil
import asyncio
import logging
from urllib.parse import urlparse, unquote

import aiohttp
from pyrogram import Client, filters, idle
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("uploader")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]

DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "downloads")
# Telegram platform limit (bot account via MTProto = 2000 MiB). Bot ගේ hard limit එකක් නෙවෙයි,
# Telegram එකේම සීමාව. අවශ්‍ය නම් ENV වලින් වෙනස් කරන්න.
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "2000")) * 1024 * 1024
DISK_RESERVE = 100 * 1024 * 1024
UPDATE_INTERVAL = 3  # seconds between progress edits
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "2"))   # එකවර process වෙන files ගාණ
MAX_PER_USER = int(os.environ.get("MAX_PER_USER", "3"))       # එක user කෙනෙකුට queue එකේ තියෙන උපරිම files (0 = සීමාවක් නැහැ)
URL_RE = re.compile(r"https?://\S+", re.I)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
app = Client("uploader", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN,
             workdir=DOWNLOAD_DIR, max_concurrent_transmissions=4)


class Job:
    def __init__(self, client, message, url, markup):
        self.id = uuid.uuid4().hex[:10]
        self.client, self.message, self.url, self.markup = client, message, url, markup
        self.user_id = message.from_user.id if message.from_user else message.chat.id
        self.status = None
        self.task = None
        self.cancelled = False
        self.last_text = ""


queue: asyncio.Queue = asyncio.Queue()
waiting: list[Job] = []          # පෙළේ ඉන්න jobs (පිළිවෙලට)
running: dict[str, Job] = {}     # දැන් process වෙන jobs
jobs: dict[str, Job] = {}        # සියලු active jobs


class BotError(Exception):
    pass


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def fmt_time(s: float) -> str:
    s = int(s)
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h}h {m}m {s}s" if h else f"{m}m {s}s" if m else f"{s}s"


def bar(pct: float, width: int = 12) -> str:
    filled = int(width * pct / 100)
    return "█" * filled + "░" * (width - filled)


def safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    return name[:200] or "file"


class Progress:
    def __init__(self, msg: Message, title: str, markup=None):
        self.msg, self.title, self.markup = msg, title, markup
        self.start = time.time()
        self.last = 0.0

    async def __call__(self, current: int, total: int, force: bool = False):
        now = time.time()
        if not force and now - self.last < UPDATE_INTERVAL:
            return
        self.last = now
        elapsed = max(now - self.start, 0.001)
        speed = current / elapsed
        if total:
            pct = current * 100 / total
            eta = (total - current) / speed if speed else 0
            text = (f"{self.title}\n\n[{bar(pct)}] {pct:.1f}%\n"
                    f"📦 {human(current)} / {human(total)}\n"
                    f"⚡ {human(speed)}/s\n⏳ ETA: {fmt_time(eta)}")
        else:
            text = (f"{self.title}\n\n📦 {human(current)} (size නොදනී)\n"
                    f"⚡ {human(speed)}/s\n⏱ {fmt_time(elapsed)}")
        try:
            await self.msg.edit_text(text, reply_markup=self.markup)
        except (MessageNotModified, FloodWait):
            pass
        except Exception as e:
            log.debug("edit failed: %s", e)


async def safe_edit(msg: Message, text: str, **kw):
    """Message edit කරනවා; 'same content' සහ FloodWait errors නිකම් ignore කරනවා."""
    try:
        await msg.edit_text(text, **kw)
    except (MessageNotModified, FloodWait):
        pass
    except Exception as e:
        log.debug("edit failed: %s", e)


async def fetch_and_save(url: str, folder: str, status: Message, markup):
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=90)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": UA}) as s:
        async with s.get(url, allow_redirects=True) as r:
            # ---- 1. URL පරීක්ෂාව ----
            if r.status != 200:
                raise BotError(f"Server එක HTTP {r.status} ලබා දුන්නා.")
            ctype = r.headers.get("Content-Type", "").lower()
            if "text/html" in ctype:
                raise BotError("මෙය Direct Download Link එකක් නෙවෙයි (Web page එකක්).")

            total = r.content_length or 0
            name = None
            if r.content_disposition and r.content_disposition.filename:
                name = r.content_disposition.filename
            if not name:
                name = unquote(os.path.basename(urlparse(str(r.url)).path))
            name = safe_name(name)

            free = shutil.disk_usage(DOWNLOAD_DIR).free - DISK_RESERVE
            if total and total > free:
                raise BotError(f"Railway storage ප්‍රමාණවත් නැහැ.\n"
                               f"File: {human(total)} | Free: {human(max(free, 0))}")
            if total and total > MAX_UPLOAD_BYTES:
                raise BotError(f"File එක {human(total)} — Telegram upload සීමාව "
                               f"({human(MAX_UPLOAD_BYTES)}) ඉක්මවයි.")

            await safe_edit(status, 
                f"✅ Link එක වලංගුයි\n📄 {name}\n📦 "
                f"{human(total) if total else 'Unknown size'}\n\n⬇️ Download ආරම්භ වෙනවා...",
                reply_markup=markup)

            # ---- 2. Download + progress ----
            path = os.path.join(folder, name)
            prog = Progress(status, f"⬇️ Downloading\n📄 {name}", markup)
            done = 0
            with open(path, "wb") as f:
                async for chunk in r.content.iter_chunked(1024 * 512):
                    f.write(chunk)
                    done += len(chunk)
                    if done > MAX_UPLOAD_BYTES:
                        raise BotError("Download size එක Telegram සීමාව ඉක්මවූවා.")
                    if done % (8 * 1024 * 1024) < len(chunk):
                        if shutil.disk_usage(DOWNLOAD_DIR).free < DISK_RESERVE // 2:
                            raise BotError("Railway storage පිරී ගියා.")
                    await prog(done, total)
            await prog(done, total or done, force=True)
            return path, name


def queue_text(job: Job) -> str:
    pos = waiting.index(job) + 1
    mine = sum(1 for j in waiting if j.user_id == job.user_id)
    return ("⏳ ඔබේ file එක Queue එකට add කළා. ඉක්මනින් process කරනවා.\n\n"
            f"🌍 Global position: {pos} | 👤 Your waiting: {mine}")


async def refresh_positions():
    for job in list(waiting):
        if job not in waiting:
            continue
        text = queue_text(job)
        if text == job.last_text:
            continue
        job.last_text = text
        try:
            await safe_edit(job.status, text, reply_markup=job.markup)
        except FloodWait as e:
            await asyncio.sleep(min(e.value, 5))
        except Exception:
            pass
        await asyncio.sleep(0.3)


async def process(job: Job):
    client, message, status, markup = job.client, job.message, job.status, job.markup
    folder = os.path.join(DOWNLOAD_DIR, job.id)
    os.makedirs(folder, exist_ok=True)
    try:
        await safe_edit(status, "🔍 Link එක පරීක්ෂා කරනවා...", reply_markup=markup)
        path, name = await fetch_and_save(job.url, folder, status, markup)

        # ---- 3. Telegram Upload + progress ----
        size = os.path.getsize(path)
        await safe_edit(status, 
            f"✅ Download සම්පූර්ණයි\n📄 {name}\n📦 {human(size)}\n\n"
            f"⬆️ Telegram වෙත upload ආරම්භ වෙනවා...", reply_markup=markup)
        up = Progress(status, f"⬆️ Uploading\n📄 {name}", markup)

        # Pyrogram අවශ්‍ය කරන්නේ සැබෑ `async def` function එකක් (callable object එකක් නෙවෙයි)
        async def upload_cb(current, total):
            await up(current, total)

        await client.send_document(
            chat_id=message.chat.id,
            document=path,
            file_name=name,
            caption=f"📄 {name}\n📦 {human(size)}",
            force_document=True,
            progress=upload_cb,
        )
        # ---- 4. අවසන් ----
        await safe_edit(status, f"✅ Upload සම්පූර්ණයි!\n📄 {name}")
    except asyncio.CancelledError:
        await safe_edit(status, "🚫 Cancel කළා.")
    except BotError as e:
        await safe_edit(status, f"❌ {e}")
    except aiohttp.ClientError as e:
        await safe_edit(status, f"❌ Network error: {e}")
    except Exception as e:
        log.exception("task failed")
        await safe_edit(status, f"❌ Error: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)   # storage නිදහස් කරනවා


async def worker():
    while True:
        job = await queue.get()
        try:
            if job.cancelled:
                continue
            if job in waiting:
                waiting.remove(job)
            running[job.id] = job
            asyncio.create_task(refresh_positions())
            job.task = asyncio.create_task(process(job))
            await job.task
        except Exception:
            log.exception("worker error")
        finally:
            running.pop(job.id, None)
            jobs.pop(job.id, None)
            queue.task_done()


@app.on_message(filters.command("start") & filters.private)
async def start(_, m: Message):
    await m.reply_text(
        "👋 Direct Download URL එකක් එවන්න, මම Telegram එකට upload කරන්නම්.\n"
        "උදා: https://example.com/file.zip")


@app.on_message(filters.private & filters.text & ~filters.command(["start"]))
async def on_url(client: Client, m: Message):
    match = URL_RE.search(m.text)
    if not match:
        return await m.reply_text("⚠️ වලංගු http/https URL එකක් එවන්න.")

    uid = m.from_user.id if m.from_user else m.chat.id
    if MAX_PER_USER and sum(1 for j in jobs.values() if j.user_id == uid) >= MAX_PER_USER:
        return await m.reply_text(
            f"⚠️ ඔබට එකවර files {MAX_PER_USER}ක් පමණක් queue කළ හැක. එකක් අවසන් වුණාම නැවත එවන්න.")

    job = Job(client, m, match.group(0), None)
    job.markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{job.id}")]])
    jobs[job.id] = job

    starts_now = not waiting and len(running) < MAX_CONCURRENT
    if not starts_now:
        waiting.append(job)
        job.last_text = queue_text(job)
        job.status = await m.reply_text(job.last_text, reply_markup=job.markup, quote=True)
    else:
        job.status = await m.reply_text("🔍 Link එක පරීක්ෂා කරනවා...",
                                        reply_markup=job.markup, quote=True)
    await queue.put(job)


@app.on_callback_query(filters.regex(r"^cancel:"))
async def on_cancel(_, q: CallbackQuery):
    job = jobs.get(q.data.split(":", 1)[1])
    if not job:
        return await q.answer("Task එක දැනටමත් අවසන්.", show_alert=True)
    if job in waiting:                       # තාම පෙළේ ඉන්නවා නම්
        job.cancelled = True
        waiting.remove(job)
        jobs.pop(job.id, None)
        await safe_edit(job.status, "🚫 Queue එකෙන් ඉවත් කළා.")
        asyncio.create_task(refresh_positions())
    elif job.task:                           # දැන් process වෙනවා නම්
        job.task.cancel()
    await q.answer("Cancelled")


async def main():
    await app.start()          # Telegram එකට connect වෙනවා (මේක නැතුව bot එක වැඩ කරන්නේ නැහැ)
    me = await app.get_me()
    for _ in range(MAX_CONCURRENT):
        asyncio.create_task(worker())
    log.info("Bot started as @%s. Workers: %d", me.username, MAX_CONCURRENT)
    await idle()
    await app.stop()


if __name__ == "__main__":
    app.run(main())
