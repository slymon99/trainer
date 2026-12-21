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


def test_bootstrap_discovers_multiple_profiles_without_silent_default(base, capsys):
    import os
    import stat

    from trainer.profiles import _bootstrap

    env = {
        "INTERVALS_API_KEY": "simon-iv-secret",
        "INTERVALS_ATHLETE_ID": "i111",
        "STRAVA_CLIENT_ID": "12345",
        "STRAVA_CLIENT_SECRET": "simon-st-secret",
        "HEVY_API_KEY": "simon-hv-secret",
        "DAD_INTERVALS_API_KEY": "dad-iv-secret",
        "DAD_INTERVALS_ATHLETE_ID": "i222",
    }
    assert _bootstrap(base=base, environ=env) == 0

    captured = capsys.readouterr()
    for secret in ("simon-iv-secret", "simon-st-secret", "simon-hv-secret", "dad-iv-secret"):
        assert secret not in captured.out
        assert secret not in captured.err

    # Multiple profiles must not silently activate a default.
    assert not (base / ACTIVE_FILE).exists()
    with pytest.raises(ConfigError, match="none active"):
        active_profile(base=base)

    simon = Profile.load("simon", base=base)
    dad = Profile.load("dad", base=base)
    assert simon.require("INTERVALS_API_KEY") == "simon-iv-secret"
    assert simon.get("INTERVALS_ATHLETE_ID", "0") == "i111"
    assert simon.require("HEVY_API_KEY") == "simon-hv-secret"

    assert dad.require("INTERVALS_API_KEY") == "dad-iv-secret"
    assert dad.get("INTERVALS_ATHLETE_ID", "0") == "i222"
    with pytest.raises(NotConfigured):
        dad.require("STRAVA_CLIENT_ID")
    with pytest.raises(NotConfigured):
        dad.require("HEVY_API_KEY")

    for profile in (simon, dad):
        assert stat.S_IMODE(os.stat(profile.env_path).st_mode) == 0o600


def test_bootstrap_all_prefixed_with_underscores_and_strava_tokens(base):
    import json

    from trainer.profiles import _bootstrap

    env = {
        "DAD_INTERVALS_API_KEY": "dad-key",
        "JOHN_DOE_INTERVALS_API_KEY": "john-key",
        "JOHN_DOE_STRAVA_ACCESS_TOKEN": "john-acc",
        "JOHN_DOE_STRAVA_REFRESH_TOKEN": "john-ref",
        "JOHN_DOE_STRAVA_EXPIRES_AT": "1700000000",
        "JOHN_DOE_HEVY_API_KEY": "john-hv",
    }
    assert _bootstrap(base=base, environ=env) == 0

    dad = Profile.load("dad", base=base)
    john = Profile.load("john_doe", base=base)
    assert dad.require("INTERVALS_API_KEY") == "dad-key"
    assert dad.get("INTERVALS_ATHLETE_ID", "0") == "0"
    assert not dad.strava_tokens.exists()

    assert john.require("INTERVALS_API_KEY") == "john-key"
    assert john.require("HEVY_API_KEY") == "john-hv"
    assert json.loads(john.strava_tokens.read_text()) == {
        "access_token": "john-acc",
        "refresh_token": "john-ref",
        "expires_at": 1700000000,
    }


def test_bootstrap_prefixed_overrides_unprefixed_for_default_profile(base):
    from trainer.profiles import _bootstrap

    env = {
        "INTERVALS_API_KEY": "old-key",
        "INTERVALS_ATHLETE_ID": "i111",
        "SIMON_INTERVALS_API_KEY": "new-key",
    }
    assert _bootstrap(base=base, environ=env) == 0

    simon = Profile.load("simon", base=base)
    assert simon.require("INTERVALS_API_KEY") == "new-key"
    assert simon.get("INTERVALS_ATHLETE_ID", "0") == "i111"


def test_bootstrap_single_named_profile_never_leaks_unprefixed_keys(base, capsys):
    from trainer.profiles import _bootstrap

    env = {"INTERVALS_API_KEY": "simon-only-key"}
    assert _bootstrap("dad", base=base, environ=env) == 0
    assert not (base / "dad").exists()
    assert not (base / "simon").exists()
    assert "DAD_INTERVALS_API_KEY" in capsys.readouterr().out

    env["DAD_INTERVALS_API_KEY"] = "dad-key"
    assert _bootstrap("dad", base=base, environ=env) == 0
    assert (base / "dad" / ".env").exists()
    assert not (base / "simon").exists()
    assert Profile.load("dad", base=base).require("INTERVALS_API_KEY") == "dad-key"


def test_bootstrap_default_profile_override_via_env_and_arg(base):
    from trainer.profiles import _bootstrap

    env = {"INTERVALS_API_KEY": "k1", "TRAINER_DEFAULT_PROFILE": "alex"}
    assert _bootstrap(base=base, environ=env) == 0
    assert Profile.load("alex", base=base).require("INTERVALS_API_KEY") == "k1"
    assert not (base / "simon").exists()

    assert _bootstrap(base=base, default_profile="sam", environ=env) == 0
    assert Profile.load("sam", base=base).require("INTERVALS_API_KEY") == "k1"


def test_bootstrap_ignores_blank_and_malformed_prefixed_vars(base):
    from trainer.profiles import _bootstrap

    env = {
        "DAD_INTERVALS_API_KEY": "   ",
        "_INTERVALS_API_KEY": "leading-underscore",
        "FOO__INTERVALS_API_KEY": "trailing-underscore",
        "DAD_STRAVA_EXPIRES_AT": "123456",
        "TRAINER_PROFILE": "dad",
    }
    assert _bootstrap(base=base, environ=env) == 0
    assert list(base.iterdir()) == []


def test_check_all_checks_every_profile_and_handles_empty(base, monkeypatch, capsys):
    from trainer import check

    # Empty profiles directory exits cleanly for automated environment setup.
    assert check.main(["--all"]) == 0
    assert "nothing to check" in capsys.readouterr().out

    make(base, "simon")
    make(base, "dad")

    seen: list[tuple[str, str]] = []

    def fake_intervals(profile, reset=False):
        seen.append((profile.name, "intervals"))
        return True

    def fake_strava(profile, reset=False):
        if profile.name == "dad":
            raise NotConfigured("no strava")
        seen.append((profile.name, "strava"))
        return True

    def fake_hevy(profile, reset=False):
        raise NotConfigured("no hevy")

    monkeypatch.setattr(
        check,
        "CHECKS",
        {"intervals": fake_intervals, "strava": fake_strava, "hevy": fake_hevy},
    )

    assert check.main(["--all"]) == 0
    assert seen == [("dad", "intervals"), ("simon", "intervals"), ("simon", "strava")]

    with pytest.raises(SystemExit):
        check.main(["--all", "--profile", "simon"])


def test_sync_all_syncs_every_profile_and_rejects_profile_combo(base, monkeypatch):
    from trainer import sync

    make(base, "simon")
    make(base, "dad")

    seen: list[str] = []

    def fake_sync(profile, steps, args):
        seen.append(profile.name)
        return profile.name == "dad"

    monkeypatch.setattr(sync, "_sync_profile", fake_sync)

    # Even when one profile stops early, the other still runs and exit status is 1.
    assert sync.main(["--all"]) == 1
    assert seen == ["dad", "simon"]

    with pytest.raises(SystemExit):
        sync.main(["--all", "--profile", "simon"])
