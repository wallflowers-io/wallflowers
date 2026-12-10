"""Log in with WallFlowers, from a relying site's button (OIDC, identity only).

    make e2e-oidc                                # or: .venv/bin/python app/e2e/oidc_identity.py
    .venv/bin/python app/e2e/oidc_identity.py --serve   # the same stack, for a person's own passkey

The Door on loopback as `localhost` with DOOR_SURFACE=identity, its own relay and auth service.
A relying site on 127.0.0.1, a test fixture: the button, its callback, and its own exchange and
check of the id_token against the Door's discovery and JWKS. A headless browser (shell()), its own
profile, with a virtual passkey that has PRF; it is closed when the run ends.
"""
from __future__ import annotations

import asyncio
import base64
import glob
import hashlib
import html
import http.server
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import httpx
import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_path import Page  # noqa: E402
from wallflowers_path import ARC, CARGO, DOOR, PRODUCT, Fail, Stack, free_port  # noqa: E402

SITES = {"e2e-rp": ("Relying Site", "/auth/callback"), "e2e-other": ("Other Site", "/other/callback")}
NAME = "Ada Lockkeeper"
DARK = ["/", "/v2/icd", "/v2/me", "/v2/token", "/v2/signin.js", "/join", "/signin", "/v1/face/x", "/.well-known/apple-app-site-association"]


