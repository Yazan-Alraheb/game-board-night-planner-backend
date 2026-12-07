from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.api.v1.game_nights as game_nights_router
from app.core.database import Base, get_db
from app.core.email_settings import EmailSettings
from app.core.security import create_access_token
from app.main import app
from app.models.friend import Friend
from app.models.game import Game
from app.models.game_night import GameNight
from app.models.game_night_game import GameNightGame
from app.models.game_night_member import GameNightMember
from app.models.user import User
from app.models.user_game import UserGame
from app.services import email as email_service


EXPECTED_ROUTES = {
    ("/api/game-nights", "GET"),
    ("/api/game-nights", "POST"),
    ("/api/game-nights/{id}", "GET"),
    ("/api/game-nights/{id}", "PUT"),
    ("/api/game-nights/{id}", "DELETE"),
    ("/api/game-nights/{id}/members", "GET"),
    ("/api/game-nights/{id}/members", "POST"),
    ("/api/game-nights/{id}/rsvp", "PUT"),
    ("/api/game-nights/{id}/members/{user_id}", "DELETE"),
    ("/api/game-nights/{id}/games", "GET"),
    ("/api/game-nights/{id}/games", "POST"),
    ("/api/game-nights/{id}/games/{game_id}", "DELETE"),
}


def test_game_night_api_contract():
    openapi = app.openapi()
    paths = openapi["paths"]

    actual_routes = {
        (path, method.upper())
        for path, operations in paths.items()
        for method in operations
    }

    missing_routes = EXPECTED_ROUTES - actual_routes
    assert not missing_routes, f"Missing routes: {missing_routes}"

    assert "requestBody" in paths["/api/game-nights"]["post"]
    assert "requestBody" in paths["/api/game-nights/{id}"]["put"]
    assert "requestBody" in paths["/api/game-nights/{id}/members"]["post"]
    assert "requestBody" in paths["/api/game-nights/{id}/rsvp"]["put"]
    assert "requestBody" in paths["/api/game-nights/{id}/games"]["post"]

    assert "201" in paths["/api/game-nights"]["post"]["responses"]
    assert "204" in paths["/api/game-nights/{id}"]["delete"]["responses"]


@pytest.fixture
def game_nights(auth_environment):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine, tables=[
        User.__table__, Game.__table__, UserGame.__table__, GameNight.__table__,
        GameNightMember.__table__, GameNightGame.__table__,
    ])
    # The PostgreSQL-only friend-pair index uses least()/greatest(); SQLite lacks them.
    metadata = MetaData()
    User.__table__.to_metadata(metadata)
    friends = Friend.__table__.to_metadata(metadata)
    friends.indexes.remove(next(i for i in friends.indexes if i.name == "uq_active_friend_pair"))
    friends.create(engine)

    # Match production: SessionLocal disables autoflush.
    factory = sessionmaker(bind=engine, autoflush=False)
    with factory() as db:
        db.add_all([
            User(id=i, name=f"Player {i}", username=f"player_{i}", email=f"secret{i}@example.com",
                 password_hash="private-hash")
            for i in range(1, 6)
        ])
        db.add_all([
            Game(id=i, name=f"Game {i}", minimum_players=2, maximum_players=6,
                 playtime=60, difficulty="Medium", categories=["Strategy"])
            for i in range(1, 4)
        ])
        db.flush()
        db.add_all([
            Friend(requester_id=1, receiver_id=i, status="accepted") for i in (2, 3, 4)
        ])
        db.add(GameNight(id=1, host_id=1, name="Night", location="Home",
                         starts_at=datetime(2030, 1, 1, 18, tzinfo=timezone.utc)))
        db.flush()
        db.add_all([
            GameNightMember(game_night_id=1, user_id=i, status="accepted") for i in (1, 2, 3)
        ])
        # Game 1: only user 2. Game 2: users 2 and 3. Game 3: host only.
        # User 3's wishlist copy of game 1 must not keep it selected.
        db.add_all([
            UserGame(user_id=u, game_id=g, status=s) for u, g, s in [
                (2, 1, "owned"), (2, 2, "owned"), (3, 2, "owned"),
                (1, 3, "owned"), (3, 1, "wishlist"),
            ]
        ])
        db.add_all([GameNightGame(game_night_id=1, game_id=g) for g in (1, 2, 3)])
        db.commit()

    def override_db():
        with factory() as db:
            yield db

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            yield client, factory
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        engine.dispose()


def auth(user_id):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def selected_ids(factory):
    with factory() as db:
        return sorted(row.game_id for row in db.query(GameNightGame).filter_by(game_night_id=1))


