"""Client for the intervals.icu API.

Auth: HTTP Basic, username "API_KEY", password is your personal API key
from https://intervals.icu/settings ("Developer Settings").
Docs: https://intervals.icu/api-docs.html
"""

from trainer.config import Profile
from trainer.http import ApiClient

BASE_URL = "https://intervals.icu"


class IntervalsClient(ApiClient):
    base_url = BASE_URL
    service = "intervals"

    def __init__(self, profile: Profile | None = None):
        super().__init__(profile)
        self.api_key = self.profile.require("INTERVALS_API_KEY")
        self.athlete_id = self.profile.get("INTERVALS_ATHLETE_ID", "0")
        self.session.auth = ("API_KEY", self.api_key)

    def _identity(self) -> tuple[object, str | None]:
        me = self.athlete()
        return me.get("id"), me.get("name")

    # --- reading -----------------------------------------------------------

    def athlete(self):
        """Profile, including icu_ftp, icu_resting_hr, sportSettings and zones."""
        return self._get(f"/api/v1/athlete/{self.athlete_id}")

    def activities(self, oldest: str, newest: str):
        """Completed activities. oldest/newest are ISO dates, e.g. '2026-07-01'."""
        return self._get(
            f"/api/v1/athlete/{self.athlete_id}/activities",
            oldest=oldest,
            newest=newest,
        )

    def activity(self, activity_id: str):
        return self._get(f"/api/v1/activity/{activity_id}")

    def activity_intervals(self, activity_id: str):
        """Per-interval splits for one activity — actual watts/HR achieved per rep.

        This is what you compare against the prescription to judge execution.
        """
        return self._get(f"/api/v1/activity/{activity_id}/intervals")

    def wellness(self, oldest: str, newest: str):
        """Daily wellness rows: restingHR, hrv, sleep, weight, plus ctl/atl/rampRate."""
        return self._get(
            f"/api/v1/athlete/{self.athlete_id}/wellness",
            oldest=oldest,
            newest=newest,
        )

    def events(self, oldest: str, newest: str):
        """Planned workouts, notes etc. on the calendar."""
        return self._get(
            f"/api/v1/athlete/{self.athlete_id}/events",
            oldest=oldest,
            newest=newest,
        )

    # --- writing -----------------------------------------------------------

    def create_workouts(self, workouts: list[dict], upsert: bool = True):
        """Create or update planned workouts (or notes etc.) on the calendar.

        Each item is an EventEx dict — see docs/intervals-workouts.md for the
        `description` workout-text syntax and a worked example.

        If upsert=True (default), events with a matching external_id are updated
        instead of duplicated on repeat calls; external_id must be set for that
        item to match. Returns the list of created/updated Event objects.
        """
        return self._post(
            f"/api/v1/athlete/{self.athlete_id}/events/bulk",
            workouts,
            upsert=upsert,
            upsertOnUid=False,
            updatePlanApplied=False,
        )

    def create_workout(self, **event_fields):
        """Convenience wrapper around create_workouts for a single workout."""
        created = self.create_workouts([event_fields])
        if not created:
            raise RuntimeError("intervals.icu returned no created event")
        return created[0]

    def duplicate_events(self, event_ids: list[int], weeks_between: int, num_copies: int = 1):
        return self._post(
            f"/api/v1/athlete/{self.athlete_id}/duplicate-events",
            {"eventIds": event_ids, "weeksBetween": weeks_between, "numCopies": num_copies},
        )

    def delete_events(self, ids: list[int] | None = None, external_ids: list[str] | None = None):
        doomed = [{"id": i} for i in (ids or [])] + [{"external_id": e} for e in (external_ids or [])]
        return self._put(f"/api/v1/athlete/{self.athlete_id}/events/bulk-delete", doomed)

    def update_sport_settings(self, settings_id: int, **fields):
        """Patch one sport-settings row — `ftp`, `lthr`, `max_hr`, `indoor_ftp`, zones.

        Get the id from `athlete()["sportSettings"]`; each row covers a set of
        activity types. Only the fields you pass are changed.

        These values drive every zone intervals.icu displays and the TSS it models,
        so changing them is an explicit user action: it silently rescales the
        load history.
        """
        return self._put(
            f"/api/v1/athlete/{self.athlete_id}/sport-settings/{settings_id}", fields
        )
