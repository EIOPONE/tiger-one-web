"""A tiny stand-in for Google's OAuth + Calendar endpoints, for tests and live checks."""
import base64
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

CALENDARS = [
    {"id": "primary@x.com", "summary": "Dan", "primary": True, "backgroundColor": "#9fe1e7", "foregroundColor": "#000000", "selected": True},
    {"id": "crew@group", "summary": "Pours", "backgroundColor": "#f83a22", "foregroundColor": "#ffffff", "selected": True},
    {"id": "hidden@group", "summary": "Not selected", "backgroundColor": "#000000", "selected": False},
]
COLORS = {"event": {"5": {"background": "#fbd75b", "foreground": "#1d1d1d"}}}


def _events(day_offset_iso):
    return {
        "primary@x.com": [
            {"id": "e1", "summary": "Site meeting", "start": {"dateTime": day_offset_iso + "T09:00:00Z"}, "end": {"dateTime": day_offset_iso + "T10:00:00Z"}, "htmlLink": "https://calendar.google.com/e1", "location": "Yard"},
            {"id": "e2", "summary": "Yellow thing", "colorId": "5", "start": {"dateTime": day_offset_iso + "T11:00:00Z"}, "end": {"dateTime": day_offset_iso + "T12:00:00Z"}},
            {"id": "gone", "status": "cancelled", "summary": "Cancelled", "start": {"date": day_offset_iso}, "end": {"date": day_offset_iso}},
        ],
        "crew@group": [{"id": "e3", "summary": "Big pour", "start": {"date": day_offset_iso}, "end": {"date": day_offset_iso}}],
    }


class Handler(BaseHTTPRequestHandler):
    day = "2026-12-03"
    state = {"revoked": False, "tokens": 0}

    def log_message(self, *a):
        pass

    def _send(self, code, body, headers=None):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/auth":
            self.send_response(302)
            self.send_header("Location", q["redirect_uri"][0] + "?code=FAKECODE&state=" + q["state"][0])
            self.end_headers()
            return
        if self.headers.get("Authorization") != "Bearer ACCESS" or self.state["revoked"]:
            return self._send(401, {"error": "unauthorized"})
        if u.path == "/cal/colors":
            return self._send(200, COLORS)
        if u.path == "/cal/users/me/calendarList":
            return self._send(200, {"items": CALENDARS})
        if u.path.startswith("/cal/calendars/") and u.path.endswith("/events"):
            cal = u.path.split("/")[3].replace("%40", "@")
            return self._send(200, {"items": _events(self.day).get(cal, [])})
        self._send(404, {})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(length).decode())
        if self.path == "/token":
            self.state["tokens"] += 1
            if form.get("grant_type") == ["refresh_token"] and self.state["revoked"]:
                return self._send(400, {"error": "invalid_grant"})
            payload = base64.urlsafe_b64encode(json.dumps({"email": "dan@tiger.test"}).encode()).decode().rstrip("=")
            body = {"access_token": "ACCESS", "expires_in": 3600, "id_token": "h." + payload + ".s"}
            if form.get("grant_type") == ["authorization_code"]:
                if form.get("code") != ["FAKECODE"]:
                    return self._send(400, {"error": "invalid_grant"})
                body["refresh_token"] = "REFRESH"
            return self._send(200, body)
        self._send(404, {})


def start(port=0):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    s = start(int(sys.argv[1]))
    print("fake google on", s.server_address, flush=True)
    threading.Event().wait()
