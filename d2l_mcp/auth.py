"""login + session handling

why a real browser: western uses microsoft sso + duo mfa, so there's no way to log in with just
a username/password from code. u log in like normal in a playwright browser whose profile lives on
disk (~/.d2l-mcp/browser-profile). we copy the d2l session cookies out of it into cookies.json and
the mcp server sends those w/ every (GET-only) api request.

why sessions "expire": d2l's own cookies (d2lSessionVal / d2lSecureSessionVal) are browser-session
cookies that d2l kills server-side after a few hours. but the PROFILE also holds microsoft's
"stay signed in" cookie (ESTSAUTHPERSISTENT, ~90 days) and duo's "remember this device" cookies.
so when d2l's session dies we reopen the profile headless, visit /d2l/home, and sso logs us back in
w/o any clicks = a fresh d2l session. only when microsoft/duo actually want u again do u need a window.
"""
import asyncio
import json
import os
import shlex
import sys
import time
from pathlib import Path

import httpx

from . import config

PROJECT_DIR = Path(__file__).resolve().parents[1]
LOGIN_CMD = f"cd {shlex.quote(str(PROJECT_DIR))} && uv run d2l-mcp-login"
WHOAMI = "/d2l/api/lp/1.0/users/whoami"  # GET, always allowed for a logged-in user

# what to tell the user whenever they need to (re)login. claude sees this + can call the tool itself
LOGIN_HINT = (
    "use the login_to_owl tool (opens a browser window to sign in), or run this in a terminal:\n"
    f"    {LOGIN_CMD}"
)
EXPIRED_MSG = (
    "OWL session expired, and refreshing it silently from the saved browser profile didn't work "
    f"(Microsoft/Duo want you to sign in again). {LOGIN_HINT}"
)

LOGIN_TIMEOUT = 5 * 60    # how long the visible window waits for u (slow mfa)
REFRESH_TIMEOUT = 25      # silent refresh: sso redirects take a few secs. longer = it's waiting on a human
REFRESH_COOLDOWN = 120    # after a failed silent refresh don't retry for 2 min (each try launches a browser)


class NotLoggedIn(Exception):
    """no cookie file yet — u gotta log in"""


class LoginFailed(Exception):
    """timed out waiting for u to finish logging in"""


def log(msg: str) -> None:
    # stderr, NOT print(): when running as the mcp server, stdout IS the connection to claude
    print(msg, file=sys.stderr, flush=True)


def load_cookies() -> dict[str, str]:
    # cookies.json is just {name: value}, written by _save_cookies() below
    if not config.COOKIE_FILE.exists():
        raise NotLoggedIn(f"not logged in to OWL yet. {LOGIN_HINT}")
    return json.loads(config.COOKIE_FILE.read_text())


async def check_session() -> bool | None:
    """True = cookies.json holds a live d2l session, False = expired, None = never logged in.
    one GET to whoami. network errors propagate (offline != expired)"""
    try:
        cookies = load_cookies()
    except NotLoggedIn:
        return None
    async with httpx.AsyncClient(base_url=config.BASE_URL, cookies=cookies, timeout=20) as http:
        r = await http.get(WHOAMI)
    return r.status_code == 200


# ---------- browser profile plumbing ----------

# one browser on the profile at a time (chromium locks user_data_dir). login + refresh both take it
_profile_lock = asyncio.Lock()
_refresh_task: asyncio.Task | None = None
_login_running = False
_last_failed_refresh = 0.0


async def _open_profile(p, headless: bool):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    return await p.chromium.launch_persistent_context(
        str(config.BROWSER_PROFILE),
        headless=headless,
        # headless: run the full chromium in new-headless mode (not the separate headless-shell build),
        # so it reads the exact same profile the visible login window wrote
        channel="chromium" if headless else None,
    )


async def _wait_for_session(ctx, seconds: float, poll: float) -> bool:
    # can't just wait for the url to be /d2l/home: when logged out, d2l serves a 200 page AT
    # /d2l/home that js-redirects to /d2l/login. instead poll whoami until the session is real
    whoami = config.BASE_URL + WHOAMI
    deadline = time.monotonic() + seconds
    while True:
        try:
            r = await ctx.request.get(whoami, max_redirects=0)
            if r.ok:
                return True
        except Exception:
            pass  # page mid-navigation / network blip, just try again
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(poll)


