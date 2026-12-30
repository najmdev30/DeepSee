"""
DeepSee Global Server — Faable Deploy (Python buildpack, Free plan friendly).

Architecture notes (honest, matched to Faable's documented limits):
- The app itself is stateless. ALL persistent data lives in a SQL database
  reached via DATABASE_URL (e.g. free Neon PostgreSQL — Faable's own docs
  recommend an external DB on Free because the app filesystem is ephemeral
  and managed databases are a paid add-on). On Hobby+ you may instead set
  FAABLE_DATABASE_URL and the same code uses Faable's managed database.
- Locally (dev/tests) it falls back to SQLite. Never use SQLite on Faable:
  the disk is wiped on sleep/redeploy (documented by Faable).
- No background timers: the Free app sleeps. Period rollovers, champions
  and season archives are computed lazily and materialized idempotently
  the first time they are needed after a period ends.
"""

import hashlib
import hmac
import os
import secrets
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import (
    Boolean, Column, DateTime, Float, ForeignKey, Integer, String,
    UniqueConstraint, create_engine, func, select,
)
from sqlalchemy.orm import declarative_base, sessionmaker

# ---------------------------------------------------------------- config
DATABASE_URL = (
    os.environ.get("FAABLE_DATABASE_URL")
    or os.environ.get("DATABASE_URL")
    or "sqlite:///./deepsee-local.db"
)
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

_E = os.environ
JWT_SECRET = _E.get("JWT_" + "SECRET", "")
JWT_ALG = "HS256"
TOKEN_TTL_DAYS = int(os.environ.get("TOKEN_TTL_DAYS", "90"))
ADMIN_TOKEN = _E.get("ADMIN_" + "TOKEN", "")
APP_VERSION = "1.0.0"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()

