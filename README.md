<div align="center">

![Sound Cache](docs/images/banner.png)

Sound Cache is a free Mac app that saves sounds from TikTok, Instagram and YouTube into a searchable folder on your Mac.

[soundcache.io](https://soundcache.io) &nbsp;·&nbsp; [Get a sound in the browser](https://soundcache.io/get/) &nbsp;·&nbsp; [Download the latest release](https://github.com/lelanddutcher/SoundCache/releases/latest) &nbsp;·&nbsp; [Pair your iPhone](https://soundcache.io/shortcut/)

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/images/demo-still.webp">
  <img src="docs/images/demo.webp" width="900" alt="A sound is shared from an iPhone and appears in Sound Cache. The library is searched by a lyric, then by a creator, and sorted by most used. Sounds are dragged into collections, and one is dragged onto a video timeline.">
</picture>

<sub>The app screens are real, with made-up songs. The phone and timeline are drawn.</sub>

</div>

Needs an Apple Silicon Mac with macOS 13 or later. The app is signed and notarized by Apple.

## Why

A favorite on TikTok is a bookmark. The sound can still be deleted or go private. Sound Cache saves the audio file to a folder you choose, so you still have it when the post is gone.

I built it for editing. You find the sound by the words in it and drag it into your timeline.

## How to get started

1. **Download the app.** Get it from [Releases](https://github.com/lelanddutcher/SoundCache/releases/latest) and drag it to Applications.
2. **Connect TikTok.** Open **Settings**, click **Connect TikTok** and log in. Any account works. You need this to save TikTok sounds.
3. **Pair your iPhone.** In **Settings**, click **Create pairing code**, then **Pair iPhone**. Scan the QR code and add the shortcut.

Then, in TikTok, tap the spinning disc to open the sound. Tap **Share**, then **More**, then **Save to Sound Cache**. Your Mac downloads it while the app is open.

On the Mac you can also press **Command-L** and paste a link.

If you paired before November 2026, create a new pairing code and scan the new QR code.

## What it does

- Saves each sound as an audio file with its title, creator, artwork and transcript.
- Transcribes speech and lyrics on your Mac, so you can search by the words.
- Searches title, artist, tags and music ID too.
- Sorts by most used, recently cached, title or BPM (beats per minute).
- Shows a waveform for each sound. Click anywhere on it to play from there.
- Names the song in a sound with Shazam, shows where your clip starts in it, and links to Apple Music, Spotify, YouTube and SoundCloud. Needs macOS 14.
- Finds copies by comparing the sound itself, also when their names differ. You choose which one to keep. Needs macOS 14.
- Shows a code that opens a sound on your phone, ready to use in TikTok, Instagram or YouTube.
- Groups sounds into Favorites and sorting bins (your own collections).
- Lets you drag a sound into Premiere Pro, DaVinci Resolve or CapCut.
- Keeps everything as normal files that you can open in Finder.

![Sound Cache library: a list of sounds with artwork, waveforms, length, BPM and use counts](docs/images/app-library.png)

## Where it works

| Site | In the browser ([soundcache.io/get](https://soundcache.io/get/)) | In the Mac app |
| --- | --- | --- |
| TikTok | Video posts, photo posts and short links | The same links, plus sound pages. It can trace a video back to the full sound it used. |
| Instagram | No | Audio from public Reels and video posts |
| YouTube | No | Videos and Shorts. YouTube asks some networks to sign in first. Then connect an account in the **Vault** menu. |

The browser tool works on iPhone, Android and computers. It gives you files for creators' own sounds. For commercial songs it gives you Spotify and Apple Music links.

## Privacy

Your sounds, notes, and TikTok and YouTube logins stay on your Mac. There is no Sound Cache account.

**Phone sharing.** Your iPhone sends a link to a small server, called the relay. It never sends audio.

- The relay stores the link, where it came from and any note sent with it.
- It deletes them when your Mac picks them up. A link that is not picked up expires after 30 days.
- It stores your pairing code only as a hash (a scrambled form). The pairing expires after 30 days without your Mac checking in.

**Shazam.** When you ask for the name of a song, Shazam, a service of Apple, gets a sound print of a few seconds. It does not get the audio. Naming the whole library is off unless you turn on **Name songs with Shazam** in **Settings**. Finding copies happens on your Mac and sends nothing.

**Leaderboard. This is off unless you turn it on.** If you turn it on, the app sends the ID, platform, title and artist of each sound you save to a public "most saved" list. The server keeps these with the time of the save. It sends no account, file path or pairing code. The setting is **Share my saves on the public leaderboard**, in **Settings**. In version 0.5.0 and earlier it was on unless you turned it off.

The app also checks soundcache.io for updates. It downloads speech models from Hugging Face the first time it needs them.

[Privacy policy](https://soundcache.io/privacy/) &nbsp;·&nbsp; [Terms of use](https://soundcache.io/terms/)

## Questions

**Is it free?**
Yes. It is free and open source under the MIT license.

**Is there a Windows or Android app?**
No, the app is only for Mac. The [browser tool](https://soundcache.io/get/) works on Windows and Android.

**Why does it need my TikTok login?**
TikTok only shows sound pages to people who are logged in. The login is stored on your Mac.

**Why would I connect YouTube?**
YouTube asks some networks to sign in before it plays anything. If your imports fail with that message, connect a spare account: YouTube can limit an account that is used for downloads. The login is stored on your Mac and used only when YouTube asks for it.

**Can I use a saved sound in my own video?**
Saving a file does not give you permission to publish it. Ask the creator or license the track first.

**Can I move my library to another drive?**
Yes. Sounds are normal files with a `metadata.json` next to each one. The search index can be rebuilt from them.

## Run it from source

```bash
# 1. External tools. TikTok sound capture drives a real browser via Playwright;
#    yt-dlp and ffmpeg handle download and transcode.
brew install node ffmpeg yt-dlp           # macOS (use your package manager elsewhere)
npm install                               # installs Playwright into ./node_modules
npx playwright install chromium           # one-time browser download

# 2. Python app (Python 3.11 or later).
python -m venv ~/venvs/sound-cache && source ~/venvs/sound-cache/bin/activate
pip install -e ".[gui,ingest]"            # GUI + on-device transcription + yt-dlp
sound-vault                               # launch the desktop app
# in-app: Settings -> Create pairing code -> Pair iPhone -> Connect TikTok
```

Song names and the search for copies need one more step on macOS 14 or later: run
`packaging/build_songid.sh`. The search for copies then works. Song names work only in the
released app, because Apple ties Shazam to our App ID. To use Shazam in your own version, make an
App ID with the ShazamKit service in your Apple Developer account and put it in
`native/songid/Info.plist`.

> **You need an active TikTok session.** TikTok serves a sound's audio only to a
> logged-in browser. Run **Connect TikTok** once. The app keeps the login on your
> machine and never uploads it. Without Node, Playwright and Chromium the app still
> runs, but TikTok sound capture is off. The app tells you what is missing.

**Apple Silicon note.** The transcription engines are native arm64 packages. Launch the app natively, not under Rosetta, so they can use the GPU. The app warns you if it is running under Rosetta.

Tests:

```bash
pip install -e ".[dev]"
SOUND_VAULT_DISABLE_RELAY_POLL=1 SOUND_VAULT_DISABLE_TRANSCRIBE=1 pytest -q
```

## License

[MIT](LICENSE). Use Sound Cache for sounds you are allowed to use. Respect creators' rights and each platform's terms.

---

[![As seen on Open Source Alternatives](https://www.opensourcealternatives.to/badge-osa.svg)](https://www.opensourcealternatives.to)
