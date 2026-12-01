"""Google Calendar client against a local stand-in for Google."""
import pytest

from app import crud, google_client
from tests import fake_google


@pytest.fixture()
def google(monkeypatch):
    fake_google.Handler.state.update(revoked=False, tokens=0)
    srv = fake_google.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setenv("GOOGLE_AUTH_URL", base + "/auth")
    monkeypatch.setenv("GOOGLE_TOKEN_URL", base + "/token")
    monkeypatch.setenv("GOOGLE_API_BASE", base + "/cal")
    google_client._access_cache.clear()
    yield base
    srv.shutdown()


def test_not_configured_without_keys(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    assert google_client.is_configured() is False


def test_auth_url_asks_for_offline_read_only_access(google):
    url = google_client.auth_url("st", "https://tigerone.app/google/callback")
    assert "calendar.readonly" in url and "access_type=offline" in url and "state=st" in url


def test_exchange_code_returns_refresh_token_and_email(google):
    tokens = google_client.exchange_code("FAKECODE", "http://x/cb")
    assert tokens["refresh_token"] == "REFRESH" and tokens["email"] == "dan@tiger.test"
    with pytest.raises(ValueError):
        google_client.exchange_code("WRONG", "http://x/cb")


def test_fetch_uses_calendar_and_event_colours_and_skips_unselected_and_cancelled(google):
    data = google_client.fetch_calendar("REFRESH", "2026-11-30T00:00:00Z", "2026-12-07T00:00:00Z")
    assert [c["name"] for c in data["calendars"]] == ["Dan", "Pours"]
    by_title = {e["title"]: e for e in data["events"]}
    assert set(by_title) == {"Site meeting", "Yellow thing", "Big pour"}
    assert by_title["Site meeting"]["color"] == "#9fe1e7"          # calendar colour
    assert by_title["Yellow thing"]["color"] == "#fbd75b"          # event colourId overrides it
    assert by_title["Big pour"]["allDay"] is True and by_title["Big pour"]["color"] == "#f83a22"
    assert by_title["Site meeting"]["location"] == "Yard"


def test_access_token_is_cached(google):
    google_client.access_token("REFRESH")
    google_client.access_token("REFRESH")
    assert fake_google.Handler.state["tokens"] == 1


def test_revoked_access_raises_auth_error(google):
    fake_google.Handler.state["revoked"] = True
    with pytest.raises(google_client.GoogleAuthError):
        google_client.fetch_calendar("REFRESH", "2026-11-30T00:00:00Z", "2026-12-07T00:00:00Z")


def test_connection_save_replace_delete(db):
    admin = crud.create_driver(db, "Someone", "someone", "1234")  # any user id will do
    db.commit()
    crud.save_google_connection(db, admin.user_id, "r1", "a@x.com")
    crud.save_google_connection(db, admin.user_id, "r2", "b@x.com")
    assert crud.get_google_connection(db, admin.user_id).refresh_token == "r2"
    crud.delete_google_connection(db, admin.user_id)
    assert crud.get_google_connection(db, admin.user_id) is None
