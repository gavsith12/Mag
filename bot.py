import os
import re
import time
import uuid
import shutil
import asyncio
import logging
from urllib.parse import urlparse, unquote

import aiohttp
from pyrogram import Client, filters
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
URL_RE = re.compile(r"https?://\S+", re.I)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
app = Client("uploader", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN,
             workdir=DOWNLOAD_DIR, max_concurrent_transmissions=4)

tasks: dict[str, asyncio.Task] = {}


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

            await status.edit_text(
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


async def process(client: Client, message: Message, url: str, task_id: str):
    folder = os.path.join(DOWNLOAD_DIR, task_id)
    os.makedirs(folder, exist_ok=True)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{task_id}")]])
    status = await message.reply_text("🔍 Link එක පරීක්ෂා කරනවා...", reply_markup=markup, quote=True)
    try:
        path, name = await fetch_and_save(url, folder, status, markup)

        # ---- 3. Telegram Upload + progress ----
        size = os.path.getsize(path)
        await status.edit_text(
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
        await status.edit_text(f"✅ Upload සම්පූර්ණයි!\n📄 {name}")
    except asyncio.CancelledError:
        await status.edit_text("🚫 Cancel කළා.")
    except BotError as e:
        await status.edit_text(f"❌ {e}")
    except aiohttp.ClientError as e:
        await status.edit_text(f"❌ Network error: {e}")
    except Exception as e:
        log.exception("task failed")
        await status.edit_text(f"❌ Error: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)   # storage නිදහස් කරනවා
        tasks.pop(task_id, None)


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
    task_id = uuid.uuid4().hex[:10]
    tasks[task_id] = asyncio.create_task(process(client, m, match.group(0), task_id))


@app.on_callback_query(filters.regex(r"^cancel:"))
async def on_cancel(_, q: CallbackQuery):
    t = tasks.get(q.data.split(":", 1)[1])
    if t:
        t.cancel()
        await q.answer("Cancelling...")
    else:
        await q.answer("Task එක දැනටමත් අවසන්.", show_alert=True)


if __name__ == "__main__":
    log.info("Bot starting...")
    app.run()