def test_decline_removes_only_games_without_remaining_accepted_owner(game_nights):
    client, factory = game_nights
    response = client.put("/api/game-nights/1/rsvp", headers=auth(2), json={"status": "declined"})
    assert response.status_code == 200
    assert response.json() == {"game_night_id": 1, "status": "declined"}
    # Game 1 lost its only accepted owner; game 2 is still owned by user 3.
    assert selected_ids(factory) == [2, 3]
    games = client.get("/api/game-nights/1/games", headers=auth(1)).json()["games"]
    owners = {g["game"]["id"]: [o["id"] for o in g["owners"]] for g in games}
    assert owners == {2: [3], 3: [1]}


def test_accepting_keeps_selected_games(game_nights):
    client, factory = game_nights
    response = client.put("/api/game-nights/1/rsvp", headers=auth(3), json={"status": "accepted"})
    assert response.status_code == 200
    assert selected_ids(factory) == [1, 2, 3]


@pytest.mark.parametrize("actor", [1, 2])
def test_removing_accepted_member_cleans_up_their_only_owned_games(game_nights, actor):
    client, factory = game_nights
    # Host removal and self-removal share the same cleanup path.
    assert client.delete("/api/game-nights/1/members/2", headers=auth(actor)).status_code == 204
    assert selected_ids(factory) == [2, 3]
    with factory() as db:
        assert db.get(GameNightMember, (1, 2)) is None


def test_removing_last_remaining_owner_removes_shared_game(game_nights):
    client, factory = game_nights
    assert client.delete("/api/game-nights/1/members/2", headers=auth(1)).status_code == 204
    assert client.delete("/api/game-nights/1/members/3", headers=auth(1)).status_code == 204
    assert selected_ids(factory) == [3]


def test_removing_pending_member_keeps_selected_games(game_nights):
    client, factory = game_nights
    with factory() as db:
        db.add(GameNightMember(game_night_id=1, user_id=4, status="pending"))
        db.add(UserGame(user_id=4, game_id=1, status="owned"))
        db.commit()
    assert client.delete("/api/game-nights/1/members/4", headers=auth(1)).status_code == 204
    assert selected_ids(factory) == [1, 2, 3]


def test_invitation_response_matches_contract(game_nights):
    client, _ = game_nights
    response = client.post("/api/game-nights/1/members", headers=auth(1), json={"user_id": 4})
    assert response.status_code == 201
    assert response.json() == {
        "member": {
            "user": {"id": 4, "name": "Player 4", "username": "player_4", "bio": None, "avatar_url": None},
            "status": "pending",
        }
    }
    members = client.get("/api/game-nights/1/members", headers=auth(1)).json()["members"]
    assert {"user": {"id": 4, "name": "Player 4", "username": "player_4", "bio": None, "avatar_url": None},
            "status": "pending"} in members

    schemas = app.openapi()["components"]["schemas"]
    assert schemas["GameNightMemberResponse"]["required"] == ["member"]


def test_timestamps_are_serialized_as_utc(game_nights):
    client, _ = game_nights
    body = {"name": "Late night", "starts_at": "2030-05-01T18:00:00-07:00", "location": "Campus"}
    created = client.post("/api/game-nights", headers=auth(1), json=body)
    assert created.status_code == 201
    night = created.json()["game_night"]
    assert night["starts_at"] == "2030-05-02T01:00:00Z"
    assert night["created_at"].endswith("Z")

    fetched = client.get(f"/api/game-nights/{night['id']}", headers=auth(1)).json()["game_night"]
    assert fetched["starts_at"] == "2030-05-02T01:00:00Z"
    assert fetched["created_at"] == night["created_at"]

    updated = client.put(f"/api/game-nights/{night['id']}", headers=auth(1), json={
        **body, "starts_at": "2030-05-03T09:30:00+02:00",
    })
    assert updated.json()["game_night"]["starts_at"] == "2030-05-03T07:30:00Z"


def test_naive_start_time_is_rejected(game_nights):
    client, _ = game_nights
    body = {"name": "Night", "starts_at": "2030-05-01T18:00:00", "location": "Campus"}
    assert client.post("/api/game-nights", headers=auth(1), json=body).status_code == 422


# --- Invitation emails -------------------------------------------------------
# `sent_invitations` (tests/conftest.py) records every scheduled email instead of sending it.


NEW_NIGHT = {"name": "Board Bash", "starts_at": "2030-06-01T18:00:00-07:00", "location": "Library"}


def recipients(sent_invitations):
    return sorted(email for call in sent_invitations for email in call["recipient_emails"])


def test_inviting_a_friend_emails_only_that_friend(game_nights, sent_invitations):
    client, _ = game_nights
    response = client.post("/api/game-nights/1/members", headers=auth(1), json={"user_id": 4})

    assert response.status_code == 201
    assert sent_invitations == [{
        "recipient_emails": ["secret4@example.com"],
        "host_name": "Player 1",
        "game_night_id": 1,
        "game_night_name": "Night",
        "starts_at": datetime(2030, 1, 1, 18, tzinfo=timezone.utc),
        "location": "Home",
    }]


