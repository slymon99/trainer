"""Shared HTTP plumbing for the API clients: timeouts, retries, rate limits.

A sync that walks months of history makes hundreds of calls, so the difference
between a run that resumes cleanly and one that dies half-written lives here.
Retries and backoff are urllib3's; this module adds default timeouts, rich
HTTPError messages, and the shared ApiClient base class.
"""

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from trainer.config import Profile, active_profile
from trainer.identity import confirm

# (connect, read). Without these a hung socket blocks the whole sync forever.
TIMEOUT = (10, 60)

# Transient server-side failures only. 429 is deliberately absent: the sync is
# incremental, so surfacing the quota (below) and resuming later beats sleeping
# through a 15-minute Strava window.
RETRY_STATUS = (500, 502, 503, 504)


class RateLimitExceeded(RuntimeError):
    """The API's quota is spent. Nothing to do but come back later."""


class _TimeoutAdapter(HTTPAdapter):
    """HTTPAdapter that applies a default timeout to requests that omit one."""

    def __init__(self, timeout=TIMEOUT, **kwargs):
        self.timeout = timeout
        super().__init__(**kwargs)

    def send(self, request, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.timeout
        return super().send(request, **kwargs)


def make_session(retries: int = 3, timeout=TIMEOUT) -> requests.Session:
    """A Session that retries transient failures and never hangs indefinitely.

    Retries are restricted to urllib3's idempotent default methods, so a failed
    `create_workouts` POST is never silently replayed onto the calendar.
    """
    session = requests.Session()
    adapter = _TimeoutAdapter(
        timeout=timeout,
        max_retries=Retry(
            total=retries,
            status_forcelist=RETRY_STATUS,
            backoff_factor=0.5,
            backoff_jitter=0.3,
            raise_on_status=False,
        ),
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def check(resp: requests.Response) -> requests.Response:
    """raise_for_status, but keeping the body — and naming a 429 for what it is.

    Both APIs explain themselves in the body (intervals.icu's 422 on
    Strava-sourced activities says so in as many words); the stock requests
    error throws that away.
    """
    if resp.ok:
        return resp
    if resp.status_code == 429:
        raise RateLimitExceeded(
            f"quota exhausted at {resp.url}\n{resp.text[:300]}\n"
            "Re-run later — the sync resumes where it stopped."
        )
    raise requests.HTTPError(
        f"{resp.status_code} {resp.reason} for {resp.url}\n{resp.text[:500]}",
        response=resp,
    )


class ApiClient:
    """Shared base for JSON API clients: profile, session, write guard, lifecycle."""

    base_url: str = ""
    service: str = ""

    def __init__(self, profile: Profile | None = None):
        self.profile = profile or active_profile()
        self.session = make_session()
        self._confirmed = False

    def close(self) -> None:
        self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _identity(self) -> tuple[object, str | None]:
        raise NotImplementedError

    def _confirm_athlete(self) -> None:
        """Once per client, before the first write: is this key still who we think?"""
        if not self._confirmed:
            account_id, name = self._identity()
            confirm(self.profile, self.service, account_id, name)
            self._confirmed = True

    def _request(self, method: str, path: str, *, write: bool = False, **kwargs):
        if write:
            self._confirm_athlete()
        resp = self.session.request(method, f"{self.base_url}{path}", **kwargs)
        return check(resp).json()

    def _get(self, path: str, **params):
        return self._request("GET", path, params=params or None)

    def _post(self, path: str, json_body, **params):
        return self._request("POST", path, write=True, json=json_body, params=params or None)

    def _put(self, path: str, json_body, **params):
        return self._request("PUT", path, write=True, json=json_body, params=params or None)
