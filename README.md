# MovieMania Telegram bot (Railway)
1. Push this folder to a GitHub repo -> Railway > New Project > Deploy from repo.
2. Variables: TG_BOT_TOKEN, TG_CHAT_ID, FIREBASE_DB_URL (+ optional SITE_URL, POLL_SECONDS).
3. Add a Volume mounted at /data (keeps the "already posted" list across redeploys).
4. Start command: `python bot.py` (Procfile does this). Make it a worker, no domain needed.
