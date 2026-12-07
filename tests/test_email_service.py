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
def batch_options():
    return []


@pytest.fixture
def batches(monkeypatch, batch_options):
    """Record what would be sent to Resend; nothing leaves the process."""
    sent = []

    def fake_send(params, options=None):
        sent.append(params)
        batch_options.append(options)
        return {"data": [{"id": f"email-{i}"} for i in range(len(params))]}

    monkeypatch.setattr(email_service.resend.Batch, "send", fake_send)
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
    def boom(params, options=None):
        raise RuntimeError("provider down")

    monkeypatch.setattr(email_service.resend.Batch, "send", boom)
    email_service.send_game_night_invitations_safely(**invite())  # must not raise


def test_batches_use_permissive_validation(configured, batches, batch_options):
    email_service.send_game_night_invitations(**invite())
    assert batch_options == [{"batch_validation": "permissive"}]


def test_more_than_100_recipients_are_split_into_batches(configured, batches, batch_options):
    recipients = [f"user{i}@example.com" for i in range(205)]
    email_service.send_game_night_invitations(**invite(recipient_emails=recipients))

    assert [len(batch) for batch in batches] == [100, 100, 5]
    assert [email["to"] for batch in batches for email in batch] == [[r] for r in recipients]
    assert batch_options == [{"batch_validation": "permissive"}] * 3


def test_rejected_recipient_is_logged_without_address_and_others_still_send(
    configured, monkeypatch, caplog
):
    sent = []

    def partly_rejecting_send(params, options=None):
        sent.extend(email["to"][0] for email in params)
        # Permissive mode: Resend sends the valid emails and reports the rest.
        return {
            "data": [{"id": "email-0"}],
            "errors": [{"index": 1, "message": "Invalid `to` field: bad@email.com"}],
        }

    monkeypatch.setattr(email_service.resend.Batch, "send", partly_rejecting_send)

    with caplog.at_level("WARNING", logger=email_service.logger.name):
        email_service.send_game_night_invitations(**invite())  # must not raise

    assert sent == ["a@example.com", "b@example.com"]
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert "Invitation email 2 of 2 for game night 7 was rejected" in record.getMessage()
    assert "[redacted]" in record.getMessage()
    for address in ("bad@email.com", "a@example.com", "b@example.com", "re_test_key"):
        assert address not in caplog.text


def test_rejection_index_counts_across_batches(configured, monkeypatch, caplog):
    def reject_first_of_second_batch(params, options=None):
        if params[0]["to"] == ["user100@example.com"]:
            return {"data": [], "errors": [{"index": 0, "message": "rejected"}]}
        return {"data": [{"id": "x"}] * len(params)}

    monkeypatch.setattr(email_service.resend.Batch, "send", reject_first_of_second_batch)
    recipients = [f"user{i}@example.com" for i in range(101)]

    with caplog.at_level("WARNING", logger=email_service.logger.name):
        email_service.send_game_night_invitations(**invite(recipient_emails=recipients))

    assert "Invitation email 101 of 101 for game night 7 was rejected: rejected" in caplog.text


@pytest.mark.parametrize(
    ("api_key", "sender"),
    [
        (None, "invites@example.com"),
        ("", "invites@example.com"),
        ("   ", "invites@example.com"),
        ("re_test_key", None),
        ("re_test_key", ""),
        ("re_test_key", "  "),
    ],
)
def test_blank_or_missing_settings_are_not_configured(api_key, sender):
    settings = EmailSettings(_env_file=None, resend_api_key=api_key, email_from=sender)
    assert settings.is_configured is False


def test_complete_settings_are_configured():
    settings = EmailSettings(
        _env_file=None, resend_api_key="re_test_key", email_from="invites@example.com"
    )
    assert settings.is_configured is True


def test_empty_api_key_from_environment_skips_sending(monkeypatch, batches, caplog):
    monkeypatch.setenv("RESEND_API_KEY", "")
    monkeypatch.setenv("EMAIL_FROM", "invites@example.com")
    settings = EmailSettings(_env_file=None)
    monkeypatch.setattr(email_service, "get_email_settings", lambda: settings)

    with caplog.at_level("WARNING", logger=email_service.logger.name):
        email_service.send_game_night_invitations_safely(**invite())

    assert batches == []
    assert "Email is not configured" in caplog.text
