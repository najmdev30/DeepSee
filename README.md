# DeepSee Global Server

FastAPI backend for DeepSee: accounts, guest play, global leaderboards
(today / week / month / year), historical records & champions, server-side
XP / achievements / rewards, friends, clans, seasons, tournaments and global
daily challenges. Scores are validated on the server; the client can never
set its own rank, XP or rewards.

## Honest platform limits (Faable Free)

Faable Free has **no managed database** and the app filesystem is
**ephemeral** (wiped on deploy/restart). Therefore:

- SQLite is used **only for local development/tests**. In production you
  MUST set `DATABASE_URL` to a persistent database. The cheapest working
  option is a free external PostgreSQL (e.g. Neon free tier), or Faable's
  managed database after upgrading to a paid plan (`FAABLE_DATABASE_URL`
  is also accepted and takes precedence).
- The app sleeps when idle on Free and wakes on the next request (a few
  seconds). No background timers run while asleep, so periods, champions
  and seasons are computed **lazily** on request — no cron is required.
- Backups on Free are manual: `GET /admin/backup` returns a full JSON dump
  (guard it with `ADMIN_TOKEN`). Managed daily backups exist only with a
  paid managed database.

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env   # optional locally; SQLite fallback needs nothing
python -m pytest tests/ -q
uvicorn main:app --host 0.0.0.0 --port 8000
```

Health check: `GET /health` → `{"ok": true, ...}`

## Deploy on Faable (Free)

1. Create a free database and copy its connection string, e.g. Neon:
   sign up → create project → connection string
   `postgresql://user:pass@host/db?sslmode=require`.
2. Push this folder to a GitHub repository (or upload it in Faable).
3. In Faable: **New App → Python/FastAPI** (the managed buildpack detects
   `requirements.txt` + `main.py` and starts uvicorn on `$PORT`).
4. In the app's **Secrets / Environment** set:
   - `DATABASE_URL` = your PostgreSQL connection string
   - `JWT_SECRET` = a long random string (server-only, never in the app)
   - `ADMIN_TOKEN` = a long random string (protects `/admin/backup`)
   - optional `GLOBAL_DAILY_TARGET` (default 1000)
5. Deploy. Visit `https://<your-app>.faable.app/health`.
6. Put that base URL into the Flutter app (see below).

## Connect the Android app

In `lib/core/online.dart` set:

```dart
const onlineBaseUrl = 'https://<your-app>.faable.app';
```

then rebuild the APK. The app plays fully offline; rounds are queued
locally and synced (deduplicated by `round_uuid`) when online.

## API

See [API.md](API.md). Interactive docs (local dev): `/docs`.

## Backup

```bash
curl -H "X-Admin-Token: $ADMIN_TOKEN" https://<app>.faable.app/admin/backup > backup.json
```

Run this regularly on Free (no managed backups). Restoring = re-insert the
JSON rows into a fresh database (tables mirror the JSON keys).
