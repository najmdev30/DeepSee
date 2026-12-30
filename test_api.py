import os, sys, uuid
os.environ.setdefault("JWT_SECRET", "test-secret-for-local-tests-123456")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fastapi.testclient import TestClient
import main

client = TestClient(main.app)

def guest():
    r = client.post("/auth/guest", json={"install_id": "install-" + uuid.uuid4().hex})
    assert r.status_code == 200, r.text
    return r.json()

def auth(token):
    return {"Authorization": f"Bearer {token}"}

def submit(token, **over):
    body = {
        "round_uuid": uuid.uuid4().hex, "mode": "endless", "level": 3,
        "score": 90, "accuracy": 1.0, "correct": 3, "wrong": 0, "missed": 0,
        "answer_seconds": 4.2,
    }
    body.update(over)
    r = client.post("/scores", json=body, headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()

def test_guest_register_login_flow():
    g = guest()
    token = g["token"]
    pid = g["player"]["player_id"]
    assert g["player"]["is_guest"] is True
    r = client.post("/auth/register", json={"username": f"hero_{pid}", "password": "secret1"}, headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.json()["player"]["username"] == f"hero_{pid}"
    r = client.post("/auth/login", json={"username": f"hero_{pid}", "password": "secret1"})
    assert r.status_code == 200
    r = client.post("/auth/login", json={"username": f"hero_{pid}", "password": "wrong"})
    assert r.status_code == 401

def test_score_idempotency_and_validation():
    g = guest()
    token = g["token"]
    body = {"round_uuid": uuid.uuid4().hex, "mode": "endless", "level": 3, "score": 90,
            "accuracy": 1.0, "correct": 3, "wrong": 0, "missed": 0, "answer_seconds": 3.0}
    r1 = client.post("/scores", json=body, headers=auth(token)); assert r1.status_code == 200
    r2 = client.post("/scores", json=body, headers=auth(token)); assert r2.status_code == 200
    assert r2.json()["duplicate"] is True
    bad = dict(body, round_uuid=uuid.uuid4().hex, score=99999)
    assert client.post("/scores", json=bad, headers=auth(token)).status_code == 422
    bad2 = dict(body, round_uuid=uuid.uuid4().hex, accuracy=0.1)
    assert client.post("/scores", json=bad2, headers=auth(token)).status_code == 422

def test_leaderboards_profile_friends_challenge():
    a, b = guest(), guest()
    submit(a["token"]); submit(a["token"], score=80)
    submit(b["token"], score=50)
    r = client.get("/leaderboards/today", headers=auth(a["token"]))
    assert r.status_code == 200
    data = r.json()
    assert data["participants"] >= 2
    assert data["entries"][0]["score"] >= data["entries"][-1]["score"]
    assert data["me"]["rank"] >= 1
    for period in ("week", "month", "year"):
        assert client.get(f"/leaderboards/{period}", headers=auth(a["token"])).status_code == 200
    # friend flow (b needs a username to be findable)
    client.post("/auth/register", json={"username": f"pal_{b['player']['player_id']}", "password": "secret1"}, headers=auth(b["token"]))
    found = client.get("/players/search", params={"q": "pal_"}).json()
    assert any(p["player_id"] == b["player"]["player_id"] for p in found)
    assert client.post(f"/friends/{b['player']['player_id']}", headers=auth(a["token"])).status_code == 200
    fb = client.get("/leaderboards/friends/month", headers=auth(a["token"])).json()
    assert len(fb["entries"]) == 2
    ch = client.get("/challenges/today", headers=auth(a["token"])).json()
    assert ch["global_rounds"] >= 1 and ch["my_rounds_today"] >= 1
    ach = client.get("/me/achievements", headers=auth(a["token"])).json()
    assert any(x["ach_id"] == "first_dive" and x["unlocked"] for x in ach["achievements"])
    claim = client.post("/rewards/claim", json={"kind": "daily"}, headers=auth(a["token"]))
    assert claim.status_code == 200 and claim.json()["claimed"] is True
    claim2 = client.post("/rewards/claim", json={"kind": "daily"}, headers=auth(a["token"]))
    assert claim2.json()["duplicate"] is True

def test_clan_flow():
    a = guest()
    r = client.post("/clans", json={"name": "Clan" + uuid.uuid4().hex[:8]}, headers=auth(a["token"]))
    assert r.status_code == 200, r.text
    board = client.get("/clans/leaderboard").json()
    assert "clans" in board
    assert client.get("/online/count").json()["total_players"] >= 1
    assert client.get("/health").json()["ok"] is True


def test_avatar_flow():
    g = guest()
    token = g["token"]
    r = client.post("/me/avatar", json={"avatar": "female"}, headers=auth(token))
    assert r.status_code == 200 and r.json()["player"]["avatar"] == "female1"
    assert client.post("/me/avatar", json={"avatar": "robot"}, headers=auth(token)).status_code == 422
    me = client.get("/me", headers=auth(token)).json()
    assert me["avatar"] == "female1"

def test_country_profile_and_board_filters():
    g = guest()
    token = g["token"]
    r = client.post("/me/profile", json={"avatar": "female3", "country": "eg"}, headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.json()["player"]["avatar"] == "female3"
    assert r.json()["player"]["country"] == "EG"
    submit(token)
    eg = client.get("/leaderboards/today", params={"country": "EG"}, headers=auth(token)).json()
    assert eg["participants"] >= 1
    assert all(e["country"] == "EG" for e in eg["entries"])
    sa = client.get("/leaderboards/today", params={"country": "SA"}, headers=auth(token)).json()
    assert all(e["player_id"] != g["player"]["player_id"] for e in sa["entries"])
    bymode = client.get("/leaderboards/today", params={"mode": "endless"}, headers=auth(token)).json()
    assert bymode["participants"] >= 1
    badmode = client.get("/leaderboards/today", params={"mode": "nope"}, headers=auth(token))
    assert badmode.status_code == 422
