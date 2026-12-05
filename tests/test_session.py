"""session handling tests. run: uv run python tests/test_session.py

1. offline tools (search/list/read synced files) work with NO session and send zero requests
2. a live tool that hits an expired session silently refreshes + retries
3. REAL playwright against a local fake owl + fake microsoft sso (127.0.0.1, no internet):
   login saves the session, the profile keeps sso's "stay signed in" cookie across browser restarts,
   and an expired d2l session renews itself with no window
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
os.environ["D2L_DATA_DIR"] = str(tmp)
os.environ["D2L_BASE_URL"] = "https://fake.brightspace.com"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from d2l_mcp import auth, config, server, status
from d2l_mcp.client import AuthExpired, D2LClient

sent: list[str] = []


def no_network(req: httpx.Request) -> httpx.Response:
    sent.append(f"{req.method} {req.url}")
    return httpx.Response(302, headers={"location": "https://fake.brightspace.com/d2l/login"})


async def test_offline() -> None:
    # synced files on disk, like a real ~/.d2l-mcp after a few syncs
    lec = config.SYNC_DIR / "COMPSCI 2211A" / "Week 7"
    lec.mkdir(parents=True)
    (lec / "Lecture 7.pdf.txt").write_text("--- page 3 ---\nAlways free what you malloc.")
    (lec.parent / "_manifest.json").write_text("{}")
    w = config.SYNC_DIR / "WRITING 2111F"  # synced before the course cache existed -> matched by folder name
    w.mkdir()
    (w / "essay.docx.txt").write_text("thesis statements")
    config.COURSES_CACHE.write_text(json.dumps([
        {"id": 101, "name": "COMPSCI 2211A 001 LEC FW26: SOFTWARE TOOLS", "code": "COMPSCI 2211A", "raw_code": "UGRD_1", "active": True},
    ]))

    server.client = D2LClient(transport=httpx.MockTransport(no_network))
    for cookies in (False, True):  # never logged in / logged in but session dead
        if cookies:
            config.COOKIE_FILE.write_text(json.dumps({"d2lSessionVal": "dead"}))
        r = await server.list_synced_files("2211"); assert "COMPSCI 2211A/Week 7/Lecture 7.pdf" in r, r
        r = await server.list_synced_files("writing"); assert "essay.docx" in r, r
        r = await server.search_course_files("malloc", course="software tools"); assert "page 3" in r, r
        r = await server.search_course_files("thesis", course="2111"); assert "essay.docx" in r, r
        r = await server.search_course_files("malloc"); assert "Lecture 7.pdf" in r, r
        r = await server.read_course_file("COMPSCI 2211A/Week 7/Lecture 7.pdf"); assert "malloc" in r, r
        r = await server.list_synced_files("2210"); assert "no synced course matching" in r and "COMPSCI 2211A" in r, r
    assert sent == [], f"offline tools hit the network: {sent}"
    print("✅ offline tools work with no session, 0 requests sent")

    # live tool w/o a working session -> clear message w/ the exact command
    config.COOKIE_FILE.unlink()
    r = await server.get_grades("2211"); assert "not logged in" in r and auth.LOGIN_CMD in r, r
    config.COOKIE_FILE.write_text(json.dumps({"d2lSessionVal": "dead"}))
    r = await server.get_grades("2211"); assert "session expired" in r and auth.LOGIN_CMD in r, r
    print("✅ live tools say exactly how to log in:\n   ", r.replace("\n", "\n    "))


async def test_refresh_retry() -> None:
    def fake(req: httpx.Request) -> httpx.Response:
        if "d2lSessionVal=fresh" not in req.headers.get("cookie", ""):
            return httpx.Response(403, text="Authentication required")
        if req.url.path == "/d2l/api/versions/":
            return httpx.Response(200, json=[{"ProductCode": "lp", "LatestVersion": "1.47"}, {"ProductCode": "le", "LatestVersion": "1.80"}])
        if req.url.path == "/d2l/api/lp/1.47/enrollments/myenrollments/":
            return httpx.Response(200, json={"Items": [{"OrgUnit": {"Id": 101, "Name": "COMPSCI 2211A 001 LEC FW26: X", "Code": "UGRD_1"}, "Access": {"IsActive": True}}], "PagingInfo": {}})
        if req.url.path == "/d2l/api/le/1.80/101/grades/values/myGradeValues/":
            return httpx.Response(200, json=[{"GradeObjectName": "Lab 1", "DisplayedGrade": "10/10"}])
        return httpx.Response(404)

    calls = []

    async def fake_refresh(force=False):  # stands in for the headless browser
        calls.append(1)
        config.COOKIE_FILE.write_text(json.dumps({"d2lSessionVal": "fresh"}))
        return True

    real, auth.refresh_session = auth.refresh_session, fake_refresh
    try:
        server.client = D2LClient(transport=httpx.MockTransport(fake))
        r = await server.get_grades("2211")
    finally:
        auth.refresh_session = real
    assert "Lab 1: 10/10" in r and calls == [1], (r, calls)
    print("✅ expired session -> silent refresh -> request retried and succeeded")

    # read-only guard: anything but GET is refused before it's sent
    http = await server.client._client()
    try:
        await http.post("/d2l/api/le/1.80/101/dropbox/folders/1/submissions/mysubmissions/")
    except RuntimeError as e:
        assert "read-only" in str(e)
    else:
        raise AssertionError("POST was allowed")
    print("✅ non-GET requests are refused")


# ---------- real browser vs fake owl + fake sso ----------

class FakeOWL(BaseHTTPRequestHandler):
    valid: set[str] = set()   # live d2l sessions (server side, like owl)
    n = 0
    human = True              # someone is at the window to sign in
    idp_remembers = True      # microsoft honours its "stay signed in" cookie

    def log_message(self, *a): pass

    def _cookies(self) -> dict:
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1); out[k] = v
        return out

    def _send(self, code, body=b"", headers=()):
        self.send_response(code)
        for k, v in headers: self.send_header(k, v)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def _new_session(self, extra=()):
        FakeOWL.n += 1
        sid = f"s{FakeOWL.n}"; FakeOWL.valid.add(sid)
        self._send(302, headers=[("Location", "/d2l/home"), ("Set-Cookie", f"d2lSessionVal={sid}; Path=/"), *extra])

    def do_GET(self):
        c, path = self._cookies(), self.path.split("?")[0]
        if path == auth.WHOAMI:
            return self._send(200, b'{"Identifier":"1"}') if c.get("d2lSessionVal") in FakeOWL.valid else self._send(403, b"Forbidden")
        if path == "/d2l/home":
            if c.get("d2lSessionVal") in FakeOWL.valid:
                return self._send(200, b"<h1>OWL home</h1>")
            return self._send(302, headers=[("Location", "/sso")])
        if path == "/sso":
            if c.get("ESTSAUTHPERSISTENT") == "1" and FakeOWL.idp_remembers:
                return self._new_session()  # silent sso
            # a human has to sign in; the "human" clicks after 1.5s
            js = b"<script>setTimeout(()=>location='/sso/signin',1500)</script>" if FakeOWL.human else b""
            return self._send(200, b"<h1>Sign in to Microsoft</h1>" + js)
        if path == "/sso/signin":  # "yes, stay signed in" -> persistent cookie, like ESTSAUTHPERSISTENT
            return self._new_session([("Set-Cookie", "ESTSAUTHPERSISTENT=1; Path=/; Max-Age=7776000")])
        self._send(404)


async def test_real_browser() -> None:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeOWL)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    config.BASE_URL = f"http://127.0.0.1:{httpd.server_port}"
    config.COOKIE_FILE.unlink(missing_ok=True)
    auth.REFRESH_TIMEOUT = 6  # so the "needs a human" case fails fast
    try:
        # 1. login: window opens, "user" signs in, session saved automatically
        assert not config.BROWSER_PROFILE.exists()
        await auth.login(headless=True)
        saved = json.loads(config.COOKIE_FILE.read_text())
        assert saved.get("d2lSessionVal") in FakeOWL.valid, saved
        assert oct(config.COOKIE_FILE.stat().st_mode & 0o777) == "0o600"
        assert await auth.check_session() is True
        print("✅ login: waited for sign-in, saved session (cookies.json, mode 600), whoami OK")

        # 2. owl kills the session server-side. the profile still has sso's persistent cookie
        FakeOWL.valid.clear(); FakeOWL.human = False
        assert await auth.check_session() is False
        client = D2LClient()  # real network, to the fake server
        data = await client.get(auth.WHOAMI)  # -> AuthExpired -> headless refresh -> retry
        assert data == {"Identifier": "1"}, data
        assert await auth.check_session() is True
        print("✅ silent refresh: new browser on the saved profile re-logged in with no human, request retried")

        # 3. sso stops honouring it (password changed / 90 days up) -> clear message, no hang
        FakeOWL.valid.clear(); FakeOWL.idp_remembers = False
        auth._last_failed_refresh = 0
        try:
            await client.get(auth.WHOAMI)
        except AuthExpired as e:
            assert auth.LOGIN_CMD in str(e), e
        else:
            raise AssertionError("expected AuthExpired")
        # within the cooldown it doesn't launch a browser again: fails instantly
        t = asyncio.get_running_loop().time()
        try:
            await client.get(auth.WHOAMI)
        except AuthExpired:
            pass
        assert asyncio.get_running_loop().time() - t < 2
        print("✅ when sso needs a real sign-in: clear message w/ the command, and no browser relaunch spam")

        # 4. status command
        FakeOWL.idp_remembers = True
        code = await status._status(refresh=False); assert code == 1
        code = await status._status(refresh=True); assert code == 0
        print("✅ d2l-mcp-status: reports expired (exit 1), --refresh renews it (exit 0)")
    finally:
        httpd.shutdown()


async def main():
    await test_offline()
    await test_refresh_retry()
    await test_real_browser()
    print("\nall session tests passed")


asyncio.run(main())
