"""The optional YouTube login: when it is used, and the dialog around the sign-in window."""
from datetime import datetime, timezone
import stat
import sys
import time
from types import SimpleNamespace

import pytest

from sound_vault.ingest import youtube_auth
from sound_vault.ingest.download import YtDlpDownloader
from sound_vault.ingest.errors import humanize_failure

BOT = "ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies"
COOKIES = "# Netscape HTTP Cookie File\n\n#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t{ends}\tLOGIN_INFO\tsecret\n"


@pytest.fixture
def cookies(tmp_path, monkeypatch):
    path = tmp_path / "youtube.cookies.txt"
    monkeypatch.setenv("SOUND_VAULT_YOUTUBE_COOKIES", str(path))
    return path


def _save(path, ends=4_000_000_000):
    path.write_text(COOKIES.format(ends=ends))


def test_session_state_comes_from_the_file(cookies):
    assert not youtube_auth.connection_status().connected
    _save(cookies, ends=2_000_000_000)
    before, after = (datetime.fromtimestamp(t, tz=timezone.utc) for t in (1_999_000_000, 2_000_000_001))
    assert youtube_auth.connection_status(now=before).days_left == 11
    assert "expired" in youtube_auth.connection_status(now=after).reason
    _save(cookies, ends=0)
    assert youtube_auth.connection_status().connected
    cookies.write_text("not a cookie file")
    assert not youtube_auth.connection_status().connected
    assert youtube_auth.disconnect() and not cookies.exists()


def _downloader(answers, seen):
    def extract(url, opts):
        seen.append(opts.get("cookiefile"))
        answer = answers.pop(0)
        if isinstance(answer, str):
            raise RuntimeError(answer)
        with open(opts["outtmpl"].replace("%(ext)s", "m4a"), "wb") as out:
            out.write(b"audio")
        return answer

    return YtDlpDownloader(extract=extract, probe_audio=lambda path: True)


def test_a_cookie_file_from_chrome_is_read(cookies):
    # yt-dlp copies Chrome's expiry as it is: microseconds since 1601.
    _save(cookies, ends=13_473_030_293_482_853)
    status = youtube_auth.connection_status(now=datetime(2026, 12, 27, tzinfo=timezone.utc))
    assert status.connected and status.expires_at.date().isoformat() == "2027-12-11" and status.days_left == 349
    _save(cookies, ends=10**30)
    assert youtube_auth.connection_status().connected


def test_the_login_is_used_only_when_youtube_asks(cookies, tmp_path):
    def run(*answers):
        seen = []
        result = _downloader(list(answers), seen).download("https://youtu.be/abc", dest_dir=tmp_path / "out", basename="a")
        return result, seen

    result, seen = run(BOT)
    assert not result.ok and seen == [None]  # no login saved
    assert "Connect YouTube" in humanize_failure(result.error).short
    _save(cookies)
    cookies.chmod(0o644)
    result, seen = run(BOT, {"title": "t"})
    assert result.ok and seen == [None, str(cookies)]
    assert stat.S_IMODE(cookies.stat().st_mode) == 0o600
    result, seen = run({"title": "t"})
    assert result.ok and seen == [None]
    result, seen = run("ERROR: [youtube] abc: Video unavailable")
    assert not result.ok and seen == [None]
    result, seen = run(BOT, BOT)
    assert not result.ok and youtube_auth.wants_login(result.error)


def test_other_sites_never_get_the_youtube_login():
    assert not youtube_auth.wants_login("ERROR: [Instagram] x: login required, are you not a bot")
    assert youtube_auth.wants_login("ERROR: [youtube] x: Sign in to confirm your age.")


def test_ytdlp_accepts_the_saved_file_and_the_node_that_we_ship(cookies):
    yt_dlp = pytest.importorskip("yt_dlp")
    from sound_vault.ingest.download import JS_RUNTIMES

    _save(cookies)
    with yt_dlp.YoutubeDL({"quiet": True, "cookiefile": str(cookies), "js_runtimes": JS_RUNTIMES}) as ydl:
        assert [c.name for c in ydl.cookiejar] == ["LOGIN_INFO"]
        assert "node" in ydl.params["js_runtimes"]


def _run_dialog(monkeypatch, tmp_path, script):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    from sound_vault.ui import desktop

    app = QApplication.instance() or QApplication([])
    fake = tmp_path / "login.py"
    fake.write_text(script)
    monkeypatch.setattr(youtube_auth, "chromium_installed", lambda: True)
    monkeypatch.setattr(youtube_auth, "login_command", lambda: [sys.executable, str(fake), str(youtube_auth.state_path())])
    dialog = desktop.YouTubeConnectDialog()
    dialog.show()

    def until(condition):
        end = time.monotonic() + 10
        while not condition() and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)
        assert condition()

    return dialog, until


def test_dialog_connects(cookies, monkeypatch, tmp_path):
    save = f"import sys\nopen(sys.argv[1], 'w').write({COOKIES.format(ends=4_000_000_000)!r})\n"
    dialog, until = _run_dialog(monkeypatch, tmp_path, save)
    dialog.start_login()
    until(lambda: dialog._worker is None)
    assert "YouTube connected" in dialog.detail.text() and dialog.disconnect_btn.isEnabled()
    dialog.done(0)


def test_dialog_can_be_cancelled_and_closed_while_the_window_is_open(cookies, monkeypatch, tmp_path):
    dialog, until = _run_dialog(monkeypatch, tmp_path, "import time\ntime.sleep(60)\n")
    dialog.start_login()
    assert dialog.connect_btn.text() == "Cancel"
    until(lambda: dialog._worker._process is not None)
    dialog.connect_btn.click()
    until(lambda: dialog._worker is None)
    assert dialog.connect_btn.text().startswith("Connect YouTube")
    dialog.start_login()
    worker = dialog._worker
    until(lambda: worker._process is not None)
    dialog.done(0)
    assert worker._process.poll() is not None


def test_a_failed_import_leads_to_the_login(window, monkeypatch):
    from sound_vault.ui import desktop

    shown = []

    class Box:
        Icon, ButtonRole = desktop.QMessageBox.Icon, desktop.QMessageBox.ButtonRole

        def __init__(self, _parent):
            self.first = None

        def setIcon(self, _icon): ...

        def setWindowTitle(self, title):
            shown.append(title)

        def setText(self, _text): ...

        def addButton(self, text, _role):
            self.first = self.first or text
            return text

        def exec(self): ...

        def clickedButton(self):
            return self.first

    monkeypatch.setattr(desktop, "QMessageBox", Box)
    monkeypatch.setattr(window, "open_youtube_connect", lambda: shown.append("opened"))
    window._on_import_finished([SimpleNamespace(status="failed", url="https://youtu.be/abc", reason=BOT)], None)
    assert shown == ["YouTube wants a login", "opened"]