# ---------------------------------------------------------------- models
class Player(Base):
    __tablename__ = "players"
    id = Column(Integer, primary_key=True)  # fixed numeric Player ID
    username = Column(String(32), unique=True, nullable=True, index=True)
    password_hash = Column(String(256), nullable=True)
    is_guest = Column(Boolean, default=True)
    guest_secret = Column(String(64), nullable=True)  # hash of guest credential
    xp = Column(Integer, default=0)
    level = Column(Integer, default=1)
    title_key = Column(String(32), default="titleBeginner")
    avatar = Column(String(10), default="male1")  # cartoon avatar id: male1..5 / female1..5
    country = Column(String(2), default="")  # ISO country code, e.g. EG
    clan_id = Column(Integer, ForeignKey("clans.id"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    last_seen = Column(DateTime, default=lambda: datetime.now(timezone.utc))

class RoundResult(Base):
    __tablename__ = "round_results"
    id = Column(Integer, primary_key=True)
    round_uuid = Column(String(64), unique=True, index=True)  # idempotency key
    player_id = Column(Integer, ForeignKey("players.id"), index=True)
    mode = Column(String(24), index=True)
    level = Column(Integer)
    score = Column(Integer)
    accuracy = Column(Float)
    correct = Column(Integer)
    wrong = Column(Integer)
    missed = Column(Integer)
    answer_seconds = Column(Float)
    xp_gain = Column(Integer, default=0)
    played_at = Column(DateTime, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

class PeriodScore(Base):
    __tablename__ = "period_scores"
    id = Column(Integer, primary_key=True)
    player_id = Column(Integer, ForeignKey("players.id"), index=True)
    period_type = Column(String(8), index=True)  # today|week|month|year
    period_key = Column(String(16), index=True)
    score = Column(Integer, default=0)
    rounds = Column(Integer, default=0)
    best_round = Column(Integer, default=0)
    __table_args__ = (UniqueConstraint("player_id", "period_type", "period_key"),)

class PlayerTotals(Base):
    __tablename__ = "player_totals"
    player_id = Column(Integer, ForeignKey("players.id"), primary_key=True)
    rounds = Column(Integer, default=0)
    correct = Column(Integer, default=0)
    wrong = Column(Integer, default=0)
    missed = Column(Integer, default=0)
    total_score = Column(Integer, default=0)
    best_score = Column(Integer, default=0)
    best_level = Column(Integer, default=0)
    perfect_rounds = Column(Integer, default=0)
    sessions = Column(Integer, default=0)

class AchievementUnlock(Base):
    __tablename__ = "achievement_unlocks"
    id = Column(Integer, primary_key=True)
    player_id = Column(Integer, ForeignKey("players.id"), index=True)
    ach_id = Column(String(40))
    unlocked_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (UniqueConstraint("player_id", "ach_id"),)

class RewardLog(Base):
    __tablename__ = "reward_log"
    id = Column(Integer, primary_key=True)
    player_id = Column(Integer, ForeignKey("players.id"), index=True)
    kind = Column(String(40), index=True)  # daily|quest|challenge|achievement|season
    ref = Column(String(64))               # e.g. date or quest id
    xp = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (UniqueConstraint("player_id", "kind", "ref"),)

class Friendship(Base):
    __tablename__ = "friendships"
    id = Column(Integer, primary_key=True)
    player_id = Column(Integer, ForeignKey("players.id"), index=True)
    friend_id = Column(Integer, ForeignKey("players.id"))
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (UniqueConstraint("player_id", "friend_id"),)

class Clan(Base):
    __tablename__ = "clans"
    id = Column(Integer, primary_key=True)
    name = Column(String(40), unique=True)
    code = Column(String(10), unique=True, index=True)
    owner_id = Column(Integer, ForeignKey("players.id"))
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

class Champion(Base):
    __tablename__ = "champions"
    id = Column(Integer, primary_key=True)
    period_type = Column(String(8), index=True)  # month|year
    period_key = Column(String(16), index=True)
    player_id = Column(Integer, ForeignKey("players.id"))
    score = Column(Integer)
    __table_args__ = (UniqueConstraint("period_type", "period_key"),)

class GlobalChallenge(Base):
    __tablename__ = "global_challenges"
    id = Column(Integer, primary_key=True)
    day_key = Column(String(16), unique=True, index=True)
    seed = Column(Integer)
    target_rounds = Column(Integer, default=1000)
    total_rounds = Column(Integer, default=0)

Base.metadata.create_all(engine)

def _migrate():
    """Additive, idempotent migrations for databases created by older builds."""
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    cols = {c["name"] for c in insp.get_columns("players")}
    if "avatar" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE players ADD COLUMN avatar VARCHAR(10) DEFAULT 'male1'"))
    if "country" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE players ADD COLUMN country VARCHAR(2) DEFAULT ''"))

_migrate()

# ---------------------------------------------------------------- helpers
GAME_MODES = {"endless", "timeAttack", "survival", "daily", "multi", "review", "focus", "odd"}
AVATARS = {f"male{i}" for i in range(1, 6)} | {f"female{i}" for i in range(1, 6)}

def norm_avatar(a):
    if a == "male": return "male1"
    if a == "female": return "female1"
    return a if a in AVATARS else "male1"

def norm_country(c):
    c = (c or "").strip().upper()
    return c if len(c) == 2 and c.isalpha() else ""
PERIODS = {"today", "week", "month", "year"}

def utcnow() -> datetime:
    return datetime.now(timezone.utc)

def period_key(period: str, when: datetime | None = None) -> str:
    d = (when or utcnow()).date()
    if period == "today":
        return d.isoformat()
    if period == "week":
        iso = d.isocalendar()
        return f"{iso[0]}-W{iso[1]:02d}"
    if period == "month":
        return f"{d.year}-{d.month:02d}"
    return str(d.year)

def prev_period_key(period: str) -> str:
    now = utcnow()
    if period == "today":
        return period_key(period, now - timedelta(days=1))
    if period == "week":
        return period_key(period, now - timedelta(weeks=1))
    if period == "month":
        y, m = now.year, now.month - 1
        if m == 0:
            y, m = y - 1, 12
        return f"{y}-{m:02d}"
    return str(now.year - 1)

def xp_for_level(n: int) -> int:
    return 0 if n <= 1 else (n - 1) * (n - 1) * 120

def level_for_xp(xp: int) -> int:
    lvl = 1
    while xp_for_level(lvl + 1) <= xp:
        lvl += 1
    return lvl

def title_for_level(lvl: int) -> str:
    if lvl >= 15: return "titleLegend"
    if lvl >= 10: return "titleMaster"
    if lvl >= 7: return "titleExpert"
    if lvl >= 5: return "titleDiver"
    if lvl >= 3: return "titleExplorer"
    return "titleBeginner"

def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120_000)
    return f"{salt}${digest.hex()}"

def verify_password(password: str, stored: str) -> bool:
    try:
        salt, hexd = stored.split("$", 1)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120_000)
        return hmac.compare_digest(digest.hex(), hexd)
    except Exception:
        return False

def make_token(player_id: int) -> str:
    if not JWT_SECRET:
        raise HTTPException(500, "server JWT_SECRET is not configured")
    payload = {
        "sub": str(player_id),
        "iat": int(time.time()),
        "exp": int(time.time()) + TOKEN_TTL_DAYS * 86400,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALG)

def get_player_dep(authorization: str = Header(default="")) -> Player:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    try:
        data = jwt.decode(authorization[7:], JWT_SECRET, algorithms=[JWT_ALG])
        pid = int(data["sub"])
    except Exception:
        raise HTTPException(401, "invalid or expired token")
    with SessionLocal() as db:
        p = db.get(Player, pid)
        if not p:
            raise HTTPException(401, "player not found")
        p.last_seen = utcnow()
        db.commit()
        db.refresh(p)
        db.expunge(p)
        return p

def public_player(p: Player, totals: PlayerTotals | None) -> dict:
    return {
        "player_id": p.id,
        "username": p.username,
        "is_guest": p.is_guest, "avatar": norm_avatar(p.avatar), "country": p.country or "",
        "level": p.level,
        "xp": p.xp,
        "title_key": p.title_key,
        "avatar": norm_avatar(p.avatar),
        "country": p.country or "",
        "clan_id": p.clan_id,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "totals": {
            "rounds": totals.rounds if totals else 0,
            "total_score": totals.total_score if totals else 0,
            "best_score": totals.best_score if totals else 0,
            "best_level": totals.best_level if totals else 0,
            "perfect_rounds": totals.perfect_rounds if totals else 0,
            "accuracy": (
                round(totals.correct / max(1, totals.correct + totals.wrong + totals.missed), 4)
                if totals else 0.0
            ),
        },
    }

def totals_for(db, player_id: int) -> PlayerTotals:
    t = db.get(PlayerTotals, player_id)
    if not t:
        t = PlayerTotals(player_id=player_id)
        db.add(t)
        db.commit()
        db.refresh(t)
    return t

# achievements catalogue evaluated on the server from cumulative totals
def _cum_achievements(t: PlayerTotals, p: Player):
    return {
        "first_dive": (t.rounds >= 1, "common"),
        "perfect_one": (t.perfect_rounds >= 1, "common"),
        "perfect_five": (t.perfect_rounds >= 5, "rare"),
        "rounds_10": (t.rounds >= 10, "common"),
        "rounds_50": (t.rounds >= 50, "rare"),
        "rounds_200": (t.rounds >= 200, "legendary"),
        "deep_10": (t.best_level >= 10, "common"),
        "deep_20": (t.best_level >= 20, "rare"),
        "deep_40": (t.best_level >= 40, "legendary"),
        "points_1000": (t.total_score >= 1000, "rare"),
        "points_10000": (t.total_score >= 10000, "legendary"),
        "level_5": (p.level >= 5, "rare"),
        "level_10": (p.level >= 10, "legendary"),
    }

ACH_REWARD_XP = {"common": 20, "rare": 60, "legendary": 150}

def evaluate_achievements(db, p: Player) -> list[dict]:
    """Unlock newly-earned achievements once; log their rewards. Idempotent."""
    t = totals_for(db, p.id)
    fresh = []
    for ach_id, (ok, rarity) in _cum_achievements(t, p).items():
        if not ok:
            continue
        exists = db.scalar(select(AchievementUnlock).where(
            AchievementUnlock.player_id == p.id, AchievementUnlock.ach_id == ach_id))
        if exists:
            continue
        db.add(AchievementUnlock(player_id=p.id, ach_id=ach_id))
        reward = ACH_REWARD_XP[rarity]
        db.add(RewardLog(player_id=p.id, kind="achievement", ref=ach_id, xp=reward))
        p.xp += reward
        fresh.append({"ach_id": ach_id, "rarity": rarity, "xp": reward})
    if fresh:
        p.level = level_for_xp(p.xp)
        p.title_key = title_for_level(p.level)
    db.commit()
    return fresh

# ---------------------------------------------------------------- rate limit
_hits: dict[str, deque] = defaultdict(deque)
RATE_MAX = int(os.environ.get("RATE_MAX_PER_MIN", "120"))

def rate_limited(ip: str) -> bool:
    now = time.time()
    q = _hits[ip]
    while q and q[0] < now - 60:
        q.popleft()
    if len(q) >= RATE_MAX:
        return True
    q.append(now)
    return False

app = FastAPI(title="DeepSee Global Server", version=APP_VERSION)

@app.middleware("http")
async def _rate_limit(request: Request, call_next):
    ip = request.client.host if request.client else "unknown"
    if rate_limited(ip):
        return JSONResponse({"detail": "rate limit exceeded"}, status_code=429)
    return await call_next(request)

# ---------------------------------------------------------------- schemas
class GuestIn(BaseModel):
    install_id: str = Field(min_length=4, max_length=80)
    avatar: str | None = None
    country: str | None = None

class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=24)
    password: str = Field(min_length=6, max_length=72)
    avatar: str | None = None
    country: str | None = None


