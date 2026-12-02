"""Coach ratings: the no-login /rate/{token} link coaches use to grade their
own players A-D, and the admin endpoints that make and turn off that link."""

import os

import pytest

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL")
if not TEST_DB_URL:
    pytest.skip("TEST_DATABASE_URL not set", allow_module_level=True)
os.environ["DATABASE_URL"] = TEST_DB_URL

import game_sheet_core as core  # noqa: E402
import api  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(api.app)
ADMIN = ("ratings_admin@example.com", "testpass123")


@pytest.fixture
def setup(conn, division_id):
    core.add_user(conn, ADMIN[0], ADMIN[1], is_admin=True)
    team_id = core.add_team(conn, division_id, "Red")
    other_team_id = core.add_team(conn, division_id, "Blue")
    coach_id = core.add_coach(conn, "Pat", "Coach")
    core.assign_coach_to_team(conn, team_id, coach_id)
    p1 = core.add_player(conn, "Ann", "Able")
    p2 = core.add_player(conn, "Ben", "Baker")
    outsider = core.add_player(conn, "Cal", "Other")
    core.add_roster_entry(conn, team_id, "1", "Ann Able", player_id=p1)
    core.add_roster_entry(conn, team_id, "2", "Ben Baker", player_id=p2)
    core.add_roster_entry(conn, other_team_id, "3", "Cal Other", player_id=outsider)
    token = client.put(f"/divisions/{division_id}/rating-link", json={"enabled": True}, auth=ADMIN).json()["token"]
    return {"division_id": division_id, "team_id": team_id, "p1": p1, "p2": p2, "outsider": outsider, "token": token}


def test_link_lists_teams_with_coaches_without_login(setup):
    body = client.get(f"/rate/{setup['token']}").json()
    red = next(t for t in body["teams"] if t["id"] == setup["team_id"])
    assert red["coaches"] == ["Pat Coach"]
    assert red["submitted_at"] is None


def test_bad_or_revoked_token_is_404(setup):
    assert client.get("/rate/not-a-real-token").status_code == 404
    client.put(f"/divisions/{setup['division_id']}/rating-link", json={"enabled": False}, auth=ADMIN)
    assert client.get(f"/rate/{setup['token']}").status_code == 404


def test_submit_locks_and_unlock_keeps_grades(setup):
    url = f"/rate/{setup['token']}/teams/{setup['team_id']}"
    players = client.get(url).json()["players"]
    assert [p["name"] for p in players] == ["Ann Able", "Ben Baker"]

    body = client.put(url, json={"ratings": [
        {"player_id": setup["p1"], "offense": "a", "defense": "B", "speed": "C", "aggression": "D", "goaltending": "b"},
        {"player_id": setup["p2"], "offense": "B"},
    ]}).json()
    assert body["submitted_at"] is not None
    ann = next(p for p in body["players"] if p["player_id"] == setup["p1"])
    assert (ann["offense"], ann["aggression"], ann["goaltending"]) == ("A", "D", "B")

    body = client.post(f"{url}/unlock").json()
    assert body["submitted_at"] is None
    assert next(p for p in body["players"] if p["player_id"] == setup["p1"])["offense"] == "A"

    admin = client.get(f"/divisions/{setup['division_id']}/coach-ratings", auth=ADMIN).json()
    assert len(admin["ratings"]) == 2


def test_rejects_bad_grade_and_players_from_another_team(setup):
    url = f"/rate/{setup['token']}/teams/{setup['team_id']}"
    assert client.put(url, json={"ratings": [{"player_id": setup["p1"], "offense": "E"}]}).status_code == 422
    assert client.put(url, json={"ratings": [{"player_id": setup["outsider"], "offense": "A"}]}).status_code == 422


def test_rating_link_management_is_admin_only(setup):
    assert client.get(f"/divisions/{setup['division_id']}/rating-link").status_code == 401
