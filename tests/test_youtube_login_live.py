"""Live check of the YouTube sign-in's last step, against youtube.com itself.

After the Google sign-in, YouTube's /signin page goes on to the address in `next`. For an
address it does not accept, it shows "Oops… Invalid url forwarding parameter" and saves no
login (0.6.0 sent it to /robots.txt). This opens that step in a hidden browser.

It needs the network and the Playwright browser, so it runs only with SOUND_CACHE_LIVE=1.
Run it before every release:  SOUND_CACHE_LIVE=1 pytest tests/test_youtube_login_live.py
"""
import os
import shutil
import subprocess

import pytest

from sound_vault.ingest import youtube_auth

pytestmark = pytest.mark.skipif(os.getenv("SOUND_CACHE_LIVE") != "1", reason="live: set SOUND_CACHE_LIVE=1")


def test_youtube_accepts_the_return_address_of_the_sign_in():
    if not shutil.which("node") or not youtube_auth.chromium_installed():
        pytest.skip("needs node and the Playwright browser")
    command = youtube_auth.login_command()[:2] + ["--check"]
    result = subprocess.run(command, cwd=youtube_auth.project_cwd(), capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