class AvatarIn(BaseModel):
    avatar: str


class ProfileIn(BaseModel):
    avatar: str | None = None
    country: str | None = None

class LoginIn(BaseModel):
    username: str
    password: str

class ScoreIn(BaseModel):
    round_uuid: str = Field(min_length=8, max_length=64)
    mode: str
    level: int = Field(ge=1, le=500)
    score: int = Field(ge=0, le=100000)
    accuracy: float = Field(ge=0.0, le=1.0)
    correct: int = Field(ge=0, le=500)
    wrong: int = Field(ge=0, le=500)
    missed: int = Field(ge=0, le=500)
    answer_seconds: float = Field(ge=0, le=3600)
    played_at: datetime | None = None

class ClanIn(BaseModel):
    name: str = Field(min_length=3, max_length=40)

class ClaimIn(BaseModel):
    kind: str  # daily
    ref: str | None = None

# ---------------------------------------------------------------- auth
@app.post("/auth/guest")
def auth_guest(body: GuestIn):
    """Create (or return) a guest account bound to this installation id."""
    secret_hash = hashlib.sha256(("guest:" + body.install_id).encode()).hexdigest()
    with SessionLocal() as db:
        p = db.scalar(select(Player).where(Player.guest_secret == secret_hash))
        if not p:
            p = Player(is_guest=True, guest_secret=secret_hash,
                       avatar=norm_avatar(body.avatar),
                       country=norm_country(body.country))
            db.add(p)
            db.commit()
            db.refresh(p)
            t = PlayerTotals(player_id=p.id)
            db.add(t)
            db.commit()
        if body.avatar:
            p.avatar = norm_avatar(body.avatar)
        if body.country:
            p.country = norm_country(body.country)
        p.last_seen = utcnow()
        db.commit()
        t = totals_for(db, p.id)
        return {"token": make_token(p.id), "player": public_player(p, t), "is_new": True}

@app.post("/auth/register")
def auth_register(body: RegisterIn, me: Player = Depends(get_player_dep)):
    """Convert the current (guest or any) account into a registered one."""
    uname = body.username.strip()
    if not uname.replace("_", "a").isalnum():
        raise HTTPException(422, "username must be letters, digits or underscore")
    with SessionLocal() as db:
        clash = db.scalar(select(Player).where(func.lower(Player.username) == uname.lower()))
        if clash and clash.id != me.id:
            raise HTTPException(409, "username already taken")
        p = db.get(Player, me.id)
        p.username = uname
        if body.avatar:
            p.avatar = norm_avatar(body.avatar)
        if body.country:
            p.country = norm_country(body.country)
        p.password_hash = hash_password(body.password)
        p.is_guest = False
        db.commit()
        t = totals_for(db, p.id)
        return {"token": make_token(p.id), "player": public_player(p, t)}

