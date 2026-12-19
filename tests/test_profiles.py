"""Which athlete a process works for — getting this wrong writes to someone else's calendar."""

import pytest

from trainer import config, identity
from trainer.config import (
    ACTIVE_FILE,
    ENV_VAR,
    ConfigError,
    NotConfigured,
    Profile,
    active_profile,
)


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr(config, "PROFILES", tmp_path)
    return tmp_path


def make(base, name, env="INTERVALS_API_KEY=key-" + "{name}\n"):
    (base / name).mkdir()
    (base / name / ".env").write_text(env.format(name=name))


def test_only_profile_is_used_without_being_asked(base, capsys):
    make(base, "simon")
    assert active_profile().name == "simon"
    # Resolving a profile is pure — no stderr side effects.
    assert capsys.readouterr().err == ""


def test_several_profiles_and_none_chosen_refuses(base):
    make(base, "simon")
    make(base, "sabrina")
    with pytest.raises(ConfigError, match="none active"):
        active_profile()


def test_precedence_flag_then_env_then_file(base, monkeypatch):
    for name in ("simon", "sabrina", "alex"):
        make(base, name)
    (base / ACTIVE_FILE).write_text("alex\n")
    assert active_profile().name == "alex"

    monkeypatch.setenv(ENV_VAR, "sabrina")
    assert active_profile().name == "sabrina"

    assert active_profile("simon").name == "simon"


def test_unknown_profile_is_an_error_not_a_fallback(base, monkeypatch):
    make(base, "simon")
    monkeypatch.setenv(ENV_VAR, "simno")
    with pytest.raises(ConfigError, match="No profile 'simno'"):
        active_profile()


def test_credentials_come_from_the_profile_not_the_shell(base, monkeypatch):
    make(base, "sabrina", env="")
    monkeypatch.setenv("INTERVALS_API_KEY", "simons-key")
    profile = Profile.load("sabrina", base=base)
    with pytest.raises(NotConfigured, match="not set for profile 'sabrina'"):
        profile.require("INTERVALS_API_KEY")


def test_profiles_get_separate_data_dirs(base):
    make(base, "simon")
    make(base, "sabrina")
    a, b = Profile.load("simon", base=base), Profile.load("sabrina", base=base)
    assert a.warehouse != b.warehouse and a.raw != b.raw
    assert a.warehouse.suffix == ".duckdb"
    assert a.require("INTERVALS_API_KEY") == "key-simon"


def test_write_refused_when_key_belongs_to_someone_else(base):
    make(base, "sabrina")
    profile = Profile.load("sabrina", base=base)
    identity.record(profile, "intervals", "i222", "Sabrina")

    identity.confirm(profile, "intervals", "i222", "Sabrina")  # matches — fine
    with pytest.raises(identity.WrongAthlete, match="belongs to Simon"):
        identity.confirm(profile, "intervals", "i111", "Simon")


def test_write_refused_when_no_identity_recorded(base):
    make(base, "sabrina")
    with pytest.raises(identity.WrongAthlete, match="pixi run check intervals"):
        identity.confirm(Profile.load("sabrina", base=base), "intervals", "i222", "Sabrina")


def test_check_cannot_quietly_replace_a_recorded_account(base):
    """Re-running check after a key mix-up must not launder the wrong account into the record."""
    make(base, "sabrina")
    profile = Profile.load("sabrina", base=base)
    identity.record(profile, "intervals", "i222", "Sabrina")

    with pytest.raises(identity.WrongAthlete, match="--reset-identity"):
        identity.record(profile, "intervals", "i111", "Simon")
    identity.confirm(profile, "intervals", "i222", "Sabrina")  # record untouched

    identity.record(profile, "intervals", "i111", "Simon", reset=True)
    identity.confirm(profile, "intervals", "i111", "Simon")


def test_claimed_by_detects_shared_account_without_loading_other_envs(base):
    make(base, "simon")
    make(base, "sabrina")
    identity.record(Profile.load("simon", base=base), "intervals", "i111", "Simon")
    identity.record(Profile.load("sabrina", base=base), "intervals", "i111", "Simon")

    assert identity.claimed_by("intervals", "i111", exclude="sabrina", base=base) == ["simon"]
    assert identity.claimed_by("intervals", "i999", exclude="sabrina", base=base) == []


def test_bootstrap_writes_env_and_strava_tokens_for_simon(base, capsys):
    import json

    from trainer.profiles import _bootstrap

    env = {
        "INTERVALS_API_KEY": "iv-secret",
        "INTERVALS_ATHLETE_ID": "i999",
        "STRAVA_CLIENT_ID": "12345",
        "STRAVA_CLIENT_SECRET": "st-secret",
        "STRAVA_ACCESS_TOKEN": "acc-tok",
        "STRAVA_REFRESH_TOKEN": "ref-tok",
        "HEVY_API_KEY": "hv-secret",
    }
    assert _bootstrap(base=base, environ=env) == 0

    out = capsys.readouterr().out
    for secret in ("iv-secret", "st-secret", "acc-tok", "ref-tok", "hv-secret"):
        assert secret not in out

    profile = active_profile(base=base)
    assert profile.name == "simon"
    assert profile.require("INTERVALS_API_KEY") == "iv-secret"
    assert profile.get("INTERVALS_ATHLETE_ID", "0") == "i999"
    assert profile.require("STRAVA_CLIENT_ID") == "12345"
    assert profile.require("STRAVA_CLIENT_SECRET") == "st-secret"
    assert profile.require("HEVY_API_KEY") == "hv-secret"

    tokens = json.loads(profile.strava_tokens.read_text())
    assert tokens == {"access_token": "acc-tok", "refresh_token": "ref-tok", "expires_at": 0}


def test_bootstrap_preserves_refreshed_tokens_unless_forced(base):
    import json

    from trainer.profiles import _bootstrap

    env = {"STRAVA_ACCESS_TOKEN": "old-acc", "STRAVA_REFRESH_TOKEN": "old-ref"}
    assert _bootstrap(base=base, environ=env) == 0

    tokens_path = base / "simon" / "strava_tokens.json"
    tokens_path.write_text(json.dumps({"access_token": "new-acc", "refresh_token": "new-ref", "expires_at": 9999999999}))

    assert _bootstrap(base=base, environ=env) == 0
    assert json.loads(tokens_path.read_text())["access_token"] == "new-acc"

    assert _bootstrap(base=base, force=True, environ=env) == 0
    assert json.loads(tokens_path.read_text()) == {
        "access_token": "old-acc",
        "refresh_token": "old-ref",
        "expires_at": 0,
    }


def test_bootstrap_is_noop_when_no_env_vars_set(base):
    from trainer.profiles import _bootstrap

    assert _bootstrap(base=base, environ={}) == 0
    assert not (base / "simon").exists()
