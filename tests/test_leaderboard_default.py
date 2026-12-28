"""Leaderboard sharing is on by default, and a user who turned it off stays off."""
import json

import pytest

from sound_vault.settings import AppSettings


def _settings(tmp_path):
    return AppSettings(tmp_path / "settings.json")


def test_leaderboard_is_on_until_turned_off(tmp_path):
    settings = _settings(tmp_path)
    assert settings.telemetry_enabled() is True
    settings.set_telemetry_enabled(False)
    assert _settings(tmp_path).telemetry_enabled() is False


@pytest.mark.parametrize(
    ("stored", "shares"),
    [
        ({"telemetry_enabled": True}, True),
        ({"telemetry_enabled": False}, False),  # turned off in 0.5.0 or earlier
        ({"leaderboard_opt_in": False}, False),  # saved as off in 0.5.1
        ({"telemetry_enabled": True, "leaderboard_opt_in": False}, False),
        ({"telemetry_enabled": False, "leaderboard_opt_in": True}, True),
    ],
)
def test_the_latest_stored_choice_wins(tmp_path, stored, shares):
    (tmp_path / "settings.json").write_text(json.dumps(stored))
    assert _settings(tmp_path).telemetry_enabled() is shares
