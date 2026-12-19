"""One-time OAuth authorization for the Strava API.

Run once per profile:  pixi run strava-auth [--profile NAME]

Opens a browser to Strava's consent page, catches the redirect on
localhost:8000, exchanges the code for tokens and writes them to the active
profile's strava_tokens.json. After that, StravaClient refreshes them on its own.

When the athlete is on another computer, the redirect to localhost goes
nowhere. Send them the link instead and have them paste back the address of
the page they land on (it fails to load — that's expected; the code is in it):

    pixi run strava-auth --profile alex --link
    pixi run strava-auth --profile alex --code 'http://localhost:8000/callback?...'

Codes are single-use and short-lived, so paste it back promptly.
"""

import argparse
import html
import http.server
import secrets
import urllib.parse
import webbrowser

from trainer.config import ConfigError, active_profile, announce
from trainer.http import check, make_session
from trainer.identity import WrongAthlete, claimed_by, record
from trainer.strava import format_athlete_name, save_tokens

REDIRECT_URI = "http://localhost:8000/callback"
# activity:read_all also covers activities you've marked private
SCOPE = "read,activity:read_all,profile:read_all"


class _CallbackServer(http.server.HTTPServer):
    def __init__(self, address, expected_state: str):
        super().__init__(address, _CallbackHandler)
        self.expected_state = expected_state
        self.oauth_result: tuple[str | None, str | None, str] | None = None


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            # Browsers routinely probe /favicon.ico before or alongside /callback.
            self.send_response(204)
            self.end_headers()
            return

        params = urllib.parse.parse_qs(parsed.query)
        code = params.get("code", [None])[0]
        error = params.get("error", [None])[0]
        scopes = params.get("scope", [""])[0]
        state = params.get("state", [None])[0]

        if state != self.server.expected_state:
            code, error = None, "state mismatch"

        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        if code:
            body = "<h2>Authorized.</h2><p>You can close this tab.</p>"
            if "activity:read_all" not in scopes:
                body += "<p><b>Warning:</b> private activities were not granted.</p>"
        else:
            body = f"<h2>Authorization failed</h2><p>{html.escape(str(error))}</p>"
        self.wfile.write(body.encode())
        self.server.oauth_result = (code, error, scopes)

    def log_message(self, *args):
        pass  # keep the console clean


def _wait_for_callback(authorize_url: str, expected_state: str) -> tuple[str | None, str | None, str]:
    print("Opening browser to authorize...")
    print(f"If it doesn't open, visit:\n{authorize_url}\n")
    webbrowser.open(authorize_url)

    server = _CallbackServer(("localhost", 8000), expected_state)
    try:
        while server.oauth_result is None:
            server.handle_request()
        return server.oauth_result
    finally:
        server.server_close()


def _parse_pasted(text: str) -> tuple[str | None, str | None]:
    """Accept a bare code or the full redirect URL; scopes are only known from the URL."""
    text = text.strip()
    if "?" not in text:
        return text or None, None
    params = urllib.parse.parse_qs(urllib.parse.urlparse(text).query)
    if error := params.get("error", [None])[0]:
        raise SystemExit(f"Strava returned an error instead of a code: {error}")
    return params.get("code", [None])[0], params.get("scope", [""])[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--profile", help="athlete profile (default: the active one)")
    parser.add_argument("--link", action="store_true", help="print the consent link and stop")
    parser.add_argument("--code", help="the code, or the whole localhost URL the athlete landed on")
    parser.add_argument(
        "--reset-identity", action="store_true", help="replace a different recorded Strava account"
    )
    args = parser.parse_args(argv)
    try:
        profile = announce(active_profile(args.profile))
        client_id = profile.require("STRAVA_CLIENT_ID")
        client_secret = profile.require("STRAVA_CLIENT_SECRET")
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc

    state = secrets.token_urlsafe(16)
    query_params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "approval_prompt": "auto",
        "scope": SCOPE,
    }
    if not args.link:
        query_params["state"] = state
    authorize_url = "https://www.strava.com/oauth/authorize?" + urllib.parse.urlencode(query_params)

    if args.link:
        print(authorize_url)
        return 0

    error = None
    if args.code:
        code, scopes = _parse_pasted(args.code)
    else:
        code, error, scopes = _wait_for_callback(authorize_url, state)

    if not code:
        raise SystemExit(f"No code returned: {error or 'missing code parameter'}")

    with make_session() as session:
        resp = session.post(
            "https://www.strava.com/oauth/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "grant_type": "authorization_code",
            },
        )
        payload = check(resp).json()

    athlete = payload.get("athlete", {})
    name = format_athlete_name(athlete)
    try:  # before the tokens are saved, so a wrong login never replaces the right one
        record(profile, "strava", athlete.get("id"), name, args.reset_identity)
    except WrongAthlete as exc:
        raise SystemExit(f"{exc}\nNothing was saved.") from exc

    save_tokens(profile.strava_tokens, payload)
    print(f"Saved tokens to {profile.strava_tokens}")
    print(f"Authorized as {name} (id {athlete.get('id')})")
    if others := claimed_by("strava", athlete.get("id"), exclude=profile.name, base=profile.dir.parent):
        print(
            f"\nWARNING: this Strava account is also authorized under {', '.join(others)}. "
            "If that's wrong, log in to Strava as the right athlete and re-run."
        )

    if scopes is not None and "activity:read_all" not in scopes:
        print(
            "\nWARNING: 'activity:read_all' was not granted, so private activities "
            "will be invisible. Re-run and tick 'View data about your private activities'."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