def shell() -> str:
    """$CHROME, or Playwright's headless shell. Chrome for Testing's own headless mode loads no
    http page on this Mac (9 Dec 2026: Page.navigate never answers); the shell does."""
    if os.environ.get("CHROME"):
        return os.environ["CHROME"]
    found = sorted(glob.glob(str(Path.home() / "Library/Caches/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell")))
    if not found:
        raise Fail("no headless shell: set CHROME, or install Playwright's chromium-headless-shell")
    return found[-1]


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Relying:
    """A relying site: one page per client with the button, its callback, the server-side
    exchange and its own check of the id_token. What it saw is in `seen`, newest last."""

    def __init__(self) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.meta: dict = {}
        self.keys: dict = {}
        self.asked: dict[str, dict] = {}   # state -> client, nonce, verifier
        self.seen: list[dict] = []
        rp = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                client = next((c for c, (_, cb) in SITES.items() if u.path == cb), None)
                if u.path in ("/", "/other"):
                    return self.page(rp.home("e2e-rp" if u.path == "/" else "e2e-other"))
                if u.path == "/login":
                    return self.redirect(rp.authorize(q.get("client", "e2e-rp")))
                if client:
                    return self.page(rp.callback(client, q))
                self.send_error(404)

            def page(self, body: str) -> None:
                b = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def redirect(self, to: str) -> None:
                self.send_response(302)
                self.send_header("Location", to)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def discover(self, door: str) -> None:
        """What any relying site reads first: the Door's discovery, then its keys."""
        self.meta = httpx.get(f"{door}/.well-known/openid-configuration", timeout=10).json()
        self.keys = {k["kid"]: k for k in httpx.get(self.meta["jwks_uri"], timeout=10).json()["keys"]}

    def callback_url(self, client: str) -> str:
        return self.url + SITES[client][1]

    def home(self, client: str) -> str:
        return (f"<!doctype html><title>{SITES[client][0]}</title><h1>{SITES[client][0]}</h1>"
                f'<a id="login" href="/login?client={client}">Log in with WallFlowers</a>')

    def authorize(self, client: str, callback: str = "") -> str:
        state, nonce, verifier = secrets.token_urlsafe(16), secrets.token_urlsafe(16), secrets.token_urlsafe(32)
        self.asked[state] = {"client": client, "nonce": nonce, "verifier": verifier}
        return self.meta["authorization_endpoint"] + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": client, "redirect_uri": callback or self.callback_url(client), "scope": "openid",
            "state": state, "nonce": nonce, "code_challenge": b64u(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256"})

    def callback(self, client: str, q: dict) -> str:
        asked = self.asked.pop(q.get("state", ""), None)
        out = {"client": client, "query": q, "asked": asked}
        try:
            if asked is None or asked["client"] != client:
                raise Fail(f"a callback with a state this site did not send: {q}")
            if q.get("error"):
                out["outcome"] = q["error"]
                return f'<!doctype html><p id="out">{html.escape(q["error"])}</p>'
            out["code"] = q["code"]
            out["claims"] = self.exchange(client, q["code"], asked)
            out["outcome"] = "signed in"
            c = out["claims"]
            return f'<!doctype html><p id="out">Signed in as <b>{html.escape(c.get("name", ""))}</b> ({html.escape(c["sub"][:8])})</p>'
        except (Fail, KeyError, ValueError, httpx.HTTPError) as e:
            out["outcome"], out["why"] = "refused", str(e)
            return f'<!doctype html><p id="out">refused: {html.escape(str(e))}</p>'
        finally:
            self.seen.append(out)

    def trade(self, client: str, code: str, verifier: str) -> httpx.Response:
        return httpx.post(self.meta["token_endpoint"], timeout=10, data={
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "client_id": client, "redirect_uri": self.callback_url(client)})

    def exchange(self, client: str, code: str, asked: dict) -> dict:
        r = self.trade(client, code, asked["verifier"])
        if r.status_code != 200:
            raise Fail(f"/oidc/token {r.status_code}: {r.text[:200]}")
        token = r.json()["id_token"]
        h64, c64, s64 = token.split(".")
        head, claims = json.loads(unb64u(h64)), json.loads(unb64u(c64))
        key = self.keys.get(head.get("kid"))
        if head.get("alg") != "EdDSA" or key is None or key.get("crv") != "Ed25519":
            raise Fail(f"the id_token's header {head} names no key in the JWKS")
        try:
            Ed25519PublicKey.from_public_bytes(unb64u(key["x"])).verify(unb64u(s64), f"{h64}.{c64}".encode())
        except Exception:
            raise Fail("the id_token's signature does not verify against the JWKS")
        now = time.time()
        wrong = [k for k, ok in (("iss", claims.get("iss") == self.meta["issuer"]), ("aud", claims.get("aud") == client),
                                 ("nonce", claims.get("nonce") == asked["nonce"]), ("exp", claims.get("exp", 0) > now),
                                 ("iat", claims.get("iat", now + 120) <= now + 60)) if not ok]
        if wrong:
            raise Fail(f"the id_token's {', '.join(wrong)} do not hold: {claims}")
        return claims


def identity_env(s: Stack, rp: Relying) -> dict:
    """The Door as secure.wallflowers.io runs it: identity only, its two keys, two relying sites."""
    keys = {}
    for k in ("signing", "sub"):
        path = s.work / f"oidc-{k}.key"
        r = subprocess.run([str(PRODUCT / "target" / "debug" / "door"), "oidc-keygen", str(path)], capture_output=True, text=True)
        if r.returncode:
            raise Fail(f"door oidc-keygen: {r.stderr.strip()[:300]}")
        keys[k] = path
    clients = s.work / "clients.json"
    clients.write_text(json.dumps({c: {"name": n, "scope": "identity", "callbacks": [rp.url + cb], "origins": [], "site": ""}
                                   for c, (n, cb) in SITES.items()}))
    return {"DOOR_SURFACE": "identity", "DOOR_OIDC_KEY": str(keys["signing"]), "DOOR_OIDC_SUB_KEY": str(keys["sub"]),
            "DOOR_CLIENTS": str(clients), "DOOR_APPLE_APPS": ""}


def up(s: Stack) -> Relying:
    """The relay, the auth service and the identity Door: nothing else answers for it."""
    for cwd, args in ((ARC, ["build", "-p", "relay"]), (DOOR, ["build"])):
        r = subprocess.run([str(CARGO), *args], cwd=cwd, capture_output=True, text=True)
        if r.returncode:
            raise Fail(f"cargo {' '.join(args)} failed:\n{r.stderr[-2000:]}")
    s.start_relay("relay")
    s.auth_dir = s.export_auth()
    s.start_auth()
    (s.work / "door").mkdir()
    rp = Relying()
    s.start_door("door", identity_env(s, rp))
    rp.discover(s.door_url)
    return rp


async def run(s: Stack, rp: Relying, results: list) -> None:
    profile = s.work / "chrome"
    proc = subprocess.Popen([shell(), "--remote-debugging-port=0", f"--user-data-dir={profile}",
                             "--no-first-run", "--no-default-browser-check", "--window-size=430,932", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    s.procs.append(proc)
    try:
        await drive(s, rp, results, profile)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


async def drive(s: Stack, rp: Relying, results: list, profile: Path) -> None:
    for _ in range(600):
        try:
            port = int((profile / "DevToolsActivePort").read_text().split()[0])
            target = next(t for t in httpx.get(f"http://127.0.0.1:{port}/json/list", timeout=1).json() if t["type"] == "page")
            break
        except (OSError, ValueError, IndexError, httpx.HTTPError, StopIteration):
            await asyncio.sleep(0.2)
    else:
        raise Fail("Chrome for Testing did not open its DevTools port")
    async with websockets.connect(target["webSocketDebuggerUrl"], max_size=None) as ws:
        p = Page(ws)
        for m in ("Page.enable", "Runtime.enable", "Inspector.enable"):
            await p.cdp(m)
        await p.cdp("WebAuthn.enable", enableUI=False)
        auth = await p.cdp("WebAuthn.addVirtualAuthenticator", options={
            "protocol": "ctap2", "ctap2Version": "ctap2_1", "transport": "internal", "hasResidentKey": True,
            "hasUserVerification": True, "isUserVerified": True, "automaticPresenceSimulation": True, "hasPrf": True})
        D, st = s.door_url, {}

        async def passkeys() -> list:
            return (await p.cdp("WebAuthn.getCredentials", authenticatorId=auth["authenticatorId"])).get("credentials", [])

        async def button(page: str) -> None:
            """The relying site's page, and its button: on to the Door's window."""
            await p.go(rp.url + page)
            await p.click("login")
            await p.until(f"location.origin === {json.dumps(D)} && location.pathname === '/signin'", "the Door's window")

        async def landed(n: int) -> dict:
            """The relying site's callback, the nth it has seen, and what it made of it."""
            end = time.monotonic() + 60
            while len(rp.seen) < n:
                if time.monotonic() > end:
                    said = await p.ev("(document.getElementById('status')||{}).textContent||''")
                    raise Fail(f"no return to the relying site from {await p.ev('location.href')}" + (f"; the window said: {said}" if said else ""))
                await asyncio.sleep(0.2)
            await p.until("!!document.getElementById('out')", "the relying site's callback page")
            return rp.seen[n - 1]

        async def o1():
            await button("/")
            await p.until("!document.getElementById('deny').disabled && !document.getElementById('name').hidden", "the window's one screen")
            await p.shot(s.work, "O1-window")
            consent = await p.ev("(document.querySelector('.for') || {}).textContent || ''")
            mark = await p.ev("!!document.querySelector('img.mark[src=\"/door/wordmark.svg\"]')")
            rp_id = await p.ev("document.querySelector('meta[name=rp-id]').content")
            if consent != f"Continue to {SITES['e2e-rp'][0]}. They see your name.":
                raise Fail(f"the window's consent line: {consent!r}")
            if not mark:
                raise Fail("no WallFlowers wordmark on the window")
            if rp_id != "localhost":
                raise Fail(f"the window's rp-id is {rp_id!r}, not the Door's own host")
            return f"{consent!r} under the wordmark; rp-id {rp_id}"

        async def o2():
            await p.click("deny")
            got = await landed(1)
            if got["outcome"] != "access_denied" or "code" in got["query"]:
                raise Fail(f"Cancel returned {got['query']}")
            return "access_denied and the site's own state at its registered callback, no code"

        async def o3():
            await button("/")
            await p.until("!document.getElementById('in').disabled && !document.getElementById('name').hidden", "the name field")
            await p.ev(f"document.getElementById('name').value = {json.dumps(NAME)}, true")
            await p.click("in")
            got = await landed(2)
            await p.shot(s.work, "O3-signed-in")
            if got["outcome"] != "signed in":
                raise Fail(f"the relying site refused: {got.get('why') or got['query']}")
            c = got["claims"]
            made = await passkeys()
            if c["exp"] - c["iat"] > 300:
                raise Fail(f"the id_token lives {c['exp'] - c['iat']} s, over 300")
            if c.get("name") != NAME:
                raise Fail(f"the id_token's name is {c.get('name')!r}, not {NAME!r}")
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", c["sub"]):
                raise Fail(f"the sub {c['sub']!r} is not 43 base64url characters")
            if len(made) != 1 or made[0].get("rpId") != "localhost":
                raise Fail(f"{len(made)} passkeys made, rp {[m.get('rpId') for m in made]}")
            st["sub"], st["code"] = c["sub"], (got["client"], got["code"], got["asked"]["verifier"])
            return f"one passkey; an EdDSA id_token checked against the JWKS: iss, aud, nonce, {c['exp'] - c['iat']} s, name {c['name']!r}"

        async def o4():
            await button("/")
            got = await landed(3)
            if got["outcome"] != "signed in":
                raise Fail(f"the relying site refused: {got.get('why') or got['query']}")
            if got["claims"]["sub"] != st["sub"]:
                raise Fail("a known device signed in as another sub")
            if len(await passkeys()) != 1:
                raise Fail("a known device made another passkey")
            return "the window asked the passkey at once; the same sub"

        async def o5():
            await button("/other")
            got = await landed(4)
            if got["outcome"] != "signed in":
                raise Fail(f"the other site was refused: {got.get('why') or got['query']}")
            c = got["claims"]
            if c["sub"] == st["sub"]:
                raise Fail("two sites see the same sub for one person")
            if c.get("name") != NAME:
                raise Fail(f"the other site sees the name {c.get('name')!r}")
            return f"aud {c['aud']}, name {c['name']!r}, another sub"

        async def o6():
            client, code, verifier = st["code"]
            r = await asyncio.to_thread(rp.trade, client, code, verifier)
            if r.status_code != 400 or r.json().get("error") != "invalid_grant":
                raise Fail(f"a spent code traded again: {r.status_code} {r.text[:200]}")
            return "invalid_grant"

        async def o7():
            end = time.monotonic() + 30
            while time.monotonic() < end:
                kids = subprocess.run(["pgrep", "-P", str(s.door_proc.pid)], capture_output=True, text=True).stdout.split()
                if not kids:
                    return f"none left {30 - (end - time.monotonic()):.0f} s after the last exchange"
                await asyncio.sleep(1)
            raise Fail(f"{len(kids)} session processes still running 30 s after the last exchange")

        async def o8():
            lit = [f"{q} {r.status_code}" for q in DARK if (r := await asyncio.to_thread(httpx.get, D + q, timeout=10)).status_code != 404]
            r = await asyncio.to_thread(httpx.get, rp.authorize("e2e-rp", rp.url + "/elsewhere"), timeout=10)
            if lit:
                raise Fail("lit off the identity surface: " + ", ".join(lit))
            if r.status_code != 400 or "location" in r.headers:
                raise Fail(f"an unregistered callback: {r.status_code}, Location {r.headers.get('location')!r}")
            return f"{len(DARK)} paths 404; an unregistered callback gets a 400 page and no redirect"

        steps = [("O1", "the relying site's button opens the Door's window: the wordmark, and who sees what", o1),
                 ("O2", "Cancel: access_denied at the registered callback, no code", o2),
                 ("O3", "a new person: a name, a passkey, back with a code; the id_token checks out", o3),
                 ("O4", "a known device: the passkey at once, the same sub", o4),
                 ("O5", "another site: the same person, another sub", o5),
                 ("O6", "the code, spent, is refused", o6),
                 ("O7", "no session process outlives the exchange", o7),
                 ("O8", "the Door is dark off the identity surface", o8)]
        ok = True
        for sid, what, body in steps:
            if not ok:
                results.append((sid, "NOT REACHED", what))
                continue
            try:
                results.append((sid, "PASS", f"{what}: {await body()}"))
            except (Fail, TimeoutError, KeyError) as e:
                heard = f" [the page: {' | '.join(p.said[-4:])}]" if p.said else ""
                results.append((sid, "FAIL", f"{what}. {str(e) or type(e).__name__}{heard}"))
                await p.shot(s.work, f"{sid}-failed")
                ok = False
        p.reader.cancel()


def main() -> int:
    serve = "--serve" in sys.argv[1:]
    s = Stack(host="localhost")
    results: list = []
    try:
        rp = up(s)
        if serve:
            signal.signal(signal.SIGTERM, signal.default_int_handler)
            print(f"the Door {s.door_url} (identity); the relying sites {rp.url}/ and {rp.url}/other. Ctrl-C ends it.")
            try:
                while all(p.poll() is None for p in s.procs):
                    time.sleep(1)
                print("a piece of the stack exited; its log is in " + str(s.work))
            except KeyboardInterrupt:
                pass
            return 0
        asyncio.run(run(s, rp, results))
    except (Fail, TimeoutError, OSError) as e:
        results.append(("--", "FAIL", f"{str(e) or type(e).__name__}"))
    finally:
        kept = s.work
        s.down()
    for sid, st, text in results:
        print(f"  {sid:<4} {st:<11}  {text}")
    if os.environ.get("E2E_KEEP"):
        print(f"screenshots: {kept}")
    first = next((t for _, st, t in results if st != "PASS"), None)
    print(f"e2e-oidc: {sum(st == 'PASS' for _, st, _ in results)} of {len(results)} steps pass" + (f"; first: {first}" if first else ""))
    return 0 if first is None and results else 1


if __name__ == "__main__":
    sys.exit(main())