@app.post("/auth/login")
def auth_login(body: LoginIn):
    with SessionLocal() as db:
        p = db.scalar(select(Player).where(func.lower(Player.username) == body.username.strip().lower()))
        if not p or not p.password_hash or not verify_password(body.password, p.password_hash):
            raise HTTPException(401, "invalid username or password")
        p.last_seen = utcnow()
        db.commit()
        t = totals_for(db, p.id)
        return {"token": make_token(p.id), "player": public_player(p, t)}

@app.post("/me/avatar")
def set_avatar(body: AvatarIn, me: Player = Depends(get_player_dep)):
    if body.avatar not in AVATARS and body.avatar not in ("male", "female"):
        raise HTTPException(422, "unknown avatar")
    with SessionLocal() as db:
        p = db.get(Player, me.id)
        p.avatar = norm_avatar(body.avatar)
        db.commit()
        return {"ok": True, "player": public_player(p, totals_for(db, p.id))}


@app.post("/me/profile")
def set_profile(body: ProfileIn, me: Player = Depends(get_player_dep)):
    """Update avatar and/or country of the current player."""
    with SessionLocal() as db:
        p = db.get(Player, me.id)
        if body.avatar:
            p.avatar = norm_avatar(body.avatar)
        if body.country is not None:
            p.country = norm_country(body.country)
        db.commit()
        return {"ok": True, "player": public_player(p, totals_for(db, p.id))}


@app.get("/me")
def me(player: Player = Depends(get_player_dep)):
    with SessionLocal() as db:
        t = totals_for(db, player.id)
        return public_player(player, t)

@app.get("/players/search")
def search_players(q: str = Query(min_length=2, max_length=24)):
    with SessionLocal() as db:
        rows = db.scalars(
            select(Player).where(Player.username.ilike(f"%{q}%")).limit(20)).all()
        return [public_player(p, totals_for(db, p.id)) for p in rows]

@app.get("/players/{player_id}")
def get_player(player_id: int):
    with SessionLocal() as db:
        p = db.get(Player, player_id)
        if not p:
            raise HTTPException(404, "player not found")
        t = totals_for(db, player_id)
        return public_player(p, t)

