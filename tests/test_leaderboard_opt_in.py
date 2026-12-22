"""The privacy policy says the leaderboard is off until the user turns it on."""
import json

from sound_vault.settings import AppSettings


def _settings(tmp_path):
    return AppSettings(tmp_path / "settings.json")


def test_leaderboard_is_off_until_turned_on(tmp_path):
    settings = _settings(tmp_path)
    assert settings.telemetry_enabled() is False
    settings.set_telemetry_enabled(True)
    assert _settings(tmp_path).telemetry_enabled() is True


def test_a_value_stored_by_the_old_default_is_not_a_choice(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"telemetry_enabled": True}))
    assert _settings(tmp_path).telemetry_enabled() is False
