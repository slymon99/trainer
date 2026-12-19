"""Client for the Strava API.

Auth: OAuth2. Run `pixi run strava-auth` once per profile to authorize; this
client then refreshes the access token automatically (they expire every 6h).
Each athlete's Strava app credentials live in their profile's `.env`, so each
athlete has their own rate-limit budget.
Docs: https://developers.strava.com/docs/reference/
"""

import json
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from trainer.config import NotConfigured, Profile, write_json_atomic
from trainer.http import ApiClient, check

BASE_URL = "https://www.strava.com/api/v3"


def format_athlete_name(athlete: dict) -> str | None:
    """Join firstname/lastname without producing 'None None' when fields are absent."""
    parts = [p for p in (athlete.get("firstname"), athlete.get("lastname")) if p]
    return " ".join(parts) or None


def save_tokens(path: Path, payload: dict) -> dict:
    """Persist OAuth tokens atomically with owner-only permissions (0600)."""
    tokens = {
        "access_token": payload["access_token"],
        "refresh_token": payload["refresh_token"],
        "expires_at": payload["expires_at"],
    }
    write_json_atomic(path, tokens, mode=0o600)
    return tokens


@dataclass
class Budget:
    """What's left of Strava's quota, as of the last response.

    Strava allows 100 requests per 15 minutes and 1000 per day, and reports
    usage on every response. Reading it lets a sync stop short of the wall
    and resume later instead of failing mid-write.
    """

    used: int = 0
    limit: int = 0
    daily_used: int = 0
    daily_limit: int = 0

    @property
    def remaining(self) -> int:
        """Requests left before the tighter of the two windows closes."""
        if not self.limit:
            return 100  # nothing observed yet — assume a fresh 15-minute window
        return max(0, min(self.limit - self.used, self.daily_limit - self.daily_used))


class StravaClient(ApiClient):
    base_url = BASE_URL
    service = "strava"

    def __init__(self, profile: Profile | None = None):
        super().__init__(profile)
        self.client_id = self.profile.require("STRAVA_CLIENT_ID")
        self.client_secret = self.profile.require("STRAVA_CLIENT_SECRET")
        self.tokens_path = self.profile.strava_tokens
        if not self.tokens_path.exists():
            raise NotConfigured(
                f"Profile {self.profile.name!r} isn't authorized with Strava yet — "
                f"no {self.tokens_path}. Run `pixi run strava-auth` first."
            )
        self.tokens = json.loads(self.tokens_path.read_text())
        self.budget = Budget()

    def _access_token(self) -> str:
        """Return a valid access token, refreshing if it expires within a minute."""
        if self.tokens["expires_at"] - time.time() > 60:
            return self.tokens["access_token"]

        resp = self.session.post(
            "https://www.strava.com/oauth/token",
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.tokens["refresh_token"],
                "grant_type": "refresh_token",
            },
        )
        self.tokens = save_tokens(self.tokens_path, check(resp).json())
        return self.tokens["access_token"]

    def _request(self, method: str, path: str, *, write: bool = False, **kwargs):
        headers = {**(kwargs.pop("headers", None) or {}), "Authorization": f"Bearer {self._access_token()}"}
        resp = self.session.request(method, f"{self.base_url}{path}", headers=headers, **kwargs)
        self._note_budget(resp)
        return check(resp).json()

    def _note_budget(self, resp: requests.Response) -> None:
        """Record quota usage from this response's headers.

        Strava reports both overall and read-only allowances; take the stricter
        of the two on *this* response so a 15-minute window rollover resets the
        tracked remaining quota back up.
        """
        candidates: list[Budget] = []
        for limit_header, usage_header in (
            ("X-RateLimit-Limit", "X-RateLimit-Usage"),
            ("X-ReadRateLimit-Limit", "X-ReadRateLimit-Usage"),
        ):
            limits, usages = resp.headers.get(limit_header), resp.headers.get(usage_header)
            if not limits or not usages:
                continue
            try:
                limit, daily_limit = (int(v) for v in limits.split(","))
                used, daily_used = (int(v) for v in usages.split(","))
            except ValueError:
                continue
            candidates.append(Budget(used, limit, daily_used, daily_limit))
        if candidates:
            self.budget = min(candidates, key=lambda b: b.remaining)

    def athlete(self):
        return self._get("/athlete")

    def activities(
        self,
        after: int | None = None,
        before: int | None = None,
        limit: int | None = 30,
    ):
        """Recent activities, newest first.

        after/before are Unix timestamps (seconds). Pages through the API as
        needed; `limit=None` means every activity in the range, however many
        pages that takes.
        """
        if limit == 0:
            return []
        out: list[dict] = []
        page = 1
        while True:
            per_page = 200 if limit is None else min(200, limit - len(out))
            batch = self._get(
                "/athlete/activities",
                page=page,
                per_page=per_page,
                after=after,
                before=before,
            )
            out.extend(batch)
            # A short page is the last page — Strava has no "more" flag.
            if len(batch) < per_page:
                break
            if limit is not None and len(out) >= limit:
                break
            page += 1
        return out if limit is None else out[:limit]

    def activity(self, activity_id: int | str, include_all_efforts: bool = False):
        """Full detail for one activity — including per-lap splits and segment efforts."""
        return self._get(f"/activities/{activity_id}", include_all_efforts=include_all_efforts)

    def activity_streams(self, activity_id: int | str, keys: list[str] | None = None):
        """Time-series data: watts, heartrate, velocity_smooth, altitude, latlng, ..."""
        keys = keys or ["time", "heartrate", "watts", "velocity_smooth", "altitude"]
        return self._get(
            f"/activities/{activity_id}/streams",
            keys=",".join(keys),
            key_by_type="true",
        )

    def stats(self, athlete_id: int | None = None):
        """Rolling / YTD / all-time totals."""
        athlete_id = athlete_id or self.athlete()["id"]
        return self._get(f"/athletes/{athlete_id}/stats")