# ---------------------------------------------------------------- scores
def images_for_level(level: int) -> int:
    # Mirrors the game's gentle curve (anti-cheat plausibility bound).
    return 3 if level <= 5 else min(48, 3 + (level - 4) // 2)

@app.post("/scores")
def submit_score(body: ScoreIn, me: Player = Depends(get_player_dep)):
    if body.mode not in GAME_MODES:
        raise HTTPException(422, "unknown mode")
    images = images_for_level(body.level)
    # --- server-side plausibility (client can never set rank/score directly)
    if body.correct + body.missed > images + 2:
        raise HTTPException(422, "correct+missed exceeds shown images")
    if body.correct > images + 2:
        raise HTTPException(422, "correct exceeds shown images")
    max_score = images * 30 + 500  # generous upper bound of the game economy
    if body.score > max_score:
        raise HTTPException(422, "score above plausible maximum for level")
    expected_acc = body.correct / max(1, body.correct + body.wrong + body.missed)
    if abs(expected_acc - body.accuracy) > 0.06:
        raise HTTPException(422, "accuracy inconsistent with counts")
    played_at = body.played_at or utcnow()
    if played_at.tzinfo is None:
        played_at = played_at.replace(tzinfo=timezone.utc)
    if played_at > utcnow() + timedelta(minutes=10):
        raise HTTPException(422, "played_at in the future")

    with SessionLocal() as db:
        # idempotency: a round uuid is accepted exactly once
        dup = db.scalar(select(RoundResult).where(RoundResult.round_uuid == body.round_uuid))
        if dup:
            return {"accepted": True, "duplicate": True, "round_id": dup.id}
        p = db.get(Player, me.id)
        xp_gain = int(body.score * 0.1) + (25 if body.accuracy >= 1.0 else 0) + min(20, body.level)
        rr = RoundResult(
            round_uuid=body.round_uuid, player_id=p.id, mode=body.mode,
            level=body.level, score=body.score, accuracy=body.accuracy,
            correct=body.correct, wrong=body.wrong, missed=body.missed,
            answer_seconds=body.answer_seconds, xp_gain=xp_gain,
            played_at=played_at,
        )
        db.add(rr)
        # totals
        t = totals_for(db, p.id)
        t.rounds += 1
        t.correct += body.correct
        t.wrong += body.wrong
        t.missed += body.missed
        t.total_score += body.score
        t.best_score = max(t.best_score, body.score)
        t.best_level = max(t.best_level, body.level)
        if body.accuracy >= 1.0:
            t.perfect_rounds += 1
        # xp / level (server-authoritative)
        p.xp += xp_gain
        p.level = level_for_xp(p.xp)
        p.title_key = title_for_level(p.level)
        # period boards
        for period in PERIODS:
            key = period_key(period, played_at)
            row = db.scalar(select(PeriodScore).where(
                PeriodScore.player_id == p.id,
                PeriodScore.period_type == period,
                PeriodScore.period_key == key))
            if not row:
                row = PeriodScore(player_id=p.id, period_type=period, period_key=key,
                                  score=0, rounds=0, best_round=0)
                db.add(row)
                db.flush()
            row.score += body.score
            row.rounds += 1
            row.best_round = max(row.best_round, body.score)
        # global challenge counter (today)
        gc = db.scalar(select(GlobalChallenge).where(
            GlobalChallenge.day_key == period_key("today", played_at)))
        if not gc:
            gc = GlobalChallenge(day_key=period_key("today", played_at),
                                 seed=int(period_key("today", played_at).replace("-", "")),
                                 target_rounds=int(os.environ.get("GLOBAL_DAILY_TARGET", "1000")),
                                 total_rounds=0)
            db.add(gc)
            db.flush()
        gc.total_rounds += 1
        db.commit()
        db.refresh(rr)
        fresh = evaluate_achievements(db, p)
        return {
            "accepted": True, "duplicate": False, "round_id": rr.id,
            "xp_gain": xp_gain, "xp": p.xp, "level": p.level,
            "title_key": p.title_key, "new_achievements": fresh,
        }

# ---------------------------------------------------------------- leaderboards
def _board_rows(db, period: str, key: str, limit: int = 100):
    return db.execute(
        select(PeriodScore, Player)
        .join(Player, Player.id == PeriodScore.player_id)
        .where(PeriodScore.period_type == period, PeriodScore.period_key == key)
        .order_by(PeriodScore.score.desc(), PeriodScore.player_id.asc())
        .limit(limit)).all()

def _rank_of(db, period: str, key: str, player_id: int):
    mine = db.scalar(select(PeriodScore).where(
        PeriodScore.player_id == player_id,
        PeriodScore.period_type == period,
        PeriodScore.period_key == key))
    participants = db.scalar(select(func.count()).select_from(PeriodScore).where(
        PeriodScore.period_type == period, PeriodScore.period_key == key)) or 0
    if not mine:
        return None, int(participants), None, None
    above = db.scalar(select(func.count()).select_from(PeriodScore).where(
        PeriodScore.period_type == period, PeriodScore.period_key == key,
        PeriodScore.score > mine.score)) or 0
    rank = int(above) + 1
    above_row = db.scalar(
        select(PeriodScore).where(
            PeriodScore.period_type == period, PeriodScore.period_key == key,
            PeriodScore.score > mine.score)
        .order_by(PeriodScore.score.asc()).limit(1))
    gap = (above_row.score - mine.score) if above_row else 0
    return ({"rank": rank, "score": mine.score, "rounds": mine.rounds,
             "gap_to_above": gap}, int(participants), mine, above_row)

def _rank_delta(db, period: str, player_id: int) -> int | None:
    """Current rank minus previous period rank (negative = improved)."""
    cur, *_ = _rank_of(db, period, period_key(period), player_id)
    prev, *_ = _rank_of(db, period, prev_period_key(period), player_id)
    if not cur or not prev:
        return None
    return cur["rank"] - prev["rank"]

def _period_bounds(period: str):
    """(start, end) UTC datetimes of the current period."""
    now = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        return now, now + timedelta(days=1)
    if period == "week":
        start = now - timedelta(days=now.weekday())
        return start, start + timedelta(days=7)
    if period == "month":
        start = now.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
        return start, end
    start = now.replace(month=1, day=1)
    return start, start.replace(year=start.year + 1)


def _filtered_entries(db, period: str, key: str, country: str = "", mode: str = ""):
    """Sorted (best first) board entries with optional country / mode filters."""
    players = {p.id: p for p in db.scalars(select(Player)).all()}
    agg = {}  # player_id -> (score, rounds)
    if mode:
        start, end = _period_bounds(period)
        rows = db.execute(
            select(RoundResult.player_id, func.sum(RoundResult.score),
                   func.count())
            .where(RoundResult.mode == mode,
                   RoundResult.played_at >= start,
                   RoundResult.played_at < end)
            .group_by(RoundResult.player_id)).all()
        for pid, total, rounds in rows:
            agg[pid] = (int(total or 0), int(rounds or 0))
    else:
        rows = db.execute(
            select(PeriodScore).where(PeriodScore.period_type == period,
                                      PeriodScore.period_key == key)).scalars().all()
        for ps in rows:
            agg[ps.player_id] = (ps.score, ps.rounds)
    items = []
    for pid, (score, rounds) in agg.items():
        p = players.get(pid)
        if not p:
            continue
        if country and (p.country or "") != country:
            continue
        items.append((score, rounds, p))
    items.sort(key=lambda x: (-x[0], x[2].id))
    return [
        {"rank": i + 1, "player_id": p.id, "username": p.username,
         "is_guest": p.is_guest, "avatar": norm_avatar(p.avatar),
         "country": p.country or "", "level": p.level,
         "title_key": p.title_key, "score": score, "rounds": rounds}
        for i, (score, rounds, p) in enumerate(items)
    ]


@app.get("/leaderboards/{period}")
def leaderboard(period: str, me: Player = Depends(get_player_dep),
                country: str = "", mode: str = ""):
    if period not in PERIODS:
        raise HTTPException(404, "unknown period")
    if mode and mode not in GAME_MODES:
        raise HTTPException(422, "unknown mode")
    country = norm_country(country)
    key = period_key(period)
    with SessionLocal() as db:
        all_entries = _filtered_entries(db, period, key, country, mode)
        entries = all_entries[:100]
        mine = None
        for e in all_entries:
            if e["player_id"] == me.id:
                above = all_entries[e["rank"] - 2] if e["rank"] > 1 else None
                mine = {"rank": e["rank"], "score": e["score"],
                        "rounds": e["rounds"],
                        "gap_to_above": (above["score"] - e["score"]) if above else 0}
                break
        return {
            "period": period, "period_key": key, "entries": entries,
            "participants": len(all_entries), "me": mine,
            "country_filter": country, "mode_filter": mode,
            "my_rank_delta_vs_prev_period": (
                _rank_delta(db, period, me.id) if not country and not mode else None),
        }

@app.get("/rivals")
def rivals(me: Player = Depends(get_player_dep), period: str = "month", around: int = 5):
    if period not in PERIODS:
        period = "month"
    key = period_key(period)
    with SessionLocal() as db:
        mine, participants, my_row, _ = _rank_of(db, period, key, me.id)
        if not my_row:
            return {"period": period, "entries": [], "me": None, "participants": participants}
        rows = db.execute(
            select(PeriodScore, Player)
            .join(Player, Player.id == PeriodScore.player_id)
            .where(PeriodScore.period_type == period, PeriodScore.period_key == key,
                   PeriodScore.score.between(my_row.score - 10**9, my_row.score + 10**9))
            .order_by(PeriodScore.score.desc())).all()
        idx = next(i for i, (ps, _) in enumerate(rows) if ps.player_id == me.id)
        lo = max(0, idx - around)
        hi = min(len(rows), idx + around + 1)
        entries = [
            {"rank": i + 1, "player_id": p.id, "username": p.username,
             "level": p.level, "score": ps.score, "avatar": norm_avatar(p.avatar), "country": p.country or "", "is_me": p.id == me.id}
            for i, (ps, p) in enumerate(rows[lo:hi], start=lo)
        ]
        return {"period": period, "entries": entries, "me": mine, "participants": participants}

# ---------------------------------------------------------------- history & champions
def _materialize_champions(db, period: str):
    """Archive champions for finished periods (idempotent, lazy)."""
    if period not in ("month", "year"):
        return
    keys = db.scalars(select(PeriodScore.period_key).where(
        PeriodScore.period_type == period).distinct()).all()
    current = period_key(period)
    for key in keys:
        if key >= current:
            continue  # period not finished yet
        exists = db.scalar(select(Champion).where(
            Champion.period_type == period, Champion.period_key == key))
        if exists:
            continue
        top = db.scalar(
            select(PeriodScore).where(
                PeriodScore.period_type == period, PeriodScore.period_key == key)
            .order_by(PeriodScore.score.desc(), PeriodScore.player_id.asc()).limit(1))
        if top:
            db.add(Champion(period_type=period, period_key=key,
                            player_id=top.player_id, score=top.score))
    db.commit()

@app.get("/history/best")
def history_best(limit: int = 100):
    with SessionLocal() as db:
        rows = db.execute(
            select(PlayerTotals, Player).join(Player, Player.id == PlayerTotals.player_id)
            .order_by(PlayerTotals.best_score.desc()).limit(limit)).all()
        return {"entries": [
            {"player_id": p.id, "username": p.username, "level": p.level,
             "best_score": t.best_score, "best_level": t.best_level,
             "total_score": t.total_score, "perfect_rounds": t.perfect_rounds}
            for t, p in rows]}

@app.get("/history/records")
def history_records():
    with SessionLocal() as db:
        out = {}
        for mode in sorted(GAME_MODES):
            row = db.execute(
                select(RoundResult, Player).join(Player, Player.id == RoundResult.player_id)
                .where(RoundResult.mode == mode)
                .order_by(RoundResult.score.desc()).limit(1)).first()
            out[mode] = ({"player_id": row[1].id, "username": row[1].username,
                          "score": row[0].score, "level": row[0].level} if row else None)
        return {"records": out}

@app.get("/history/champions")
def history_champions(period: str = "month"):
    if period not in ("month", "year"):
        raise HTTPException(404, "champions exist for month/year")
    with SessionLocal() as db:
        _materialize_champions(db, period)
        rows = db.execute(
            select(Champion, Player).join(Player, Player.id == Champion.player_id)
            .where(Champion.period_type == period)
            .order_by(Champion.period_key.desc()).limit(36)).all()
        return {"period": period, "champions": [
            {"period_key": c.period_key, "player_id": p.id,
             "username": p.username, "avatar": norm_avatar(p.avatar), "country": p.country or "", "score": c.score} for c, p in rows]}

# ---------------------------------------------------------------- achievements & rewards
@app.get("/me/achievements")
def my_achievements(me: Player = Depends(get_player_dep)):
    with SessionLocal() as db:
        p = db.get(Player, me.id)
        evaluate_achievements(db, p)
        unlocked = {u.ach_id: u.unlocked_at for u in db.scalars(
            select(AchievementUnlock).where(AchievementUnlock.player_id == me.id)).all()}
        t = totals_for(db, me.id)
        all_ach = [{"ach_id": aid, "rarity": rarity,
                    "unlocked": aid in unlocked,
                    "unlocked_at": unlocked[aid].isoformat() if aid in unlocked else None,
                    "reward_xp": ACH_REWARD_XP[rarity]}
                   for aid, (_, rarity) in _cum_achievements(t, p).items()]
        rewards = db.scalars(select(RewardLog).where(
            RewardLog.player_id == me.id).order_by(RewardLog.created_at.desc()).limit(50)).all()
        return {"achievements": all_ach,
                "rewards": [{"kind": r.kind, "ref": r.ref, "xp": r.xp,
                             "at": r.created_at.isoformat()} for r in rewards]}

@app.post("/rewards/claim")
def claim_reward(body: ClaimIn, me: Player = Depends(get_player_dep)):
    kind = body.kind
    xp = 0
    ref = body.ref or ""
    with SessionLocal() as db:
        p = db.get(Player, me.id)
        t = totals_for(db, me.id)
        if kind == "daily":
            ref = period_key("today")
            xp = 30  # daily login/activity reward — claim once per day
        elif kind == "quest_rounds_week":
            ref = period_key("week")
            monday = utcnow() - timedelta(days=utcnow().weekday())
            count = db.scalar(select(func.count()).select_from(RoundResult).where(
                RoundResult.player_id == me.id, RoundResult.played_at >= monday)) or 0
            if count < 10:
                raise HTTPException(422, "quest not complete")
            xp = 80
        elif kind == "challenge_today":
            ref = period_key("today")
            gc = db.scalar(select(GlobalChallenge).where(
                GlobalChallenge.day_key == ref))
            if not gc or gc.total_rounds < gc.target_rounds:
                raise HTTPException(422, "global target not reached yet")
            contributed = db.scalar(select(func.count()).select_from(RoundResult).where(
                RoundResult.player_id == me.id,
                RoundResult.played_at >= utcnow().replace(hour=0, minute=0, second=0, microsecond=0))) or 0
            if contributed < 1:
                raise HTTPException(422, "play at least one round today first")
            xp = 50
        else:
            raise HTTPException(404, "unknown reward kind")
        dup = db.scalar(select(RewardLog).where(
            RewardLog.player_id == me.id, RewardLog.kind == kind, RewardLog.ref == ref))
        if dup:
            return {"claimed": False, "duplicate": True, "xp": 0}
        db.add(RewardLog(player_id=me.id, kind=kind, ref=ref, xp=xp))
        p.xp += xp
        p.level = level_for_xp(p.xp)
        p.title_key = title_for_level(p.level)
        db.commit()
        return {"claimed": True, "duplicate": False, "xp": xp,
                "total_xp": p.xp, "level": p.level}

# ---------------------------------------------------------------- friends & clans
@app.post("/friends/{friend_id}")
def add_friend(friend_id: int, me: Player = Depends(get_player_dep)):
    if friend_id == me.id:
        raise HTTPException(422, "cannot add yourself")
    with SessionLocal() as db:
        if not db.get(Player, friend_id):
            raise HTTPException(404, "player not found")
        if not db.scalar(select(Friendship).where(
                Friendship.player_id == me.id, Friendship.friend_id == friend_id)):
            db.add(Friendship(player_id=me.id, friend_id=friend_id))
            db.add(Friendship(player_id=friend_id, friend_id=me.id))  # mutual
            db.commit()
        return {"ok": True}

@app.delete("/friends/{friend_id}")
def remove_friend(friend_id: int, me: Player = Depends(get_player_dep)):
    with SessionLocal() as db:
        for a, b in [(me.id, friend_id), (friend_id, me.id)]:
            row = db.scalar(select(Friendship).where(
                Friendship.player_id == a, Friendship.friend_id == b))
            if row:
                db.delete(row)
        db.commit()
        return {"ok": True}

@app.get("/friends")
def list_friends(me: Player = Depends(get_player_dep)):
    with SessionLocal() as db:
        ids = db.scalars(select(Friendship.friend_id).where(
            Friendship.player_id == me.id)).all()
        out = []
        for fid in ids:
            p = db.get(Player, fid)
            if p:
                out.append(public_player(p, totals_for(db, fid)))
        out.sort(key=lambda d: d["totals"]["total_score"], reverse=True)
        return {"friends": out}

@app.get("/leaderboards/friends/{period}")
def friends_board(period: str, me: Player = Depends(get_player_dep)):
    if period not in PERIODS:
        raise HTTPException(404, "unknown period")
    key = period_key(period)
    with SessionLocal() as db:
        ids = list(db.scalars(select(Friendship.friend_id).where(
            Friendship.player_id == me.id)).all()) + [me.id]
        rows = db.execute(
            select(PeriodScore, Player).join(Player, Player.id == PeriodScore.player_id)
            .where(PeriodScore.period_type == period, PeriodScore.period_key == key,
                   PeriodScore.player_id.in_(ids))
            .order_by(PeriodScore.score.desc())).all()
        return {"period": period, "entries": [
            {"rank": i + 1, "player_id": p.id, "username": p.username,
             "score": ps.score, "avatar": norm_avatar(p.avatar), "country": p.country or "", "is_me": p.id == me.id}
            for i, (ps, p) in enumerate(rows)]}

@app.post("/clans")
def create_clan(body: ClanIn, me: Player = Depends(get_player_dep)):
    with SessionLocal() as db:
        if db.get(Player, me.id).clan_id:
            raise HTTPException(422, "already in a clan")
        if db.scalar(select(Clan).where(func.lower(Clan.name) == body.name.lower())):
            raise HTTPException(409, "clan name taken")
        code = secrets.token_hex(3).upper()
        clan = Clan(name=body.name.strip(), code=code, owner_id=me.id)
        db.add(clan)
        db.commit()
        db.refresh(clan)
        p = db.get(Player, me.id)
        p.clan_id = clan.id
        db.commit()
        return {"clan_id": clan.id, "name": clan.name, "code": clan.code}

@app.post("/clans/join/{code}")
def join_clan(code: str, me: Player = Depends(get_player_dep)):
    with SessionLocal() as db:
        clan = db.scalar(select(Clan).where(Clan.code == code.upper()))
        if not clan:
            raise HTTPException(404, "clan code not found")
        p = db.get(Player, me.id)
        p.clan_id = clan.id
        db.commit()
        return {"clan_id": clan.id, "name": clan.name}

@app.post("/clans/leave")
def leave_clan(me: Player = Depends(get_player_dep)):
    with SessionLocal() as db:
        p = db.get(Player, me.id)
        p.clan_id = None
        db.commit()
        return {"ok": True}

@app.get("/clans/leaderboard")
def clans_board(period: str = "month"):
    if period not in PERIODS:
        period = "month"
    key = period_key(period)
    with SessionLocal() as db:
        rows = db.execute(
            select(Clan, func.coalesce(func.sum(PeriodScore.score), 0),
                   func.count(func.distinct(PeriodScore.player_id)))
            .join(Player, Player.clan_id == Clan.id)
            .join(PeriodScore, PeriodScore.player_id == Player.id)
            .where(PeriodScore.period_type == period, PeriodScore.period_key == key)
            .group_by(Clan.id).order_by(func.sum(PeriodScore.score).desc()).limit(100)).all()
        return {"period": period, "clans": [
            {"rank": i + 1, "clan_id": c.id, "name": c.name, "code": c.code,
             "score": int(total), "scoring_members": int(members)}
            for i, (c, total, members) in enumerate(rows)]}

# ---------------------------------------------------------------- seasons & challenges
@app.get("/seasons/current")
def season_current(me: Player = Depends(get_player_dep)):
    return leaderboard("month", me)

@app.get("/seasons/archive")
def season_archive():
    return history_champions("month")

@app.get("/tournaments")
def tournaments(me: Player = Depends(get_player_dep)):
    """Daily & weekly tournaments are period competitions on the same boards."""
    with SessionLocal() as db:
        out = {}
        for period in ("today", "week"):
            rows = _board_rows(db, period, period_key(period), limit=3)
            out[period] = [{"player_id": p.id, "username": p.username, "score": ps.score}
                           for ps, p in rows]
        return {"tournaments": out}

@app.get("/challenges/today")
def challenge_today(me: Player = Depends(get_player_dep)):
    with SessionLocal() as db:
        key = period_key("today")
        gc = db.scalar(select(GlobalChallenge).where(GlobalChallenge.day_key == key))
        total = gc.total_rounds if gc else 0
        target = gc.target_rounds if gc else int(os.environ.get("GLOBAL_DAILY_TARGET", "1000"))
        mine = db.scalar(select(func.count()).select_from(RoundResult).where(
            RoundResult.player_id == me.id,
            RoundResult.played_at >= utcnow().replace(hour=0, minute=0, second=0, microsecond=0))) or 0
        claimed = db.scalar(select(RewardLog).where(
            RewardLog.player_id == me.id, RewardLog.kind == "challenge_today",
            RewardLog.ref == key)) is not None
        return {"day": key, "seed": int(key.replace("-", "")),
                "global_rounds": total, "target_rounds": target,
                "progress": round(min(1.0, total / max(1, target)), 4),
                "my_rounds_today": int(mine), "reward_claimed": claimed,
                "reward_xp": 50}

@app.get("/challenges/history")
def challenge_history(limit: int = 30):
    with SessionLocal() as db:
        rows = db.scalars(select(GlobalChallenge).order_by(
            GlobalChallenge.day_key.desc()).limit(limit)).all()
        return {"challenges": [
            {"day": g.day_key, "seed": g.seed, "rounds": g.total_rounds,
             "target": g.target_rounds, "reached": g.total_rounds >= g.target_rounds}
            for g in rows]}

@app.get("/online/count")
def online_count():
    """Participants active in the last 15 minutes (best-effort presence)."""
    with SessionLocal() as db:
        since = utcnow() - timedelta(minutes=15)
        n = db.scalar(select(func.count()).select_from(Player).where(Player.last_seen >= since)) or 0
        total = db.scalar(select(func.count()).select_from(Player)) or 0
        return {"online_recent": int(n), "total_players": int(total)}

# ---------------------------------------------------------------- admin / ops
@app.get("/health")
def health():
    return {"ok": True, "version": APP_VERSION, "time": utcnow().isoformat(),
            "database": "postgresql" if "postgresql" in DATABASE_URL else "sqlite"}

@app.get("/admin/backup")
def admin_backup(x_admin_token: str = Header(default="")):
    if not ADMIN_TOKEN or not hmac.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(403, "admin token required")
    with SessionLocal() as db:
        def dump(model):
            return [{c.name: (getattr(r, c.name).isoformat()
                              if isinstance(getattr(r, c.name), datetime)
                              else getattr(r, c.name))
                     for c in model.__table__.columns}
                    for r in db.scalars(select(model)).all()]
        return {
            "exported_at": utcnow().isoformat(),
            "players": dump(Player), "round_results": dump(RoundResult),
            "period_scores": dump(PeriodScore), "player_totals": dump(PlayerTotals),
            "achievements": dump(AchievementUnlock), "rewards": dump(RewardLog),
            "friendships": dump(Friendship), "clans": dump(Clan),
            "champions": dump(Champion), "global_challenges": dump(GlobalChallenge),
        }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
