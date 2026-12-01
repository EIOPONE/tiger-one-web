"""Google Calendar (read-only) for the Home screen calendar.

Each office user connects their own Google account once (OAuth). We keep the
refresh token and, on request, read their calendar list (with the calendar
colours), the event colour palette and the events in the visible range, so
the Home calendar looks like Google's own, colour coding included.

Best-effort like the other integrations: with no GOOGLE_CLIENT_ID /
GOOGLE_CLIENT_SECRET set it is simply "not configured" and nothing breaks.
The three base URLs can be overridden by env vars so the whole flow can be
tested against a local stand-in server.
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

import requests

SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
MAX_CALENDARS = 15


def _client_id() -> str:
    return os.environ.get("GOOGLE_CLIENT_ID", "").strip()


def _client_secret() -> str:
    return os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()


def _auth_base() -> str:
    return os.environ.get("GOOGLE_AUTH_URL", "https://accounts.google.com/o/oauth2/v2/auth")


def _token_url() -> str:
    return os.environ.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")


def _api_base() -> str:
    return os.environ.get("GOOGLE_API_BASE", "https://www.googleapis.com/calendar/v3").rstrip("/")


class GoogleAuthError(Exception):
    """The stored connection no longer works (revoked / expired) — the user must reconnect."""


def is_configured() -> bool:
    return bool(_client_id() and _client_secret())


def auth_url(state: str, redirect_uri: str) -> str:
    return _auth_base() + "?" + urlencode({
        "client_id": _client_id(), "redirect_uri": redirect_uri, "response_type": "code",
        "scope": SCOPE + " openid email", "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "true", "state": state,
    })


def exchange_code(code: str, redirect_uri: str) -> dict:
    """-> {'refresh_token', 'access_token', 'email'}; raises ValueError with a readable message."""
    try:
        res = requests.post(_token_url(), data={
            "code": code, "client_id": _client_id(), "client_secret": _client_secret(),
            "redirect_uri": redirect_uri, "grant_type": "authorization_code"}, timeout=20)
    except requests.RequestException:
        raise ValueError("Couldn't reach Google — try again")
    body = _json(res)
    if res.status_code != 200 or not body.get("access_token"):
        raise ValueError("Google didn't accept the sign-in — try connecting again")
    if not body.get("refresh_token"):
        raise ValueError("Google didn't give long-term access — remove Tiger One at myaccount.google.com/permissions and connect again")
    return {"refresh_token": body["refresh_token"], "access_token": body["access_token"],
            "expires_in": int(body.get("expires_in") or 3600), "email": _email_from_id_token(body.get("id_token", ""))}


def _email_from_id_token(id_token: str) -> str:
    import base64, json
    try:
        part = id_token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return str(json.loads(base64.urlsafe_b64decode(part)).get("email", ""))
    except Exception:
        return ""


def _json(res) -> dict:
    try:
        data = res.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


_access_cache: dict[str, tuple[str, float]] = {}


def access_token(refresh_token: str) -> str:
    cached = _access_cache.get(refresh_token)
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    try:
        res = requests.post(_token_url(), data={
            "client_id": _client_id(), "client_secret": _client_secret(),
            "refresh_token": refresh_token, "grant_type": "refresh_token"}, timeout=20)
    except requests.RequestException:
        raise ConnectionError("Couldn't reach Google")
    body = _json(res)
    if res.status_code in (400, 401) and body.get("error") == "invalid_grant":
        raise GoogleAuthError("Google access was removed or expired")
    if res.status_code != 200 or not body.get("access_token"):
        raise ConnectionError("Google refused the request")
    _access_cache[refresh_token] = (body["access_token"], time.time() + int(body.get("expires_in") or 3600))
    return body["access_token"]


def _get(path: str, token: str, params: dict | None = None) -> dict:
    res = requests.get(_api_base() + path, headers={"Authorization": f"Bearer {token}"}, params=params or {}, timeout=20)
    if res.status_code == 401:
        raise GoogleAuthError("Google access was removed or expired")
    if res.status_code != 200:
        raise ConnectionError(f"Google returned {res.status_code}")
    return _json(res)


def fetch_calendar(refresh_token: str, time_min: str, time_max: str) -> dict:
    """time_min/time_max are RFC3339 timestamps. Returns
    {'calendars': [{id, name, color, fg, primary}], 'events': [...]}."""
    token = access_token(refresh_token)
    palette = _get("/colors", token).get("event", {})
    cal_items = _get("/users/me/calendarList", token, {"minAccessRole": "reader"}).get("items", [])
    cals = [c for c in cal_items if c.get("selected", True) and not c.get("deleted")][:MAX_CALENDARS]
    calendars = [{"id": c["id"], "name": c.get("summaryOverride") or c.get("summary") or c["id"],
                  "color": c.get("backgroundColor") or "#4285F4", "fg": c.get("foregroundColor") or "#ffffff",
                  "primary": bool(c.get("primary"))} for c in cals]

    def one(cal: dict) -> list[dict]:
        out: list[dict] = []
        page = None
        for _ in range(4):  # up to ~1000 events per calendar per range
            params = {"timeMin": time_min, "timeMax": time_max, "singleEvents": "true", "orderBy": "startTime",
                      "maxResults": 250}
            if page:
                params["pageToken"] = page
            data = _get(f"/calendars/{requests.utils.quote(cal['id'], safe='')}/events", token, params)
            for ev in data.get("items", []):
                if ev.get("status") == "cancelled":
                    continue
                start, end = ev.get("start", {}), ev.get("end", {})
                swatch = palette.get(str(ev.get("colorId") or ""))
                out.append({
                    "id": f"{cal['id']}|{ev.get('id')}", "calendar": cal["id"],
                    "title": ev.get("summary") or "(no title)",
                    "allDay": "date" in start, "start": start.get("dateTime") or start.get("date"),
                    "end": end.get("dateTime") or end.get("date"),
                    "color": (swatch or {}).get("background") or cal["color"],
                    "fg": (swatch or {}).get("foreground") or cal["fg"],
                    "location": ev.get("location") or "", "link": ev.get("htmlLink") or "",
                })
            page = data.get("nextPageToken")
            if not page:
                break
        return out

    with ThreadPoolExecutor(max_workers=6) as pool:
        events = [e for batch in pool.map(one, calendars) for e in batch]
    return {"calendars": calendars, "events": events}
