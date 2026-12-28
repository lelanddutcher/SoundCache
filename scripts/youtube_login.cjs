#!/usr/bin/env node
/**
 * YouTube sign-in. Opens a plain browser window on Google's own sign-in page, waits until the
 * user is signed in, and saves the youtube.com cookies in the cookies.txt format of yt-dlp.
 *
 * Google refuses a sign-in in a window that a program controls ("This browser or app may not be
 * secure"). So nothing controls this one: we only look whether the sign-in cookies have arrived
 * in its profile, by name (the values are encrypted). The browser writes them within 30 seconds.
 * Then the window closes, a hidden browser reads the profile, and the profile is deleted.
 * Only youtube.com cookies are kept, not the ones of the Google account.
 *
 * YouTube replaces the cookies of an open page all the time, which would end the saved session.
 * That is why the sign-in ends on /robots.txt, a page without scripts.
 *
 * Usage: node youtube_login.cjs <out_cookies.txt> [sign-in page] [cookie domain]
 * Exit:  0 = saved   2 = bad usage   5 = error   6 = closed or stopped first   7 = timed out
 */
"use strict";
const fs = require("fs");
const os = require("os");
const path = require("path");
const { spawn } = require("child_process");
process.removeAllListeners("warning"); // node:sqlite calls itself experimental
const { DatabaseSync } = require("node:sqlite");
const { chromium } = require("playwright");

const OUT = process.argv[2];
const NEXT = "https://www.youtube.com/signin?action_handle_signin=true&app=desktop&next=%2Frobots.txt";
const LOGIN_URL =
  process.argv[3] || `https://accounts.google.com/ServiceLogin?service=youtube&continue=${encodeURIComponent(NEXT)}`;
const DOMAIN = process.argv[4] || "youtube.com";
const TIMEOUT_MS = 10 * 60 * 1000; // two-step sign-in takes a while
const ARGS = [
  // As in tiktok_login.cjs: no microphone or camera request, and no speech engine (it can hang).
  "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
  "--disable-speech-api", "--disable-speech-synthesis-api", "--mute-audio",
  "--no-first-run", "--no-default-browser-check",
  // The profile lives for a minute: no question for the user's keychain. Both browsers need it.
  "--use-mock-keychain", "--password-store=basic",
];

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const ours = (domain) => domain.replace(/^\./, "") === DOMAIN || domain.endsWith(`.${DOMAIN}`);

function signedIn(profile) {
  for (const file of ["Default/Cookies", "Default/Network/Cookies"]) {
    let db;
    try {
      db = new DatabaseSync(path.join(profile, file), { readOnly: true });
      const rows = db.prepare("SELECT host_key FROM cookies WHERE name = 'LOGIN_INFO'").all();
      if (rows.some((row) => ours(row.host_key))) return true;
    } catch {
      /* not there yet, or being written */
    } finally {
      if (db) db.close();
    }
  }
  return false;
}

function cookiesTxt(cookies) {
  const lines = cookies.map((c) =>
    [
      (c.httpOnly ? "#HttpOnly_" : "") + c.domain, c.domain.startsWith(".") ? "TRUE" : "FALSE", c.path,
      c.secure ? "TRUE" : "FALSE", c.expires > 0 ? Math.floor(c.expires) : 0, c.name, c.value,
    ].join("\t")
  );
  return `# Netscape HTTP Cookie File\n# Sound Cache: YouTube session. Keep it private.\n\n${lines.join("\n")}\n`;
}

(async () => {
  if (!OUT) {
    console.error("usage: youtube_login.cjs <out_cookies.txt>");
    process.exit(2);
  }
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "sound-cache-youtube-")); // readable by this user only
  let browser = null;
  let gone = false;
  const finish = async (code) => {
    if (browser && !gone) browser.kill("SIGKILL");
    for (let i = 0; i < 20 && browser && !gone; i++) await wait(100);
    fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
    process.exit(code);
  };
  for (const signal of ["SIGTERM", "SIGINT", "SIGHUP"]) process.on(signal, () => finish(6));
  try {
    browser = spawn(chromium.executablePath(), [...ARGS, `--user-data-dir=${profile}`, LOGIN_URL], { stdio: "ignore" });
    let failed = null;
    browser.on("error", (error) => ((failed = error), (gone = true)));
    browser.on("exit", () => (gone = true));
    console.error("login window open");
    const end = Date.now() + TIMEOUT_MS;
    while (!gone && Date.now() < end && !signedIn(profile)) await wait(1000);
    if (failed) throw failed;
    if (!signedIn(profile)) return await finish(gone ? 6 : 7);
    await wait(1000);
    if (!gone) browser.kill("SIGTERM"); // a normal quit: it writes the last cookies
    for (let i = 0; i < 100 && !gone; i++) await wait(100);

    const context = await chromium.launchPersistentContext(profile, {
      headless: true, executablePath: chromium.executablePath(), chromiumSandbox: true, args: ARGS,
    });
    const cookies = (await context.cookies()).filter((c) => ours(c.domain));
    await context.close();
    if (!cookies.some((c) => c.name === "LOGIN_INFO")) throw new Error("the sign-in could not be read");
    fs.mkdirSync(path.dirname(OUT), { recursive: true, mode: 0o700 });
    const part = `${OUT}.part`;
    fs.rmSync(part, { force: true });
    fs.writeFileSync(part, cookiesTxt(cookies), { mode: 0o600 });
    fs.renameSync(part, OUT);
    console.error("saved session");
    await finish(0);
  } catch (error) {
    console.error("login error:", (error && error.message) || String(error));
    await finish(5);
  }
})();