def test_creating_with_invitees_emails_each_invitee_once_and_not_the_host(
    game_nights, sent_invitations
):
    client, _ = game_nights
    response = client.post("/api/game-nights", headers=auth(1), json={
        **NEW_NIGHT, "invitee_ids": [2, 4, 2, 4],
    })

    assert response.status_code == 201
    night = response.json()["game_night"]
    [call] = sent_invitations
    assert sorted(call["recipient_emails"]) == ["secret2@example.com", "secret4@example.com"]
    assert "secret1@example.com" not in call["recipient_emails"]
    assert call["host_name"] == "Player 1"
    assert call["game_night_id"] == night["id"]
    assert call["game_night_name"] == "Board Bash"
    assert call["location"] == "Library"
    assert call["starts_at"] == datetime(2030, 6, 2, 1, tzinfo=timezone.utc)


def test_creating_without_invitees_sends_no_email(game_nights, sent_invitations):
    client, _ = game_nights
    response = client.post("/api/game-nights", headers=auth(1), json=NEW_NIGHT)
    assert response.status_code == 201
    assert sent_invitations == []


@pytest.mark.parametrize(
    ("invitee_ids", "status_code"),
    [
        ([2, 5], 403),  # user 5 is not an accepted friend
        ([2, 999], 404),  # user 999 does not exist
        ([2, 1], 400),  # the host cannot invite themselves
    ],
)
def test_failed_creation_sends_no_email_and_saves_nothing(
    game_nights, sent_invitations, invitee_ids, status_code
):
    client, factory = game_nights
    response = client.post("/api/game-nights", headers=auth(1), json={
        **NEW_NIGHT, "invitee_ids": invitee_ids,
    })

    assert response.status_code == status_code
    assert sent_invitations == []
    with factory() as db:
        assert db.query(GameNight).filter_by(name="Board Bash").count() == 0


def test_repeated_invitation_sends_no_second_email(game_nights, sent_invitations):
    client, _ = game_nights
    first = client.post("/api/game-nights/1/members", headers=auth(1), json={"user_id": 4})
    second = client.post("/api/game-nights/1/members", headers=auth(1), json={"user_id": 4})

    assert (first.status_code, second.status_code) == (201, 409)
    assert recipients(sent_invitations) == ["secret4@example.com"]


def test_inviting_an_existing_member_sends_no_email(game_nights, sent_invitations):
    client, _ = game_nights
    response = client.post("/api/game-nights/1/members", headers=auth(1), json={"user_id": 2})
    assert response.status_code == 409
    assert sent_invitations == []


@pytest.mark.parametrize(
    ("headers", "user_id", "status_code"),
    [
        (None, 4, 401),  # not logged in
        ("member", 4, 403),  # user 2 is a member but not the host
        ("host", 5, 403),  # user 5 is not an accepted friend
        ("host", 999, 404),  # user 999 does not exist
    ],
)
def test_rejected_invitation_sends_no_email(
    game_nights, sent_invitations, headers, user_id, status_code
):
    client, _ = game_nights
    request_headers = {"host": auth(1), "member": auth(2), None: {}}[headers]
    response = client.post(
        "/api/game-nights/1/members", headers=request_headers, json={"user_id": user_id}
    )
    assert response.status_code == status_code
    assert sent_invitations == []


@pytest.fixture
def failing_email_provider(monkeypatch):
    """Run the real email service against a Resend that always fails."""
    settings = EmailSettings(
        _env_file=None, resend_api_key="re_test_key", email_from="invites@example.com"
    )
    attempts = []

    def failing_send(params, options=None):
        attempts.append(params)
        raise RuntimeError("Resend is down")

    monkeypatch.setattr(
        game_nights_router,
        "send_game_night_invitations_safely",
        email_service.send_game_night_invitations_safely,
    )
    monkeypatch.setattr(email_service, "get_email_settings", lambda: settings)
    monkeypatch.setattr(email_service.resend.Batch, "send", failing_send)
    return attempts


def test_email_failure_keeps_the_invitation(game_nights, failing_email_provider):
    client, factory = game_nights
    response = client.post("/api/game-nights/1/members", headers=auth(1), json={"user_id": 4})

    assert response.status_code == 201
    assert len(failing_email_provider) == 1
    with factory() as db:
        assert db.get(GameNightMember, (1, 4)).status == "pending"


def test_email_failure_keeps_the_created_game_night(game_nights, failing_email_provider):
    client, factory = game_nights
    response = client.post("/api/game-nights", headers=auth(1), json={
        **NEW_NIGHT, "invitee_ids": [2, 4],
    })

    assert response.status_code == 201
    assert len(failing_email_provider) == 1
    night_id = response.json()["game_night"]["id"]
    with factory() as db:
        members = db.query(GameNightMember).filter_by(game_night_id=night_id).all()
        assert sorted((m.user_id, m.status) for m in members) == [
            (1, "accepted"), (2, "pending"), (4, "pending"),
        ]