async def _save_cookies(ctx) -> None:
    # only cookies for the brightspace domain (skip microsoft's etc — those stay in the profile)
    jar = {c["name"]: c["value"] for c in await ctx.cookies(config.BASE_URL)}
    if "d2lSessionVal" not in jar:
        log("⚠️  didn't see d2lSessionVal — login might not have worked. saving anyway.")
    # write to a temp file (owner-only) then swap it in, so a reader never sees half a file
    tmp = config.COOKIE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(jar, indent=2))
    tmp.chmod(0o600)  # cookies = ur login. only u should be able to read this file
    os.replace(tmp, config.COOKIE_FILE)


async def _refresh_once() -> bool:
    from playwright.async_api import async_playwright

    async with _profile_lock, async_playwright() as p:
        ctx = await _open_profile(p, headless=True)
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            # headless chromium says "HeadlessChrome" in its user agent; some sso pages treat that as a
            # different/unsupported browser. present as the normal chrome the profile was made with
            ua = await page.evaluate("navigator.userAgent")
            cdp = await ctx.new_cdp_session(page)
            await cdp.send("Network.setUserAgentOverride", {"userAgent": ua.replace("HeadlessChrome", "Chrome")})
            try:
                await page.goto(f"{config.BASE_URL}/d2l/home", timeout=REFRESH_TIMEOUT * 1000)
            except Exception:
                pass  # sso redirect chains can trip goto's load wait; whoami below is what counts
            if not await _wait_for_session(ctx, REFRESH_TIMEOUT, poll=1):
                return False
            await _save_cookies(ctx)
            return True
        finally:
            await ctx.close()


async def refresh_session(force: bool = False) -> bool:
    """try to get a fresh d2l session from the saved profile w/ no window. True = cookies.json updated.
    never raises: any problem (no profile, playwright missing, profile open in another login) -> False"""
    global _refresh_task, _last_failed_refresh
    if _login_running or not config.BROWSER_PROFILE.exists():
        return False
    if _refresh_task is None or _refresh_task.done():
        # several tool calls can hit an expired session at once: they all share one refresh
        if not force and time.monotonic() - _last_failed_refresh < REFRESH_COOLDOWN:
            return False
        _refresh_task = asyncio.create_task(_refresh_once())
    try:
        ok = await asyncio.shield(_refresh_task)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log(f"silent session refresh failed: {e}")
        ok = False
    if ok:
        log("🔄 refreshed OWL session from the saved browser profile")
    else:
        _last_failed_refresh = time.monotonic()
    return ok


async def login(headless: bool = False) -> None:
    """visible browser on the persistent profile; waits for u to sign in, then saves the session.
    (headless=True is only for tests)"""
    global _login_running, _last_failed_refresh
    # import here so the server itself doesn't need playwright loaded just to run
    from playwright.async_api import async_playwright

    _login_running = True
    try:
        async with _profile_lock, async_playwright() as p:
            ctx = await _open_profile(p, headless=headless)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(f"{config.BASE_URL}/d2l/home")
                log("👉 log in in the browser window that just opened (Microsoft + Duo).")
                log("   tip: say YES to 'Stay signed in?' and tick Duo's 'remember me' — then the session")
                log("   renews itself in the background for months instead of asking u again.")
                if not await _wait_for_session(ctx, LOGIN_TIMEOUT, poll=2):
                    # regular exception (not SystemExit) so it can't kill the mcp server when login runs from claude
                    raise LoginFailed("timed out waiting for login (5 min). try logging in again.")
                await _save_cookies(ctx)
            finally:
                await ctx.close()
    finally:
        _login_running = False
    _last_failed_refresh = 0.0  # fresh sign-in -> silent refresh is worth trying again
    log(f"✅ saved session to {config.COOKIE_FILE}")


def main() -> None:
    # entry point for the `d2l-mcp-login` command (see pyproject.toml)
    try:
        asyncio.run(login())
    except LoginFailed as e:
        raise SystemExit(f"❌ {e}")
    except Exception as e:
        if "ProcessSingleton" in str(e) or "SingletonLock" in str(e):
            raise SystemExit("❌ the browser profile is in use — close the other OWL login window (or wait a few "
                             "seconds if Claude is refreshing the session) and try again.")
        raise


if __name__ == "__main__":
    main()
