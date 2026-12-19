"""Tests for HTTP helpers, API clients, Strava OAuth callback, and CLI dispatch."""

import io
import os
import stat
from types import SimpleNamespace

import pytest
import requests

from trainer import cli, strava_auth
from trainer.config import Profile
from trainer.http import RateLimitExceeded, check
from trainer.strava import Budget, StravaClient, format_athlete_name, save_tokens


def _make_response(status: int, headers: dict | None = None, text: str = "") -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp.reason = "ERR" if status >= 400 else "OK"
    resp.url = "https://example.test/api"
    resp._content = text.encode()
    if headers:
        resp.headers.update(headers)
    return resp


def test_http_check_maps_429_and_keeps_error_body():
    assert check(_make_response(200)).status_code == 200
    with pytest.raises(RateLimitExceeded, match="quota exhausted"):
        check(_make_response(429, text="rate limit hit"))
    with pytest.raises(requests.HTTPError, match="STRAVA activities are not available"):
        check(_make_response(422, text="STRAVA activities are not available"))


def test_strava_budget_resets_after_window_rollover(tmp_path):
    pdir = tmp_path / "simon"
    pdir.mkdir()
    (pdir / ".env").write_text("STRAVA_CLIENT_ID=1\nSTRAVA_CLIENT_SECRET=s\n")
    save_tokens(
        pdir / "strava_tokens.json",
        {"access_token": "a", "refresh_token": "r", "expires_at": 9_999_999_999},
    )
    profile = Profile.load("simon", base=tmp_path)
    with StravaClient(profile) as client:
        # Tight read-only header wins over overall header on this response.
        client._note_budget(
            _make_response(
                200,
                headers={
                    "X-RateLimit-Limit": "200,2000",
                    "X-RateLimit-Usage": "10,100",
                    "X-ReadRateLimit-Limit": "100,1000",
                    "X-ReadRateLimit-Usage": "94,100",
                },
            )
        )
        assert client.budget == Budget(used=94, limit=100, daily_used=100, daily_limit=1000)
        assert client.budget.remaining == 6

        # Window rolls over: remaining jumps back up and must replace the stale low value.
        client._note_budget(
            _make_response(
                200,
                headers={
                    "X-ReadRateLimit-Limit": "100,1000",
                    "X-ReadRateLimit-Usage": "2,102",
                },
            )
        )
        assert client.budget.remaining == 98


def test_strava_activities_limit_zero_makes_no_calls(tmp_path):
    pdir = tmp_path / "simon"
    pdir.mkdir()
    (pdir / ".env").write_text("STRAVA_CLIENT_ID=1\nSTRAVA_CLIENT_SECRET=s\n")
    save_tokens(
        pdir / "strava_tokens.json",
        {"access_token": "a", "refresh_token": "r", "expires_at": 9_999_999_999},
    )
    profile = Profile.load("simon", base=tmp_path)
    with StravaClient(profile) as client:
        client._get = lambda *a, **k: pytest.fail("should not call API when limit=0")
        assert client.activities(limit=0) == []


def test_save_tokens_sets_owner_only_permissions(tmp_path):
    path = tmp_path / "strava_tokens.json"
    save_tokens(path, {"access_token": "tok", "refresh_token": "ref", "expires_at": 123})
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600


def test_format_athlete_name_handles_missing_parts():
    assert format_athlete_name({"firstname": "Simon", "lastname": "Clark"}) == "Simon Clark"
    assert format_athlete_name({"firstname": "Simon"}) == "Simon"
    assert format_athlete_name({}) is None


def _invoke_callback(path: str, server) -> tuple[int, bytes]:
    """Drive _CallbackHandler.do_GET directly without binding a network socket."""
    handler = strava_auth._CallbackHandler.__new__(strava_auth._CallbackHandler)
    handler.path = path
    handler.server = server
    handler.wfile = io.BytesIO()
    status = []
    handler.send_response = lambda code, msg=None: status.append(code)
    handler.send_header = lambda k, v: None
    handler.end_headers = lambda: None
    handler.do_GET()
    return status[0], handler.wfile.getvalue()


def test_oauth_callback_ignores_favicon_and_checks_state():
    server = SimpleNamespace(expected_state="good-state", oauth_result=None)

    # Browser favicon probe must not set oauth_result.
    status, _ = _invoke_callback("/favicon.ico", server)
    assert status == 204
    assert server.oauth_result is None

    # Wrong state is rejected.
    status, body = _invoke_callback("/callback?code=abc&state=wrong", server)
    assert status == 200
    assert b"state mismatch" in body
    assert server.oauth_result == (None, "state mismatch", "")

    # Matching state captures code and scopes.
    server.oauth_result = None
    status, body = _invoke_callback(
        "/callback?code=abc123&scope=read,activity:read_all&state=good-state", server
    )
    assert status == 200
    assert b"Authorized" in body
    assert server.oauth_result == ("abc123", None, "read,activity:read_all")


def test_cli_help_and_unknown_command(capsys):
    assert cli.main(["--help"]) == 0
    assert "migrate-warehouse" in capsys.readouterr().out
    assert cli.main(["nope"]) == 2
