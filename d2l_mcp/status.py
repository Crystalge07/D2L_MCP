"""`uv run d2l-mcp-status`: is my owl session alive + when did each course last sync?

read-only: one GET to whoami, plus looking at files on disk. `--refresh` also tries the silent
refresh from the saved browser profile if the session is dead (no window opens).
"""
import asyncio
import sys
from datetime import datetime

import httpx

from . import auth, config


def _ago(ts: float) -> str:
    secs = max(0, datetime.now().timestamp() - ts)
    for unit, n in (("day", 86400), ("hour", 3600), ("min", 60)):
        if secs >= n:
            k = int(secs // n)
            return f"{k} {unit}{'s' if k != 1 else ''} ago"
    return "just now"


def _when(ts: float) -> str:
    return f"{datetime.fromtimestamp(ts):%a %b %d %I:%M %p} ({_ago(ts)})"


async def _session_report(refresh: bool) -> tuple[bool, list[str]]:
    lines = []
    try:
        ok = await auth.check_session()
    except httpx.HTTPError as e:
        return False, [f"OWL session:   ❓ couldn't reach {config.BASE_URL} ({type(e).__name__}) — offline?"]

    if ok is False and refresh:
        lines.append("OWL session:   expired — trying a silent refresh from the saved browser profile…")
        if await auth.refresh_session(force=True):
            ok = await auth.check_session()
            lines.append("               🔄 refreshed, no sign-in needed")
        else:
            lines.append("               silent refresh didn't work (Microsoft/Duo want a real sign-in)")

    if ok:
        lines.append("OWL session:   ✅ valid")
    elif ok is None:
        lines.append(f"OWL session:   ❌ not logged in yet. run:\n                 {auth.LOGIN_CMD}")
    else:
        lines.append(f"OWL session:   ❌ expired. run:\n                 {auth.LOGIN_CMD}")
        if not refresh and config.BROWSER_PROFILE.exists():
            lines.append("               (or `uv run d2l-mcp-status --refresh` to try renewing it without a window first)")
    if config.COOKIE_FILE.exists():
        lines.append(f"  saved:       {_when(config.COOKIE_FILE.stat().st_mtime)}")
    lines.append(f"  profile:     {'present — Claude renews the session silently when it can' if config.BROWSER_PROFILE.exists() else 'none yet (created at first login)'}")
    return bool(ok), lines


def _sync_report() -> list[str]:
    dirs = sorted(d for d in config.SYNC_DIR.iterdir() if d.is_dir()) if config.SYNC_DIR.exists() else []
    if not dirs:
        return ["synced files:  none yet (ask Claude to sync a course)"]
    lines = [f"synced files ({config.SYNC_DIR}) — these work offline:"]
    width = max(len(d.name) for d in dirs)
    for d in dirs:
        manifest = d / "_manifest.json"  # rewritten at the end of every sync of that course
        n = sum(1 for p in d.rglob("*.txt") if not p.name.startswith("_"))
        when = _when(manifest.stat().st_mtime) if manifest.exists() else "never finished a sync"
        lines.append(f"  {d.name:<{width}}  last sync {when}, {n} searchable file{'' if n == 1 else 's'}")
    return lines


async def _status(refresh: bool) -> int:
    ok, lines = await _session_report(refresh)
    print("\n".join(lines + [""] + _sync_report()))
    return 0 if ok else 1


def main() -> None:
    # entry point for `d2l-mcp-status`. exit code 0 = session valid, 1 = not (handy in scripts)
    refresh = "--refresh" in sys.argv[1:]
    sys.exit(asyncio.run(_status(refresh)))


if __name__ == "__main__":
    main()
