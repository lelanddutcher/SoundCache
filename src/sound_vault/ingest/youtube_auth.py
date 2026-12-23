"""The optional YouTube session that yt-dlp uses when YouTube asks for a login.

YouTube answers some networks with "Sign in to confirm you're not a bot", on its own site as well.
A signed-in session gets past that. The user signs in on Google's own page in a plain browser
window (``scripts/youtube_login.cjs``). Sound Cache never sees the password. It keeps only the
youtube.com cookies, on this Mac, readable by this user, and uses them only after YouTube has
refused to answer without a login.
"""
from __future__ import annotations

from datetime import datetime, timezone
from http.cookiejar import LoadError, MozillaCookieJar
import os
from pathlib import Path

from sound_vault.ingest import tiktok_auth
from sound_vault.ingest.tiktok_auth import SessionStatus
from sound_vault.settings import user_data_dir

project_cwd = tiktok_auth.project_cwd
chromium_installed = tiktok_auth.chromium_installed
chromium_install_command = tiktok_auth.chromium_install_command

# YouTube's words for "log in first": the bot check, and videos with an age limit.
_LOGIN_WORDS = ("not a bot", "confirm your age")


def wants_login(error: str) -> bool:
    text = (error or "").lower()
    return "youtube" in text and any(words in text for words in _LOGIN_WORDS)


def state_path() -> Path:
    override = os.getenv("SOUND_VAULT_YOUTUBE_COOKIES")
    return Path(override).expanduser() if override else user_data_dir() / "youtube.cookies.txt"


def login_command(*, out_path: Path | None = None) -> list[str]:
    return ["node", str(project_cwd() / "scripts" / "youtube_login.cjs"), str(out_path or state_path())]


def connection_status(path: Path | None = None, *, now: datetime | None = None) -> SessionStatus:
    """Whether there is a session and when it ends. It reads only the local file, so it can't see
    that Google ended the session early; the next download then says so."""
    path = path or state_path()
    now = now or datetime.now(timezone.utc)
    if not path.exists():
        return SessionStatus(False, None, None, "Not connected. Most networks don't need it.")
    try:
        jar = MozillaCookieJar(str(path))
        jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, LoadError, ValueError):
        return SessionStatus(False, None, None, "Saved login is unreadable. Connect again.")
    login = next((c for c in jar if c.name == "LOGIN_INFO" and c.value), None)
    if login is None:
        return SessionStatus(False, None, None, "Saved login is not complete. Connect again.")
    if not login.expires:
        return SessionStatus(True, None, None, "YouTube session active.")
    ends = datetime.fromtimestamp(login.expires, tz=timezone.utc)
    if ends <= now:
        return SessionStatus(False, ends, 0, "YouTube session expired. Connect again.")
    return SessionStatus(True, ends, (ends - now).days, "YouTube session active.")


def is_valid_state_file(path: Path) -> bool:
    return connection_status(path).connected


def harden_state_file(path: Path | None = None) -> None:
    tiktok_auth.harden_state_file(path or state_path())


def disconnect(path: Path | None = None) -> bool:
    return tiktok_auth.disconnect(path or state_path())
