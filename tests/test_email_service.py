from datetime import datetime, timezone

import pytest

from app.core.email_settings import EmailSettings
from app.services import email as email_service


@pytest.fixture
def configured(monkeypatch):
    settings = EmailSettings(
        _env_file=None,  # never read the developer's real .env in tests
        resend_api_key="re_test_key",
        email_from="GameNight <invites@example.com>",
        frontend_url="https://games.example.com/",
    )
    monkeypatch.setattr(email_service, "get_email_settings", lambda: settings)
    return settings


@pytest.fixture
def batches(monkeypatch):
    sent = []
    monkeypatch.setattr(email_service.resend.Batch, "send", lambda params: sent.append(params))
    return sent


def invite(**overrides):
    values = dict(
        recipient_emails=["a@example.com", "b@example.com"],
        host_name="Host",
        game_night_id=7,
        game_night_name="Friday Night",
        starts_at=datetime(2030, 5, 1, 18, tzinfo=timezone.utc),
        location="Campus",
    )
    values.update(overrides)
    return values


def test_each_recipient_gets_a_separate_email(configured, batches):
    email_service.send_game_night_invitations(**invite())
    assert [e["to"] for e in batches[0]] == [["a@example.com"], ["b@example.com"]]


def test_start_time_is_formatted_readably(configured, batches):
    email_service.send_game_night_invitations(**invite())
    assert "Wednesday, May 01, 2030 at 06:00 PM UTC" in batches[0][0]["html"]


def test_invitation_link_points_to_the_game_night(configured, batches):
    email_service.send_game_night_invitations(**invite())
    # The trailing slash on frontend_url must not produce a double slash.
    assert 'href="https://games.example.com/game-nights/7"' in batches[0][0]["html"]
    assert "https://games.example.com/game-nights/7" in batches[0][0]["text"]


def test_user_text_is_escaped(configured, batches):
    email_service.send_game_night_invitations(
        **invite(host_name="<b>x</b>", game_night_name="<script>alert(1)</script>", location="<img src=x>")
    )
    html = batches[0][0]["html"]
    assert "<script>" not in html and "<img" not in html and "<b>x" not in html
    assert "&lt;script&gt;" in html


def test_subject_cannot_contain_line_breaks(configured, batches):
    email_service.send_game_night_invitations(**invite(game_night_name="Hi\r\nBcc: evil@example.com"))
    subject = batches[0][0]["subject"]
    assert "\r" not in subject and "\n" not in subject


def test_missing_settings_raise_in_strict_function(monkeypatch, batches):
    settings = EmailSettings(_env_file=None)
    monkeypatch.setattr(email_service, "get_email_settings", lambda: settings)
    with pytest.raises(RuntimeError):
        email_service.send_game_night_invitations(**invite())


def test_safe_wrapper_skips_when_not_configured(monkeypatch, batches):
    settings = EmailSettings(_env_file=None)
    monkeypatch.setattr(email_service, "get_email_settings", lambda: settings)
    email_service.send_game_night_invitations_safely(**invite())
    assert batches == []


def test_safe_wrapper_swallows_provider_errors(configured, monkeypatch):
    def boom(params):
        raise RuntimeError("provider down")

    monkeypatch.setattr(email_service.resend.Batch, "send", boom)
    email_service.send_game_night_invitations_safely(**invite())  # must not raise
