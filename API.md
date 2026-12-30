# DeepSee API

Base URL: `https://<your-app>.faable.app` · Auth: `Authorization: Bearer <JWT>`
(except `/health`, `/players/search`, `/clans/leaderboard`, `/online/count`,
`/admin/backup` which uses `X-Admin-Token`).

## Auth & accounts
- `POST /auth/guest` `{install_id}` → creates/loads a guest; returns `token`, `player` (fixed numeric `player_id`, unique `username` when registered).
- `POST /auth/register` (Bearer guest) `{username, password}` → converts the guest into a registered account, keeping all progress. 409 if username taken.
- `POST /auth/login` `{username, password}` → `token`, `player`.
- `GET /me` → own profile + totals. `GET /players/{player_id}` → public profile. `GET /players/search?q=` → find players.

## Scores (server-validated, idempotent)
- `POST /scores` `{round_uuid, mode, level, score, accuracy, correct, wrong, missed, answer_seconds, played_at?}`
  - `round_uuid` is unique: resending the same round returns `duplicate: true` and never double-counts (offline-sync safe).
  - Server rejects implausible rounds (score/accuracy/counts inconsistent with the level's image count, future timestamps).
  - XP, levels, titles, period boards, achievements and the global challenge counter are all updated **by the server**.

## Leaderboards
- `GET /leaderboards/{today|week|month|year}` → top 100 `entries`, `participants`, `period_key`, and `me`: `{rank, score, gap_to_above, rank_delta}` (delta vs the previous equivalent period; positive = climbed). Ranks beyond 100 are still returned in `me`.
- `GET /rivals` → the players ranked immediately above/below you (month).
- `GET /leaderboards/friends/{period}` → ranking among you + friends.

## History & champions
- `GET /history/best` → all-time top 100. `GET /history/records` → per-mode best score/level. `GET /history/champions` → finalized month/year champions (materialized lazily, idempotently). `GET /seasons/current`, `GET /seasons/archive`, `GET /tournaments` (daily/weekly winners of finished periods).

## Progression
- `GET /me/achievements` → catalogue with `unlocked` flags and rarity; unlocks are evaluated and XP granted by the server exactly once.
- `POST /rewards/claim` `{kind: daily|quest_rounds_week|challenge_today}` → idempotent per period; duplicate claims return `duplicate: true`. `GET /me/rewards` → reward log.

## Social
- `POST /friends/{player_id}`, `DELETE /friends/{player_id}`, `GET /friends`.
- `POST /clans` `{name}` (creator auto-joins), `POST /clans/join` `{code}`, `POST /clans/leave`, `GET /clans/leaderboard`.

## Global challenge & presence
- `GET /challenges/today` → shared target, global progress, your rounds today, seed. `GET /challenges/history`.
- `GET /online/count` → players active in the last 15 min + total players.

## Admin
- `GET /admin/backup` (`X-Admin-Token`) → full JSON dump of every table.

Errors: `401` bad/expired token, `404` unknown player/period, `409` username/clan conflicts, `422` invalid or implausible round, `429` rate limit (120 req/min/IP in-app, plus Faable edge limits).
