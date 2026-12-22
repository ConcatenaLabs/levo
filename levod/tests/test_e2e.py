"""End-to-end drill: stake, sign in, list, lock, buy, reclaim -- against a stub node.

This runs the real HTTP server and the real covenant builder. Only the node is
stubbed, so what it proves is the whole platform except chain propagation: the
sale address is derived by the proven builder, the login signature is really
recovered, and the tier caps really refuse an over-large buy.

Each section runs on its own, so one surprise records a failure and the rest
of the drill still runs.
"""

import json
import os
import re
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import rpc as RPCMOD  # noqa: E402
import signhelper as SH  # noqa: E402

USDX = "2a515539da5e6a60caa7766ecd65bac0c10d15717ddd2088844ba58f4d04b9de"
# A treasury program is a taproot output key, so it has to be a real point on
# the curve: a program that is not one can be paid and never spent, and Levo
# refuses it. This is the x-only key of the secret 0x1111...11.
TREASURY_PROG = "4f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa"
TOKEN = "aa" * 32
FAR = int(time.time()) + 10 ** 7          # a close well in the future


class FakeNode:
    """Just enough node to answer everything Levo asks."""

    GENESIS = "ddd11d54c87a2bd94400fd31ce05d8e1110bb4b78e7103f738342086fc4ea92e"

    def __init__(self):
        self.weights = {}
        self.delegated = {}      # controller -> pool signer
        self.utxos = {}          # (txid, vout) -> output dict
        self.height = 12345
        self.unspents = []
        self.rates = {"SBTC": 6400000000000, "USDX": 100000000}
        self.down = False
        self.floor = 4_000_000_000_000     # what this chain requires of a signer
        self.mempool = {}        # txid -> decoded tx
        self.txs = {}            # txid -> decoded tx the node knows but has not got unspent

    def _up(self):
        if self.down:
            raise RPCMOD.RPCError("node down")

    def staker_weights(self):
        self._up()
        return dict(self.weights)

    def controller_weights(self):
        self._up()
        return ({k: {"weight_atoms": v,
                     "delegated": k in self.delegated,
                     "signer": self.delegated.get(k)}
                 for k, v in self.weights.items()}, True)

    def chain_height(self):
        self._up()
        return self.height

    def chain_name(self):
        return "test"

    def median_time(self):
        self._up()
        return int(time.time()) - 600

    def min_relay_fee_atoms_per_kvb(self):
        return 100_000

    def staking_floor(self):
        self._up()
        return self.floor

    def with_timeout(self, seconds):
        return self

    def txout(self, txid, vout, include_mempool=True):
        self._up()
        return self.utxos.get((txid, int(vout)))

    def call(self, method, *params):
        self._up()
        if method == "getfeeexchangerates":
            return dict(self.rates)
        if method == "dumpassetlabels":
            return {"USDX": USDX, "SBTC": "28" * 32}
        if method == "getblockhash":
            return self.GENESIS
        if method == "scantxoutset":
            return {"success": True, "unspents": list(self.unspents)}
        if method == "getblockchaininfo":
            return {"blocks": self.height, "chain": "test"}
        if method == "getrawmempool":
            return list(self.mempool)
        if method == "getrawtransaction":
            return self.mempool.get(params[0]) or self.txs.get(params[0])
        raise RuntimeError("unexpected call %s" % method)


def _req(base, method, path, body=None, token=None, raw=None, headers=None):
    url = base + path
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    if token:
        r.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            text = resp.read()
            try:
                return resp.status, (json.loads(text) if text else {}), resp.headers
            except ValueError:
                return resp.status, {"raw": text.decode(errors="replace")}, resp.headers
    except urllib.error.HTTPError as e:
        text = e.read()
        try:
            return e.code, json.loads(text), e.headers
        except ValueError:
            return e.code, {"raw": text.decode(errors="replace")}, e.headers


class Checker:
    def __init__(self):
        self.passed = 0
        self.failed = []
        self._section = ""

    def section(self, name):
        self._section = name

    def ok(self, cond, what, detail=""):
        if cond:
            self.passed += 1
        else:
            self.failed.append("[%s] %s%s" % (self._section, what, (" (%s)" % detail) if detail else ""))

    def eq(self, got, want, what):
        if got == want:
            self.passed += 1
        else:
            self.failed.append("[%s] %s: got %r, want %r" % (self._section, what, got, want))

    def report(self):
        for f in self.failed:
            print("  FAIL %s" % f)
        print("%d passed, %d failed" % (self.passed, len(self.failed)))
        return 0 if not self.failed else 1


class Drill:
    def __init__(self):
        # A file of its own, so two drills -- this one and a load test seeded
        # from the same harness, say -- do not refuse each other over one
        # fixed path in the tests directory.
        self.state = Path(tempfile.mkdtemp(prefix="levo-e2e-")) / "state.json"
        self.webroot = Path(tempfile.mkdtemp(prefix="levo-e2e-web-"))
        os.environ["LEVOD_STATE"] = str(self.state)
        os.environ["LEVOD_SECRET"] = "test-secret-not-used-in-production"
        os.environ["LEVOD_WEBROOT"] = str(self.webroot)
        # This drill exercises the API, and its webroot starts empty. A levod
        # with no app is a deliberate configuration, and saying so is what
        # keeps health honest for the deployments that do serve one.
        os.environ["LEVOD_API_ONLY"] = "1"
        os.environ["LEVOD_EXPLORER_URL"] = "https://example.test/explorer/"
        os.environ["LEVOD_LINKS"] = json.dumps({"Faucet": "https://example.test/faucet"})
        os.environ["LEVOD_AUTH_PER_MINUTE"] = "100000"     # the drill signs in a lot
        os.environ["LEVOD_OPERATORS"] = SH.pubkey_of(self.issuer_sec)
        os.environ["LEVOD_WRITES_PER_MINUTE"] = "100000"
        os.environ.pop("LEVOD_TIERS", None)
        import server
        self.server_mod = server
        self.node = FakeNode()
        self.app = server.App(node=self.node)
        server.Handler.app = self.app
        from http.server import ThreadingHTTPServer
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.ok = Checker()

    def req(self, method, path, body=None, token=None, **kw):
        code, data, _ = _req(self.base, method, path, body, token, **kw)
        return code, data

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        if self.state.exists():
            self.state.unlink()
        for f in self.webroot.rglob("*"):
            if f.is_file():
                f.unlink()

    # --- the cast -----------------------------------------------------------
    issuer_sec = 0x11abcdef11abcdef11abcdef11abcdef11abcdef11abcdef11abcdef11abcdef
    buyer_sec = 0x22abcdef22abcdef22abcdef22abcdef22abcdef22abcdef22abcdef22abcdef
    issuer_stake_sec = 0x33abcdef33abcdef33abcdef33abcdef33abcdef33abcdef33abcdef33abcdef
    buyer_stake_sec = 0x44abcdef44abcdef44abcdef44abcdef44abcdef44abcdef44abcdef44abcdef

    def sign_in(self, sec, address=None):
        _, ch = self.req("POST", "/api/auth/challenge")
        sig = SH.sign_recoverable(sec, ch["message"])
        body = {"message": ch["message"], "signature": sig}
        if address:
            body["address"] = address
        code, r = self.req("POST", "/api/auth/verify", body)
        self.ok.eq(code, 200, "sign in")
        self.ok.eq(r.get("account"), SH.pubkey_of(sec), "account is the signing key")
        return r.get("token")

    def link_stake(self, token, stake_sec):
        pk = SH.pubkey_of(stake_sec)
        _, ch = self.req("POST", "/api/stake/challenge", {"staker_pubkey": pk}, token=token)
        sig = SH.sign_recoverable(stake_sec, ch["message"])
        code, r = self.req("POST", "/api/stake/link",
                           {"message": ch["message"], "signature": sig, "staker_pubkey": pk},
                           token=token)
        self.ok.eq(code, 200, "link staking key")
        return r


def run(d):
    ok, req, node = d.ok, d.req, d.node
    issuer_stake_pk = SH.pubkey_of(d.issuer_stake_sec)
    buyer_stake_pk = SH.pubkey_of(d.buyer_stake_sec)
    node.weights[issuer_stake_pk] = 25 * 4_000_000_000_000
    node.weights[buyer_stake_pk] = 4_000_000_000_000

    # --- health, config, the HTTP surface ---------------------------------
    ok.section("surface")
    code, r = req("GET", "/api/health")
    ok.eq(code, 200, "health")
    ok.eq(r["node"]["reachable"], True, "node reachable")
    ok.eq(r["node"]["chain"], "test", "health names the chain")
    node.down = True
    code, r = req("GET", "/api/health")
    ok.eq(code, 503, "health is 503 when the node is unreachable")
    ok.eq(r["node"]["reachable"], False, "and says so")
    node.down = False
    code, r = req("GET", "/api/config")
    ok.eq(code, 200, "config")
    ok.eq(r["payment"]["label"], "USDX", "config names the payment asset")
    ok.eq(r["payment"]["asset"], USDX, "and its id")
    ok.eq(r["explorer_url"], "https://example.test/explorer", "and the explorer, without a trailing slash")
    ok.eq(r["links"], {"Faucet": "https://example.test/faucet"}, "and the site links")
    ok.eq(r["stake"]["label"], "tSEQ", "the staking token is tSEQ on chain test")
    ok.eq(r["first_tier_is_chain_floor"], False, "the default first tier is below the chain floor")
    code, r = req("GET", "/api/tiers")
    ok.ok("100 tSEQ" in r["note"] and "40,000 tSEQ" in r["note"],
          "the tiers note is built from the table and the floor", r["note"])
    ok.eq(int(r["staking_floor_atoms"]), 4_000_000_000_000, "the floor comes from the node")
    ok.eq(r["staking_floor_from_chain"], True, "and says that it did")
    ok.ok("delegated to a block producer" in r["note"],
          "so the note may say how a small stake counts", r["note"])
    code, _, h = _req(d.base, "HEAD", "/api/health")
    ok.eq(code, 200, "HEAD works on the API")
    code, r, _ = _req(d.base, "GET", "/api/health")
    ok.ok("commit" in (r.get("app") or {}) and (r["app"]["commit"] is None or re.match(r"^[0-9a-f]{40}$", r["app"]["commit"])),
          "health names the checkout's commit, or null outside one", r.get("app"))
    ok.ok(h.get("Content-Length") not in (None, "0"), "HEAD carries the length it would send")
    code, _, h = _req(d.base, "OPTIONS", "/api/health")
    ok.eq(code, 204, "OPTIONS answers")
    ok.ok("GET" in (h.get("Allow") or ""), "with an Allow header")
    code, r = req("PUT", "/api/health")
    ok.eq(code, 405, "an unsupported method is 405")
    # A session that has run out is told so; junk and nothing hear the same.
    import auth as _A
    stale = _A.Sessions(secret=d.app.sessions.secret, ttl=-1).issue("02" + "ab" * 32)
    code, r = req("GET", "/api/me", token=stale)
    ok.eq(code, 401, "an expired session is refused")
    ok.ok("run out" in r.get("error", ""), "and told that it ran out", r)
    code, r = req("GET", "/api/me", token="junk.junk")
    ok.eq(code, 401, "junk is refused too")
    ok.ok("sign in with your wallet" in r.get("error", ""), "and hears what no token hears", r)
    code, r = req("GET", "/api/nope")
    ok.eq(code, 404, "an unknown endpoint is 404")
    code, r = req("GET", "/api")
    ok.eq(code, 404, "/api without a slash is not the app")
    code, r = req("GET", "/api/projects/nope")
    ok.eq(code, 404, "an unknown project is 404")
    for raw, what in ((b"[]", "a list body"), (b"5", "a number body"), (b"{", "broken JSON"),
                      (b"\xff\xfe", "non-UTF-8 bytes")):
        code, r = req("POST", "/api/auth/verify", raw=raw)
        ok.eq(code, 400, "%s is a 400, not a 500" % what)
        ok.ok("internal" not in r.get("error", ""), "%s: the error names the problem" % what)
    # These two are refused from the headers alone, and the refusal closes
    # the connection. urllib writes a chunked body in a second send, after
    # the headers, and lost a race with that close on a CI runner about one
    # run in ten: EPIPE on the write instead of the 411 it was owed. Sent in
    # one write, there is nothing to race.
    def _one_write(hdrs, raw):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", int(d.base.rsplit(":", 1)[1]), timeout=10)
        c.putrequest("POST", "/api/auth/verify", skip_accept_encoding=True)
        for k, v in hdrs.items():
            c.putheader(k, v)
        c.putheader("Content-Type", "application/json")
        c.endheaders(raw)
        resp = c.getresponse()
        text = resp.read()
        c.close()
        try:
            return resp.status, (json.loads(text) if text else {})
        except ValueError:
            return resp.status, {}
    code, r = _one_write({"Content-Length": "abc"}, b"{}")
    ok.ok(code in (400, 411), "a bad Content-Length is refused")
    code, r = _one_write({"Transfer-Encoding": "chunked"}, b"2\r\n{}\r\n0\r\n\r\n")
    ok.eq(code, 411, "a chunked body is refused with 411")
    ok.eq((r or {}).get("code"), "malformed", "and the code malformed, since the body was never read")
    # One connection, many requests -- and behind Caddy the connection is
    # shared between visitors, so a body a handler leaves unread became the
    # NEXT request's first bytes: `{}` + `POST /api/health` parsed as the
    # method `{}POST` and was answered 501, to whoever sent it.
    import http.client
    port = int(d.base.rsplit(":", 1)[1])
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    started = time.monotonic()
    for method, path, raw in (("POST", "/api/auth/challenge", b"{}"),
                              ("POST", "/api/auth/challenge", b'{"why": "an empty POST is rarely empty"}'),
                              ("POST", "/api/auth/verify", b"{"),
                              ("GET", "/api/health", b"{}")):
        c.request(method, path, body=raw, headers={"Content-Type": "application/json"})
        c.getresponse().read()
        c.request("GET", "/api/health")
        r2 = c.getresponse()
        r2.read()
        ok.eq(r2.status, 200, "the request after an unread body on the same connection is answered (%s %s)" % (method, path))
    ok.ok(time.monotonic() - started < 5, "without waiting on a body that was already read")
    c.close()
    for hdrs, raw, what in (({"Transfer-Encoding": "chunked"}, b"2\r\n{}\r\n0\r\n\r\n", "a chunked body"),
                            ({"Content-Length": "abc"}, b"{}", "a mislabelled body")):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.putrequest("POST", "/api/auth/verify", skip_accept_encoding=True)
        for k, v in hdrs.items():
            c.putheader(k, v)
        c.putheader("Content-Type", "application/json")
        c.endheaders(raw)
        r3 = c.getresponse()
        r3.read()
        ok.ok(r3.status in (400, 411), "%s is refused" % what)
        ok.eq((r3.getheader("Connection") or "").lower(), "close",
              "and %s, which stays on the socket, closes the connection with the refusal" % what)
        c.close()
    code, r, h = _req(d.base, "GET", "/api/health")
    ok.eq(h.get("X-Content-Type-Options"), "nosniff", "security headers are sent")
    ok.eq(h.get("Server"), "levod", "the Server header names no interpreter version")

    # --- the check that runs on the box every five minutes ------------------
    #
    # systemd can say whether levod is up; only the health document says
    # whether it is doing its job. The check reads it against this demo, then
    # against a port nothing listens on, and records a verdict only when told
    # where to; the alert it calls goes to the journal when no topic is set
    # and never fails the caller.
    import subprocess as _sp
    import tempfile as _tf
    check = str(HERE.parent.parent / "contrib" / "levo-check.sh")
    # A CI runner is itself a systemd service, so its environment carries the
    # INVOCATION_ID that marks a timer's run; without this the check records
    # a verdict where it cannot and says nothing about running by hand.
    env = dict(os.environ, LEVO_HEALTH_URL=d.base + "/api/health", LEVO_ALERT_ENV="/nonexistent")
    env.pop("INVOCATION_ID", None)
    r = _sp.run(["bash", check], capture_output=True, text=True, timeout=60, env=env)
    ok.ok(r.returncode == 0, "the check passes against a healthy levod", r.stdout + r.stderr)
    ok.ok("levo check passed" in r.stdout and "run by hand" in r.stdout,
          "and says so, and that a run by hand records nothing", r.stdout[-300:])
    with _tf.TemporaryDirectory() as tmp:
        state = os.path.join(tmp, "last")
        env2 = dict(env, LEVO_CHECK_STATE=state)
        r = _sp.run(["bash", check], capture_output=True, text=True, timeout=60, env=env2)
        ok.eq(open(state).read().strip(), "ok", "told where to, it records the verdict")
        ok.ok("alert:" not in r.stderr, "and a first passing verdict pages nobody", r.stderr)
        dead = dict(env2, LEVO_HEALTH_URL="http://127.0.0.1:1/api/health", LEVO_CHECK_RETRY_AFTER="0")
        r = _sp.run(["bash", check], capture_output=True, text=True, timeout=60, env=dead)
        ok.eq(r.returncode, 1, "against nothing it fails")
        ok.ok("did not answer" in r.stdout, "naming the fault", r.stdout[-300:])
        ok.eq(open(state).read().strip(), "fail", "records the change")
        ok.ok("alert: levo check FAILED" in r.stderr, "and tells a person once, through the alert script", r.stderr)
        ok.ok("no NTFY_TOPIC" in r.stderr, "which says the journal is the only record when no topic is set", r.stderr)
        r = _sp.run(["bash", check], capture_output=True, text=True, timeout=60, env=dead)
        ok.ok("alert: levo check FAILED" not in r.stderr, "the same verdict again pages nobody", r.stderr)
        r = _sp.run(["bash", check], capture_output=True, text=True, timeout=60, env=env2)
        ok.ok("passes again" in r.stderr, "and the run that passes again says so", r.stderr)
        # A refused connection is tried once more after the pause, so a check
        # that lands inside a restart finds the levod that comes back.
        import socket as _socket
        s_ = _socket.socket(); s_.bind(("127.0.0.1", 0)); port_ = s_.getsockname()[1]; s_.close()
        late = dict(env2, LEVO_HEALTH_URL="http://127.0.0.1:%d/api/health" % port_, LEVO_CHECK_RETRY_AFTER="2")
        import threading as _th
        def _appear():
            time.sleep(0.7)
            srv_ = _socket.socket(); srv_.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
            srv_.bind(("127.0.0.1", port_)); srv_.listen(1)
            try:
                c, _ = srv_.accept(); c.recv(4096)
                body_ = json.dumps({"ok": True, "app": {"serving": True}, "node": {"reachable": True, "height": 1},
                                    "state_file": {"writable": True}, "watcher": {"running": True, "last_run_age_seconds": 1,
                                                                                    "consecutive_errors": 0, "unverified_sales": []}}).encode()
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body_) + body_)
                c.close()
            finally:
                srv_.close()
        t_ = _th.Thread(target=_appear, daemon=True); t_.start()
        r = _sp.run(["bash", check], capture_output=True, text=True, timeout=60, env=late)
        t_.join(5)
        ok.eq(r.returncode, 0, "a levod that answers on the second try passes the check")
        ok.ok("alert:" not in r.stderr, "and pages nobody", r.stderr)
    r = _sp.run(["bash", str(HERE.parent.parent / "contrib" / "levo-alert.sh"), "a test line"],
                capture_output=True, text=True, timeout=30, env=dict(os.environ, LEVO_ALERT_ENV="/nonexistent"))
    ok.eq(r.returncode, 0, "the alert script exits 0 without a topic")

    # --- the app ------------------------------------------------------------
    ok.section("static")
    (d.webroot / "assets").mkdir()
    (d.webroot / "index.html").write_text("<!doctype html><title>Levo</title>")
    (d.webroot / "assets" / "app.js").write_text("console.log(1)")
    code, _, h = _req(d.base, "GET", "/")
    ok.eq(code, 200, "the app is served")
    ok.ok(h.get("Content-Type", "").startswith("text/html"), "as html")
    ok.ok("frame-ancestors" in (h.get("Content-Security-Policy") or ""), "with a CSP")
    code, pg, h = _req(d.base, "GET", "/how-it-works")
    ok.eq(code, 200, "deep links to a route the app has fall back to the app")
    ok.ok(h.get("Content-Type", "").startswith("text/html"), "as html")
    code, pg, h = _req(d.base, "GET", "/p/anything")
    ptext = pg.get("raw", "") if isinstance(pg, dict) else str(pg)
    ok.eq(code, 404, "a deep link to no sale is the app too, with the status that says so")
    ok.ok(h.get("Content-Type", "").startswith("text/html") and "<title>" in ptext, "and still the shell, so the app draws its own page")
    code, _, h = _req(d.base, "GET", "/assets/app.js")
    ok.ok("immutable" in (h.get("Cache-Control") or ""), "hashed assets are cached")
    code, r = req("GET", "/../levod/store.py")
    ok.ok(code in (403, 200), "a path outside the webroot is not served as a file")
    ok.ok("import" not in json.dumps(r), "and its content does not leak")

    # --- sign in --------------------------------------------------------------
    ok.section("auth")
    issuer_tok = d.sign_in(d.issuer_sec)
    buyer_tok = d.sign_in(d.buyer_sec)
    # The signed text must be the issued challenge, not any text with a nonce in it.
    _, ch = req("POST", "/api/auth/challenge")
    forged = "Approve a payment of 1 BTC\n" + [l for l in ch["message"].splitlines() if l.startswith("Nonce")][0]
    code, r = req("POST", "/api/auth/verify",
                  {"message": forged, "signature": SH.sign_recoverable(d.buyer_sec, forged)})
    ok.eq(code, 400, "a signature over other text carrying the nonce is refused")
    ok.ok("not the challenge" in r.get("error", ""), "and the reason is stated", r.get("error"))
    _, ch = req("POST", "/api/auth/challenge")
    code, r = req("POST", "/api/auth/verify",
                  {"message": ch["message"], "signature": SH.sign_recoverable(d.buyer_sec, ch["message"])})
    ok.eq(code, 200, "a fresh challenge signs in")
    code, r = req("POST", "/api/auth/verify",
                  {"message": ch["message"], "signature": SH.sign_recoverable(d.buyer_sec, ch["message"])})
    ok.eq(code, 400, "a challenge is single use")
    ok.ok(not ch["message"].endswith("\n"), "the challenge ends without a newline")
    _, ch = req("POST", "/api/auth/challenge")
    trimmed = ch["message"] + "\n"
    code, r = req("POST", "/api/auth/verify",
                  {"message": trimmed, "signature": SH.sign_recoverable(d.buyer_sec, trimmed)})
    ok.eq(code, 200, "a trailing newline added in transit still signs in")
    # Naming the address turns a phantom account into an error.
    import auth as A
    pk = SH.pubkey_of(d.buyer_sec)
    import address as ADDR
    addr = ADDR.from_script_pubkey("0014" + A.hash160(bytes.fromhex(pk)).hex(), "tb")
    tok = d.sign_in(d.buyer_sec, address=addr)
    ok.ok(bool(tok), "signing in with the matching address works")
    _, ch = req("POST", "/api/auth/challenge")
    other = ch["message"].replace("Levo", "Levo ")
    code, r = req("POST", "/api/auth/verify",
                  {"message": ch["message"], "signature": SH.sign_recoverable(d.buyer_sec, other),
                   "address": addr})
    ok.eq(code, 400, "a signature over different bytes is refused when the address is named")
    code, r = req("GET", "/api/me")
    ok.eq(code, 401, "me needs a session")
    code, r = req("GET", "/api/me", token="garbage.token")
    ok.eq(code, 401, "a bad token is 401")

    # --- stake ------------------------------------------------------------------
    ok.section("stake")
    pk = issuer_stake_pk
    _, ch = req("POST", "/api/stake/challenge", {"staker_pubkey": pk}, token=buyer_tok)
    bad = SH.sign_recoverable(d.buyer_stake_sec, ch["message"])   # wrong key signs
    code, r = req("POST", "/api/stake/link",
                  {"message": ch["message"], "signature": bad, "staker_pubkey": pk}, token=buyer_tok)
    ok.eq(code, 400, "cannot link a staking key you do not control")
    st = d.link_stake(issuer_tok, d.issuer_stake_sec)
    ok.eq(st["tier"]["name"], "Founder", "issuer reaches the top tier")
    ok.eq(st["counts_delegated_stake"], True, "stake is read by controller")
    ok.eq(st["tier"]["may_list"], True, "top tier may list")
    pk2 = buyer_stake_pk
    _, ch2 = req("POST", "/api/stake/challenge", {"staker_pubkey": pk2}, token=buyer_tok)
    trimmed = ch2["message"] + "\n"
    code, r = req("POST", "/api/stake/link",
                  {"message": trimmed, "signature": SH.sign_recoverable(d.buyer_stake_sec, trimmed),
                   "staker_pubkey": pk2}, token=buyer_tok)
    ok.eq(code, 200, "a statement with a trailing newline added still links")
    _, ch3 = req("POST", "/api/stake/challenge", {"staker_pubkey": pk2}, token=buyer_tok)
    forged = ch3["message"].replace("Account: " + SH.pubkey_of(d.buyer_sec),
                                    "Account: " + SH.pubkey_of(d.issuer_sec))
    code, r = req("POST", "/api/stake/link",
                  {"message": forged, "signature": SH.sign_recoverable(d.buyer_stake_sec, forged),
                   "staker_pubkey": pk2}, token=buyer_tok)
    ok.eq(code, 400, "a statement naming another account is refused")
    node.delegated[pk2] = "03" + "cc" * 32
    st = d.link_stake(buyer_tok, d.buyer_stake_sec)
    ok.eq(st["tier"]["name"], "Contributor", "buyer reaches tier 1")
    ok.eq(st["keys"][0]["delegated"], True, "with the stake delegated to a pool")
    code, r = req("POST", "/api/stake/unlink", {"staker_pubkey": "02" + "77" * 32}, token=buyer_tok)
    ok.eq(code, 404, "unlinking a key that is not linked is 404")
    code, r = req("POST", "/api/stake/unlink", {"staker_pubkey": pk2}, token=buyer_tok)
    ok.eq(code, 200, "unlink")
    ok.eq(r["tier"]["name"], "Visitor", "and the tier drops")
    st = d.link_stake(buyer_tok, d.buyer_stake_sec)
    ok.eq(st["tier"]["name"], "Contributor", "relinking restores it")

    # --- listing --------------------------------------------------------------
    ok.section("listing")
    total = 1_000_000 * 100_000_000
    terms = {
        "token_asset": TOKEN, "payment_asset": USDX,
        "price_num": 25, "price_den": 100,        # 0.25 USDX per token
        "treasury_prog": TREASURY_PROG, "min_lot": 100_000,
        "close_locktime": FAR, "reclaim_xonly": "22" * 32,
        "total_atoms": total,
    }
    meta = {"slug": "helios", "name": "Helios Grid", "ticker": "HLX",
            "summary": "Solar microgrids, tokenised.",
            "description": "A demonstration listing.",
            "links": {"Website": "https://example.test/helios"}, "decimals": 8}
    code, r = req("POST", "/api/projects", {"project": meta, "terms": terms}, token=buyer_tok)
    ok.eq(code, 403, "tier 1 cannot list a project")
    ok.ok("Founder" in r["error"] and "tSEQ" in r["error"], "the refusal names the listing tier in units", r["error"])
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-past"),
                                            "terms": dict(terms, close_locktime=node.height - 1)}, token=issuer_tok)
    ok.eq(code, 400, "a sale closing at a past block is refused")
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-past-2"),
                                            "terms": dict(terms, close_locktime=1_000_000_000)}, token=issuer_tok)
    ok.eq(code, 400, "a sale closing at a past date is refused")
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-big"),
                                            "terms": dict(terms, close_locktime=5_000_000_000)}, token=issuer_tok)
    ok.eq(code, 400, "a close above 32 bits is refused")
    # A price and a minimum lot that together pay the treasury less than a
    # node will relay: every purchase this sale allows would be refused by the
    # network, so the sale itself is refused.
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-dust"),
                                            "terms": dict(terms, price_num=1, price_den=100_000,
                                                          min_lot=100)}, token=issuer_tok)
    ok.eq(code, 400, "a sale whose smallest purchase pays dust is refused")
    ok.ok("minimum purchase" in (r.get("error") or ""), "and the refusal says how to fix it",
          r.get("error"))
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-lot"),
                                            "terms": dict(terms, min_lot=total + 1)}, token=issuer_tok)
    ok.eq(code, 400, "a minimum lot above the total is refused")
    t2 = dict(terms); del t2["total_atoms"]
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-total"), "terms": t2}, token=issuer_tok)
    ok.eq(code, 400, "total_atoms is required")
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-asset"),
                                            "terms": dict(terms, payment_asset="bb" * 32)}, token=issuer_tok)
    ok.eq(code, 400, "a sale in another payment asset is refused")
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-links",
                                                            links={"Site": "javascript:alert(1)"}),
                                            "terms": terms}, token=issuer_tok)
    ok.eq(code, 400, "a non-http link is refused")
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="x-terms"), "terms": {}}, token=issuer_tok)
    ok.eq(code, 400, "empty terms are a 400 that names the missing field")
    ok.ok("token_asset" in r.get("error", ""), "naming token_asset", r.get("error"))
    code, r = req("POST", "/api/projects", {"project": "abc", "terms": terms}, token=issuer_tok)
    ok.eq(code, 400, "a project that is not an object is a 400")
    code, r = req("POST", "/api/projects", {"project": dict(meta, name=123), "terms": terms}, token=issuer_tok)
    ok.eq(code, 400, "a name that is not text is a 400")
    # A treasury given as a taproot address is decoded to its program.
    import tx as TXMOD
    treasury_addr = ADDR.from_script_pubkey(TXMOD.v1_script_pubkey(TREASURY_PROG).hex(), "tb")
    t3 = dict(terms); del t3["treasury_prog"]; t3["treasury_address"] = treasury_addr
    code, r = req("POST", "/api/projects", {"project": meta, "terms": t3}, token=issuer_tok)
    ok.eq(code, 201, "top tier can list, naming the treasury by address")
    ok.eq(r["project"]["sale"]["terms"]["treasury_prog"], TREASURY_PROG, "which decodes to the program")
    ok.eq(r["project"]["links"], {"Website": "https://example.test/helios"}, "links are kept")
    spk = r["lock"]["script_pubkey"]
    import covenant as C
    published = r["project"]["sale"]["terms"]
    ok.eq(C.derive(C.SaleTerms.from_json(published)).spk_hex, spk,
          "sale address is reproducible from published terms")
    ok.eq((published["price_num"], published["price_den"]), (1, 4), "the price is stored in lowest terms")
    ok.eq(r["lock"]["price_reduced"], True, "the response says the price was reduced")
    ok.eq(r["lock"]["amount"], "1,000,000 HLX", "the lock instructions say the amount in units")
    code, r = req("POST", "/api/projects", {"project": meta, "terms": terms}, token=issuer_tok)
    ok.eq(code, 400, "a duplicate page name is refused")
    code, r = req("POST", "/api/projects",
                  {"project": dict(meta, slug="pretender", ticker="USDX"),
                   "terms": dict(terms, min_lot=terms["min_lot"] + 3)}, token=issuer_tok)
    ok.eq(code, 400, "a listing cannot take the ticker sales are priced in")
    ok.ok("ticker" in (r.get("error") or ""), "saying why", r.get("error"))
    code, r = req("GET", "/api/me/projects", token=issuer_tok)
    ok.eq([p["slug"] for p in r["projects"]], ["helios"], "the issuer sees their project")
    ok.eq(r["total"], 1, "and how many there are in all")
    ok.ok(r["projects"][0]["lock"] is not None, "with lock instructions while it is a draft")
    code, r = req("PATCH", "/api/projects/helios", {"summary": "Edited.", "links": {}}, token=buyer_tok)
    ok.eq(code, 403, "a stranger cannot edit a project")
    code, r = req("PATCH", "/api/projects/helios", {"summary": "Edited.", "links": {}}, token=issuer_tok)
    ok.eq(code, 200, "the issuer can edit copy")
    code, r = req("PATCH", "/api/projects/helios", {"decimals": 2}, token=issuer_tok)
    ok.eq(code, 400, "but not the decimals, which would reprice every amount")
    ok.ok("Withdraw" in (r.get("error") or ""), "and is told what to do instead", r.get("error"))
    code, r = req("PATCH", "/api/projects/helios", {"decimals": 8}, token=issuer_tok)
    ok.eq(code, 200, "while sending the decimals it already has is not a change")
    code, r = req("PATCH", "/api/projects/helios", {"issuance_txid": "not-a-txid"}, token=issuer_tok)
    ok.eq(code, 400, "an issuance that is not a transaction id is refused")
    code, r = req("PATCH", "/api/projects/helios", {"issuance_txid": "b7" * 32}, token=issuer_tok)
    ok.eq(code, 200, "and a real one is published")
    ok.eq(r["issuance_txid"], "b7" * 32, "as itself, for a reader to follow")
    ok.eq(r["summary"], "Edited.", "and the edit lands")
    # A second listing has to differ in something the address is made of.
    # Identical terms derive one covenant, and two sales sharing one could not
    # be told apart on chain.
    code, r = req("POST", "/api/projects",
                  {"project": dict(meta, slug="same-terms"), "terms": terms},
                  token=issuer_tok)
    ok.eq(code, 400, "a listing that derives an existing sale address is refused")
    ok.ok("same sale address" in (r.get("error") or ""), "with the reason")
    # A second ROUND of the same token at the same price and close is the
    # ordinary way to meet this, and the refusal has to name a fix that works:
    # the amount for sale is not part of the address, so raising it changes
    # nothing. A fresh reclaim key does.
    ok.ok("amount for sale is NOT part of the address" in (r.get("error") or ""),
          "and says the amount is not what makes the address", r.get("error"))
    code, r = req("POST", "/api/projects",
                  {"project": dict(meta, slug="bigger-round"),
                   "terms": dict(terms, total_atoms=terms["total_atoms"] * 2)},
                  token=issuer_tok)
    ok.eq(code, 400, "so a bigger second round of the same terms is still refused")
    code, r = req("POST", "/api/projects",
                  {"project": dict(meta, slug="second-round"),
                   "terms": dict(terms, reclaim_xonly="33" * 32)},
                  token=issuer_tok)
    ok.eq(code, 201, "while a fresh reclaim key opens a second round")
    second = dict(terms, min_lot=terms["min_lot"] + 1)
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="to-withdraw"), "terms": second}, token=issuer_tok)
    ok.eq(code, 201, "a second listing")
    code, r = req("DELETE", "/api/projects/to-withdraw", token=buyer_tok)
    ok.eq(code, 403, "a stranger cannot withdraw it")
    code, r = req("DELETE", "/api/projects/to-withdraw", token=issuer_tok)
    ok.eq(code, 200, "the issuer withdraws an unfunded draft")
    code, r = req("GET", "/api/projects/to-withdraw")
    ok.eq(code, 404, "and it is gone")
    for i in range(3):
        code, r = req("POST", "/api/projects",
                      {"project": dict(meta, slug="draft-%d" % i),
                       "terms": dict(terms, min_lot=terms["min_lot"] + 10 + i)},
                      token=issuer_tok)
    ok.eq(code, 400, "a fourth unfunded draft is refused (helios is still a draft)")
    ok.ok("waiting to be funded" in r["error"], "with the reason", r["error"])
    for i in range(2):
        req("DELETE", "/api/projects/draft-%d" % i, token=issuer_tok)

    # --- not investable until locked --------------------------------------
    ok.section("lock")
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": 100_000_000}, token=buyer_tok)
    ok.eq(code, 400, "cannot buy before the tokens are locked")
    code, r = req("POST", "/api/projects/helios/lock", {"txid": "c0" * 32, "vout": 0}, token=issuer_tok)
    ok.eq(code, 400, "a lock the node has never seen is refused")
    ok.ok("has not seen" in r["error"] and "again" in r["error"],
          "and says to ask again once it has, since Levo's node is not the one it was sent to", r["error"])
    node.utxos[("cc" * 32, 0)] = {"scriptPubKey": {"hex": "51200000"}, "asset": TOKEN, "valueatoms": total}
    code, r = req("POST", "/api/projects/helios/lock", {"txid": "cc" * 32, "vout": 0}, token=issuer_tok)
    ok.eq(code, 400, "a lock at the wrong address is refused")
    node.utxos[("dd" * 32, 0)] = {"scriptPubKey": {"hex": spk}, "asset": "bb" * 32, "valueatoms": total}
    code, r = req("POST", "/api/projects/helios/lock", {"txid": "dd" * 32, "vout": 0}, token=issuer_tok)
    ok.eq(code, 400, "a lock holding the wrong asset is refused")
    node.utxos[("ee" * 32, 0)] = {"scriptPubKey": {"hex": spk}, "asset": TOKEN, "valueatoms": total - 1}
    code, r = req("POST", "/api/projects/helios/lock", {"txid": "ee" * 32, "vout": 0}, token=issuer_tok)
    ok.eq(code, 400, "a short lock is refused")
    ok.ok("HLX" in r["error"], "in the token's units", r["error"])
    node.utxos[("e2" * 32, 0)] = {"scriptPubKey": {"hex": spk}, "asset": TOKEN, "valueatoms": total + 1}
    code, r = req("POST", "/api/projects/helios/lock", {"txid": "e2" * 32, "vout": 0}, token=issuer_tok)
    ok.eq(code, 400, "an over-sized lock is refused too: the allocation is what was published")
    code, r = req("POST", "/api/projects/helios/lock", {"txid": "ff" * 32}, token=issuer_tok)
    ok.eq(code, 400, "a lock without a vout is a 400, not a crash")
    code, r = req("POST", "/api/projects/helios/lock", {}, token=issuer_tok)
    ok.eq(code, 400, "with nothing at the address, an unnamed lock is not found")
    ok.ok("confirmed block" in r["error"], "and the reason says to wait or name the outpoint", r["error"])
    # The real lock, found by scanning rather than named.
    node.utxos[("ff" * 32, 0)] = {"scriptPubKey": {"hex": spk}, "asset": TOKEN, "valueatoms": total, "confirmations": 1}
    node.unspents = [{"txid": "ff" * 32, "vout": 0, "scriptPubKey": spk, "amount": total / 1e8,
                      "asset": TOKEN, "height": node.height}]
    code, r = req("POST", "/api/projects/helios/lock", {}, token=issuer_tok)
    ok.eq(code, 200, "the lock is found on chain without naming it")
    ok.eq(r["sale"]["status"], "live", "sale goes live once locked")
    ok.eq(r["sale"]["funding"]["txid"], "ff" * 32, "at the outpoint the scan found")
    code, r = req("POST", "/api/projects/helios/lock", {"txid": "ff" * 32, "vout": 0}, token=issuer_tok)
    ok.eq(code, 400, "a second lock on a live sale is refused")
    code, r = req("POST", "/api/projects/helios/lock", {"txid": "ff" * 32, "vout": 0}, token=buyer_tok)
    ok.eq(code, 403, "a stranger cannot confirm someone else's lock")
    code, r = req("DELETE", "/api/projects/helios", token=issuer_tok)
    ok.eq(code, 400, "a funded sale cannot be withdrawn")

    # --- buying -----------------------------------------------------------
    ok.section("buy")
    code, plan = req("POST", "/api/projects/helios/buy", {"token_atoms": 1_000 * 100_000_000}, token=buyer_tok)
    ok.eq(code, 200, "tier 1 buy within cap")
    # Atom counts cross the wire as decimal strings: a browser cannot carry a
    # number above 2**53, and an asset with a hundred million units at eight
    # places has more atoms than that.
    ok.eq(int(plan["payment_atoms"]), 250 * 100_000_000, "1,000 tokens cost 250 USDX")
    ok.eq(plan["required_outputs"][0]["index"], 0, "treasury credit at output 2k")
    ok.eq(plan["required_outputs"][1]["index"], 1, "remainder re-rests at 2k+1")
    ok.eq(plan["required_outputs"][1]["script_pubkey"], spk, "remainder returns to the identical covenant")
    ok.eq(plan["cap"]["enforced_by"], "levo", "caps are labelled as policy")
    ok.eq(len(plan["covenant"]["witness"]), 2, "sell witness is leaf + control block")
    ok.ok(int(plan["fee"]["suggested_atoms"]) > int(plan["fee"]["min_atoms"]) > 0,
          "a fee is suggested from the node's floor", plan["fee"])
    code, plan_s = req("POST", "/api/projects/helios/buy", {"token_atoms": str(1_000 * 100_000_000)}, token=buyer_tok)
    ok.eq(plan_s["payment_atoms"], plan["payment_atoms"], "an atom count as a decimal string is accepted")
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": 100_000 * 100_000_000}, token=buyer_tok)
    ok.eq(code, 409, "a buy beyond the tier cap is refused")
    ok.ok("USDX" in r["error"] and "atoms" not in r["error"], "in units, not atoms", r["error"])
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": 10}, token=buyer_tok)
    ok.eq(code, 400, "a buy below the minimum lot is refused")
    ok.ok("HLX" in r["error"], "naming the token", r["error"])
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": "abc"}, token=buyer_tok)
    ok.eq(code, 400, "a non-number is refused with a reason")
    ok.ok("whole number" in r["error"], "that says what a number is", r["error"])
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": 100_000_000})
    ok.eq(code, 401, "buying requires a signed-in wallet")
    node.down = True
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": 100_000_000}, token=buyer_tok)
    ok.ok(code in (400, 502), "with the node down, a buy is refused rather than quoted", code)
    node.down = False

    # --- building the transaction that settles it -------------------------
    ok.section("transaction")
    buyer_addr = ADDR.from_script_pubkey("0014" + "cc" * 20, "tb")
    # The fee comes from what the plan advised, which is what a client does.
    # A figure below the node's relay floor is refused here rather than by
    # every node the buyer offers the signed transaction to.
    code, planned = req("POST", "/api/projects/helios/buy",
                        {"token_atoms": 100 * 100_000_000}, token=buyer_tok)
    fee_atoms = planned["fee"]["suggested_atoms"]
    ok.ok(int(fee_atoms) >= int(planned["fee"]["min_atoms"]) > 0,
          "the plan advises a fee at or above the node's floor")
    # And the string the plan hands back is what a client sends on: the
    # document promises either form is taken, and the fee check refused this one.
    ok.ok(isinstance(fee_atoms, str), "the suggested fee arrives as a string")
    body = {"token_atoms": 100 * 100_000_000,
            "buyer": {"token_address": buyer_addr, "change_address": buyer_addr,
                      "inputs": [{"txid": "77" * 32, "vout": 0}], "fee_atoms": fee_atoms}}
    code, r = req("POST", "/api/projects/helios/transaction", body, token=issuer_tok)
    ok.eq(code, 400, "an input that is not on chain is refused")
    node.utxos[("77" * 32, 0)] = {"scriptPubKey": {"hex": "0014" + "cc" * 20}, "asset": USDX,
                                  "valueatoms": 10_000 * 100_000_000}
    code, built = req("POST", "/api/projects/helios/transaction", body, token=issuer_tok)
    ok.eq(code, 200, "a funded purchase builds a transaction")
    ok.ok(len(built["unsigned_tx_hex"]) > 200, "which is a real transaction")
    ok.ok(built["pset"] and built["pset"].startswith("cHNldP8"), "and a PSET for a browser wallet")
    ok.eq(built["inputs"][0]["role"], "the sale covenant", "covenant is input 0")
    ok.ok("none" in built["inputs"][0]["signing"], "and needs no signature")
    ok.eq(built["outputs"][0]["role"], "treasury credit, checked by the covenant", "the treasury is paid at output 0")
    ok.eq(built["outputs"][1]["script_pubkey"], spk, "the remainder re-rests at the sale address")
    ok.eq(built["outputs"][2]["script_pubkey"], "0014" + "cc" * 20, "the tokens go to the decoded address")
    ok.eq(built["outputs"][2]["role"], "your tokens", "labelled as the buyer's tokens")
    ok.ok(built["vsize_estimate"] <= planned["fee"]["vsize_estimate"],
          "and sized the transaction generously rather than short",
          "%s vs advised %s" % (built["vsize_estimate"], planned["fee"]["vsize_estimate"]))
    for bad, why in ((0, "a fee of nothing"), (1000, "a fee below the relay floor")):
        code, r = req("POST", "/api/projects/helios/transaction",
                      dict(body, buyer=dict(body["buyer"], fee_atoms=bad)), token=issuer_tok)
        ok.eq(code, 400, "%s is refused" % why)
        ok.ok("fee" in (r.get("error") or "").lower(), "with a message about the fee", r.get("error"))
    code, r = req("POST", "/api/projects/helios/transaction",
                  dict(body, buyer=dict(body["buyer"], fee_asset="USDX")), token=issuer_tok)
    ok.eq(code, 200, "the fee asset may be given as the label the wallet shows")
    code, r = req("POST", "/api/projects/helios/transaction",
                  dict(body, buyer=dict(body["buyer"], token_address=None,
                                        token_script_pubkey="5320" + "cc" * 32)),
                  token=issuer_tok)
    ok.eq(code, 400, "an anyone-can-spend destination is refused")
    ok.ok("anyone" in (r.get("error") or ""), "saying why", r.get("error"))
    code, r = req("POST", "/api/projects/helios/transaction",
                  {"token_atoms": body["token_atoms"],
                   "buyer": {"token_address": buyer_addr, "inputs": body["buyer"]["inputs"],
                             "fee_atoms": fee_atoms}}, token=issuer_tok)
    ok.eq(code, 200, "leaving the change address blank sends change where the tokens go")
    ok.ok(any(o["script_pubkey"] == "0014" + "cc" * 20 and o["role"] == "your change"
              for o in r["outputs"]), "with a change output at that address")
    body_dup = dict(body, buyer=dict(body["buyer"], inputs=[{"txid": "77" * 32, "vout": 0}] * 2))
    code, r = req("POST", "/api/projects/helios/transaction", body_dup, token=issuer_tok)
    ok.eq(code, 400, "an input listed twice is refused")
    many = [{"txid": "77" * 32, "vout": i} for i in range(40)]
    code, r = req("POST", "/api/projects/helios/transaction", dict(body, buyer=dict(body["buyer"], inputs=many)),
                  token=issuer_tok)
    ok.eq(code, 400, "forty inputs are refused before the node is asked about any")
    ok.ok("at most" in r["error"], "with the limit named", r["error"])
    code, r = req("POST", "/api/projects/helios/transaction",
                  dict(body, buyer=dict(body["buyer"], token_address="tsqb1qqfw9w0z4lq8lqm0ma5m0q3e6rnwm6wqhhk9n4l0u3f6yg9d3rxkcpxyzhsrkcqnfcd0")),
                  token=issuer_tok)
    ok.eq(code, 400, "a confidential destination is refused")
    ok.ok("confidential" in r["error"], "with the reason", r["error"])
    code, r = req("POST", "/api/projects/helios/transaction",
                  dict(body, buyer=dict(body["buyer"], fee_asset="ee" * 32)), token=issuer_tok)
    ok.eq(code, 400, "a fee in an unaccepted asset is refused")
    ok.ok("open fee market" in r["error"], "and explains the chain's fee market")
    node.utxos[("78" * 32, 0)] = {"scriptPubKey": {"hex": "0014" + "cc" * 20}, "asset": USDX,
                                  "valueatoms": 10_000 * 100_000_000, "valuecommitment": "08" + "ab" * 32}
    code, r = req("POST", "/api/projects/helios/transaction",
                  dict(body, buyer=dict(body["buyer"], inputs=[{"txid": "78" * 32, "vout": 0}])), token=issuer_tok)
    ok.eq(code, 400, "a confidential input is refused")
    ok.ok("confidential" in r["error"], "and says why")
    code, r = req("POST", "/api/projects/helios/transaction",
                  dict(body, buyer=dict(body["buyer"], inputs=[{"txid": "77" * 32}])), token=issuer_tok)
    ok.eq(code, 400, "an input without a vout is a 400")
    code, r = req("POST", "/api/projects/helios/transaction", dict(body, buyer="abc"), token=issuer_tok)
    ok.eq(code, 400, "a buyer that is not an object is a 400")
    # The covenant outpoint has been spent by someone: no transaction is built.
    saved = node.utxos.pop(("ff" * 32, 0))
    code, r = req("POST", "/api/projects/helios/transaction", body, token=issuer_tok)
    ok.eq(code, 400, "a purchase against a spent outpoint is refused")
    ok.ok("moved" in r["error"], "and says the sale moved", r["error"])
    node.utxos[("ff" * 32, 0)] = saved

    # --- recording the purchase ---------------------------------------------
    ok.section("confirm")
    treasury_spk = "5120" + TREASURY_PROG
    node.utxos[("ab" * 32, 0)] = {"scriptPubKey": {"hex": treasury_spk}, "asset": USDX,
                                  "valueatoms": 250 * 100_000_000}
    code, r = req("POST", "/api/projects/helios/confirm",
                  {"txid": "ab" * 32, "token_atoms": 1_000 * 100_000_000, "payment_atoms": 250 * 100_000_000},
                  token=buyer_tok)
    ok.eq(code, 200, "purchase recorded")
    ok.eq(r["recorded"], True, "the allocation ledger took it")
    ok.eq(r["treasury_payment_verified"], True, "and checked that the transaction really paid this sale's treasury")
    ok.eq(int(r["committed_atoms"]), 250 * 100_000_000, "the account's commitment")
    code, r = req("POST", "/api/projects/helios/buy", {"payment_atoms": 800 * 100_000_000}, token=buyer_tok)
    ok.eq(code, 409, "the tier cap is cumulative across purchases")
    code, r = req("POST", "/api/projects/helios/buy", {"payment_atoms": 750 * 100_000_000}, token=buyer_tok)
    ok.eq(code, 200, "the rest of the allowance is still spendable")
    for bad, what in (({"txid": "ab" * 32, "token_atoms": 1, "payment_atoms": -5_000_000_000_000}, "a negative payment"),
                      ({"txid": "", "token_atoms": 1, "payment_atoms": 1}, "no txid"),
                      ({"token_atoms": 1, "payment_atoms": 1}, "a missing txid"),
                      ({"txid": [1], "token_atoms": 1, "payment_atoms": 1}, "a txid that is not text"),
                      ({"txid": "ab" * 32, "token_atoms": 0, "payment_atoms": 1}, "no tokens")):
        code, r = req("POST", "/api/projects/helios/confirm", bad, token=buyer_tok)
        ok.eq(code, 400, "%s is refused" % what)
    code, r = req("GET", "/api/me/positions", token=buyer_tok)
    ok.eq(int(r["positions"][0]["committed_atoms"]), 250 * 100_000_000, "the ledger never went down")
    node.utxos[("cc" * 32, 0)] = {"scriptPubKey": {"hex": "5120" + "99" * 32}, "asset": USDX, "valueatoms": 1}
    code, r = req("POST", "/api/projects/helios/confirm", {"txid": "cc" * 32, "token_atoms": 1, "payment_atoms": 1},
                  token=buyer_tok)
    ok.eq(code, 400, "a transaction paying another treasury is refused")
    code, r = req("POST", "/api/projects/helios/confirm",
                  {"txid": "d9" * 32, "token_atoms": 100_000, "payment_atoms": 1}, token=buyer_tok)
    ok.eq(code, 400, "a purchase the node has never seen is refused")
    ok.ok("not seen" in (r.get("error") or ""), "saying so", r.get("error"))
    ok.ok("wait a few seconds" in (r.get("error") or ""),
          "and saying that a just-broadcast purchase may not have arrived yet",
          r.get("error"))
    ok.ok("on chain either way" in (r.get("error") or ""),
          "and that the purchase itself is safe regardless", r.get("error"))
    # A purchase the node knows about, whose treasury output has since been
    # spent: it cannot be checked, and it still happened.
    node.txs["e1" * 32] = {"txid": "e1" * 32, "vin": [], "vout": []}
    code, r = req("POST", "/api/projects/helios/confirm",
                  {"txid": "e1" * 32, "token_atoms": 100_000, "payment_atoms": 1}, token=buyer_tok)
    ok.eq(code, 200, "an unverifiable purchase the node knows is still recorded")
    ok.eq(r["treasury_payment_verified"], None, "and says it could not be checked")
    ok.eq(int(r["purchase"]["payment_atoms"]), 25_000, "but never for less than the covenant's price for the tokens")
    code, r = req("POST", "/api/projects/helios/confirm",
                  {"txid": "e1" * 32, "token_atoms": 100_000, "payment_atoms": 1}, token=buyer_tok)
    ok.eq(code, 200, "recording the same purchase again is accepted")
    ok.eq(r.get("already_recorded"), True, "and says it was already there")
    code, r = req("GET", "/api/me/positions", token=buyer_tok)
    ok.ok(r["total"] >= 1, "positions say how many there are", r["total"])
    ok.ok(r["limit"] and r["limit"] <= 200, "and come back a page at a time", r["limit"])
    pos = r["positions"][0]
    ok.eq(pos["slug"], "helios", "positions list the sale")
    ok.eq(len(pos["purchases"]), 2, "with both purchases")
    ok.eq(int(pos["tokens_atoms"]), 1_000 * 100_000_000 + 100_000, "and the tokens bought")
    code, r = req("GET", "/api/projects/helios")
    ok.eq(r["sale"]["buyers"], 1, "the sale counts its buyers")

    # --- rails ------------------------------------------------------------
    ok.section("rails")
    code, r = req("GET", "/api/rails")
    rails = {x["id"]: x for x in r["rails"]}
    ok.eq(rails["usdx"]["asset"], USDX, "the USDX rail names its asset")
    ok.eq(rails["btc"]["steps"], 2, "and BTC settles in two")
    code, plan = req("POST", "/api/projects/helios/buy", {"token_atoms": 100 * 100_000_000, "rail": "BTC"},
                     token=issuer_tok)
    ok.eq(code, 200, "a BTC-priced quote, rail named in any case")
    ok.eq(plan["quote"]["send_sats"], 39063, "25 USDX at 64,000 USDX/BTC is 39062.5 sats, rounded up")
    ok.ok("0.00039063 BTC" in plan["quote"]["steps"][0], "the steps are in units", plan["quote"]["steps"][0])
    node.rates = {"USDX": 100000000}
    d.app.rails.rate_source._cached = None
    code, r = req("GET", "/api/rails")
    ok.eq({x["id"]: x["available"] for x in r["rails"]}["btc"], False, "without a bitcoin price the BTC rail is unavailable")
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": 100 * 100_000_000, "rail": "btc"}, token=issuer_tok)
    ok.eq(code, 400, "and a BTC quote is refused")
    node.rates = {"SBTC": 6400000000000, "USDX": 100000000}
    d.app.rails.rate_source._cached = None

    # --- reclaim ----------------------------------------------------------
    ok.section("reclaim")
    code, r = req("POST", "/api/projects/helios/reclaim", {}, token=buyer_tok)
    ok.eq(code, 403, "only the issuer may reclaim")
    code, r = req("POST", "/api/projects/helios/reclaim", {}, token=issuer_tok)
    ok.eq(code, 400, "a reclaim before the close is refused")
    ok.ok("not closed" in r["error"], "and explains that the covenant would reject it", r["error"])
    # A height-closed sale, past its close.
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="closing", links={}),
                                            "terms": dict(terms, close_locktime=node.height + 2, reclaim_xonly="44" * 32)},
                  token=issuer_tok)
    ok.eq(code, 201, "a height-closed listing")
    spk2 = r["lock"]["script_pubkey"]
    node.utxos[("f2" * 32, 0)] = {"scriptPubKey": {"hex": spk2}, "asset": TOKEN, "valueatoms": total, "confirmations": 1}
    code, r = req("POST", "/api/projects/closing/lock", {"txid": "f2" * 32, "vout": 0}, token=issuer_tok)
    ok.eq(code, 200, "locked")
    node.height += 5
    code, r = req("GET", "/api/projects/closing")
    ok.eq(r["sale"]["status"], "closed", "past its close the sale reads closed")
    code, r = req("POST", "/api/projects/closing/reclaim", {"fee_inputs": [{"txid": "77" * 32, "vout": 0}], "fee_atoms": 200_000},
                  token=issuer_tok)
    ok.eq(code, 400, "a reclaim needs a destination")
    code, r = req("POST", "/api/projects/closing/reclaim",
                  {"destination_address": buyer_addr, "fee_inputs": [{"txid": "77" * 32, "vout": 0}], "fee_atoms": 200_000},
                  token=issuer_tok)
    ok.eq(code, 400, "change from the fee inputs needs somewhere of its own to go")
    ok.ok("change_address" in (r.get("error") or ""), "and the refusal says which field",
          r.get("error"))
    code, r = req("POST", "/api/projects/closing/reclaim",
                  {"destination_address": buyer_addr, "change_address": ADDR.from_script_pubkey("0014" + "ee" * 20, "tb"),
                   "fee_inputs": [{"txid": "77" * 32, "vout": 0}], "fee_atoms": 200_000},
                  token=issuer_tok)
    ok.eq(code, 200, "after the close a reclaim builds")
    ok.ok("sighash" in r and "leaf" in r and "control_block" in r and "signature" not in r,
          "it hands back what the project signs, and no signature")
    ok.eq(r["locktime"], node.height - 3, "with the covenant's locktime")
    code, p = req("GET", "/api/projects/closing")
    ok.eq(p["sale"]["reclaim_txids"], [r["txid"]], "and the sale remembers the reclaim it built")

    # --- the watcher and the app --------------------------------------------
    ok.section("misc")
    code, r = req("GET", "/api/watcher")
    ok.eq(code, 200, "the watcher reports itself")
    code, r = req("GET", "/api/projects/helios")
    ok.ok(r["address"].startswith("tb1p"), "a sale publishes a bech32m address, not just a scriptPubKey")
    ok.eq(r["verify"]["sell_leaf"], C.derive(C.SaleTerms.from_json(r["sale"]["terms"])).sell_leaf.hex(),
          "and its leaves, so a client can keep them")
    ok.eq(r["node_reachable"], True, "and whether the node answered")

    # --- limits and the headers a client acts on ---------------------------
    ok.section("limits")
    _, _, h = _req(d.base, "GET", "/api/config")
    ok.ok("max-age" in (h.get("Cache-Control") or ""),
          "the config answer may be held for a moment", h.get("Cache-Control"))
    _, _, h = _req(d.base, "GET", "/api/projects")
    ok.eq(h.get("Cache-Control"), "no-store", "the board is never cached")
    saved = d.app.read_limit
    d.app.read_limit = d.server_mod.RateLimit(per_minute=1)
    req("GET", "/api/projects")
    code, r, h = _req(d.base, "GET", "/api/projects")
    ok.eq(code, 429, "a caller reading in a loop is slowed down")
    ok.eq(h.get("Retry-After"), "60", "and told how long to wait")
    code, _, _ = _req(d.base, "GET", "/api/health")
    ok.eq(code, 200, "while health is never the thing that trips the limit")
    d.app.read_limit = saved

    # --- which of a wallet's outputs a covenant can actually spend ---------
    ok.section("outputs")
    node.utxos[("b1" * 32, 0)] = {"scriptPubKey": {"hex": "0014" + "cc" * 20},
                                  "assetcommitment": "0a" * 33,
                                  "valuecommitment": "08" * 33}
    code, r = req("POST", "/api/outputs/check",
                  {"outputs": [{"txid": "77" * 32, "vout": 0},
                               {"txid": "b1" * 32, "vout": 0},
                               {"txid": "b2" * 32, "vout": 7}]}, token=buyer_tok)
    ok.eq(code, 200, "a signed-in caller can ask about its own outputs")
    rows = {(x["txid"], x["vout"]): x for x in r["outputs"]}
    ok.eq(rows[("77" * 32, 0)]["spendable"], True, "an explicit output can be spent")
    ok.eq(rows[("77" * 32, 0)]["asset"], USDX, "and says what it holds")
    ok.eq(rows[("b1" * 32, 0)]["spendable"], False, "a confidential one cannot")
    ok.ok("confidential" in rows[("b1" * 32, 0)]["why"], "and says why",
          rows[("b1" * 32, 0)]["why"])
    ok.eq(rows[("b2" * 32, 7)]["spendable"], False, "nor one that is not there")
    code, r = req("POST", "/api/outputs/check", {"outputs": [{"txid": "77" * 32, "vout": 0}]})
    ok.eq(code, 401, "and it takes a session")

    # --- the board a visitor lands on --------------------------------------
    ok.section("board")
    code, r = req("GET", "/api/projects")
    ok.eq(code, 200, "the board answers")
    ok.ok(r["total"] >= 2, "and says how many listings there are", r["total"])
    ok.eq(len(r["projects"]), r["total"], "with all of them when no page is asked for")
    code, r = req("GET", "/api/projects?status=open")
    ok.ok(all(p["sale"]["status"] in ("live", "partial") for p in r["projects"]),
          "the open filter returns only sales that can be bought")
    code, r = req("GET", "/api/projects?status=finished")
    ok.ok(all(p["sale"]["status"] in ("sold_out", "closed", "reclaimed") for p in r["projects"]),
          "and the finished filter only ones that cannot")
    code, r = req("GET", "/api/projects?limit=1&offset=0")
    ok.eq(len(r["projects"]), 1, "a page holds what was asked for")
    first = r["projects"][0]["slug"]
    code, r = req("GET", "/api/projects?limit=1&offset=1")
    ok.ok(r["projects"] and r["projects"][0]["slug"] != first, "and the next page moves on")
    code, r = req("GET", "/api/projects?q=helios")
    ok.ok("helios" in [p["slug"] for p in r["projects"]],
          "a search finds a listing by name")
    code, r = req("GET", "/api/projects?q=closing")
    ok.eq([p["slug"] for p in r["projects"]], ["closing"], "and by its page name")
    code, r = req("GET", "/api/projects?q=nothing-is-called-this")
    ok.eq(r["projects"], [], "and finds nothing when there is nothing")
    code, r = req("GET", "/api/projects?status=nonsense")
    ok.eq(code, 400, "an unknown filter is refused rather than ignored")
    code, r = req("GET", "/api/projects?limit=abc")
    ok.eq(code, 400, "and so is a page size that is not a number")

    # --- what an operator can and cannot do --------------------------------
    ok.section("operator")
    code, r = req("POST", "/api/projects/helios/flag", {"hidden": True}, token=buyer_tok)
    ok.eq(code, 403, "an ordinary account cannot flag a listing")
    code, r = req("POST", "/api/projects/helios/flag",
                  {"hidden": True, "notice": "Under review."}, token=issuer_tok)
    ok.eq(code, 200, "an operator can")
    ok.ok("covenant" in r["reaches"], "and is told how far that reaches", r["reaches"])
    code, r = req("GET", "/api/projects")
    ok.ok("helios" not in [p["slug"] for p in r["projects"]], "a flagged listing leaves the board")
    code, r = req("GET", "/api/projects/helios")
    ok.eq(code, 200, "but its page still answers")
    ok.eq(r["notice"], "Under review.", "carrying the operator's notice")
    code, r = req("POST", "/api/projects/helios/flag", {"hidden": False}, token=issuer_tok)
    ok.eq(code, 200, "and it can be put back")
    code, r = req("GET", "/api/projects")
    ok.ok("helios" in [p["slug"] for p in r["projects"]], "back on the board")

    # A listing taken off the board has to be findable again, or hiding one is
    # a decision nobody can revisit -- and the action carries who took it.
    code, r = req("POST", "/api/projects/helios/flag",
                  {"hidden": True, "notice": "Under review."}, token=issuer_tok)
    ok.eq(code, 200, "an operator hides it again")
    code, r = req("GET", "/api/projects")
    ok.ok("helios" not in [p["slug"] for p in r["projects"]], "and it is off the board")
    code, r = req("GET", "/api/projects?status=hidden")
    ok.eq(code, 400, "a visitor cannot ask for what is hidden")
    code, r = req("GET", "/api/projects?status=hidden", token=issuer_tok)
    ok.eq(code, 200, "an operator can")
    ok.eq([p["slug"] for p in r["projects"]], ["helios"], "and finds it there")
    ok.eq(r["projects"][0]["hidden"], True, "marked as hidden")
    code, r = req("GET", "/api/projects/helios")
    ok.eq(r["flagged_by"], SH.pubkey_of(d.issuer_sec),
          "the page says which operator flagged it")
    ok.ok(r["flagged_at"], "and when")
    code, r = req("POST", "/api/projects/helios/flag",
                  {"hidden": False, "notice": ""}, token=issuer_tok)
    ok.eq(code, 200, "and it goes back on the board")

    # --- what each path takes ----------------------------------------------
    ok.section("verbs")
    code, r, h = _req(d.base, "OPTIONS", "/api/health")
    ok.eq(code, 204, "OPTIONS answers")
    ok.eq(h.get("Allow"), "GET, HEAD, OPTIONS", "with what that path takes")
    code, r, h = _req(d.base, "OPTIONS", "/api/projects")
    ok.eq(h.get("Allow"), "GET, POST, HEAD, OPTIONS", "and a different list elsewhere")
    code, r, h = _req(d.base, "OPTIONS", "/api/projects/helios/buy")
    ok.eq(h.get("Allow"), "POST, OPTIONS", "a route that takes POST alone does not claim HEAD")
    code, r, h = _req(d.base, "GET", "/api/projects/helios/buy")
    ok.eq(code, 405, "GET on it is refused")
    ok.eq(h.get("Allow"), "POST, OPTIONS", "with the same list OPTIONS gave")
    code, r, h = _req(d.base, "DELETE", "/api/health")
    ok.eq(code, 405, "a verb a path does not take is 405, not 404")
    ok.ok("GET" in (h.get("Allow") or ""), "with the verbs it does take", h.get("Allow"))
    # Every refusal carries a slug beside its sentence, so a client branches on
    # a value rather than on prose that may be reworded.
    for path, method, want_code, want_slug in (
        ("/api/projects/no-such-sale", "GET", 404, "not_found"),
        ("/api/me", "GET", 401, "sign_in_required"),
        ("/api/health", "DELETE", 405, "method_not_allowed"),
        ("/api/projects", "POST", 401, "sign_in_required"),
    ):
        c, body, _ = _req(d.base, method, path, {} if method == "POST" else None)
        ok.eq(c, want_code, "%s %s answers %s" % (method, path, want_code))
        ok.eq((body or {}).get("code"), want_slug, "with the code %r" % want_slug)
    code, r, _ = _req(d.base, "GET", "/api/no-such-thing")
    ok.eq(code, 404, "while a path that does not exist is still 404")
    # PUT went through a hand-written reply that named every verb for every
    # path, contradicting the OPTIONS answer for the same URL and skipping the
    # site's own headers.
    code, r, h = _req(d.base, "PUT", "/api/health")
    ok.eq(code, 405, "PUT is refused")
    ok.eq(h.get("Allow"), "GET, HEAD, OPTIONS", "with the same list OPTIONS gives")
    code, r, h = _req(d.base, "POST", "/api/health", {})
    ok.eq(code, 405, "and so is POST")
    ok.eq(h.get("Allow"), "GET, HEAD, OPTIONS", "with the same list again, HEAD included: the two refusals took different paths")
    ok.eq(h.get("X-Content-Type-Options"), "nosniff",
          "and the site's own headers on it")
    code, r, h = _req(d.base, "POST", "/index.html")
    ok.eq(code, 405, "a static file takes no POST")
    ok.eq(h.get("Allow"), "GET, HEAD, OPTIONS", "and says so")

    # --- a request levod cannot parse --------------------------------------
    #
    # The stdlib answers these before any handler runs, and levod's own logger
    # ran into them: it read a path and a header block that a failed parse
    # never produced, raised inside the logger, and the client got nothing at
    # all -- with the fault printed as a traceback rather than a line.
    ok.section("malformed")
    import socket as _socket
    host, port = d.base.split("//")[1].split(":")
    # A request that never parsed is not an HTTP/1.x request, so the answer to
    # it carries no status line -- that is the protocol, not a fault. What
    # matters is that the client is told something and the service survives.
    for name, raw in (
        ("a request line that is not one", b"BADLINE\r\n\r\n"),
        ("a version this does not speak", b"GET / HTTP/9.9\r\n\r\n"),
    ):
        conn = _socket.create_connection((host, int(port)), timeout=5)
        conn.sendall(raw)
        got = b""
        try:
            while len(got) < 4096:      # headers and body can arrive apart
                chunk = conn.recv(1024)
                if not chunk:
                    break
                got += chunk
        except Exception:
            pass
        conn.close()
        ok.ok(bool(got), "%s is answered at all" % name, got[:60])
        ok.ok(b'{"error"' in got, "in JSON, like everything else here", got[:80])
    code, r = req("GET", "/api/health")
    ok.eq(code, 200, "and the service is still up afterwards")

    # One address cannot take every handler slot.
    #
    # A socket timeout re-arms on every read, so a client sending a byte every
    # few seconds holds a slot indefinitely; sixty-four of them held the site.
    # A reverse proxy is exempt on purpose -- every request behind one arrives
    # from the same address -- so this is the directly-exposed case.
    was_proxies, was_cap = d.app.trusted_proxies, d.app.per_peer
    d.app.trusted_proxies, d.app.per_peer = set(), 2
    held = []
    try:
        for _ in range(2):
            conn = _socket.create_connection((host, int(port)), timeout=5)
            conn.sendall(b"G")                 # a request that never finishes
            held.append(conn)
        time.sleep(0.3)
        conn = _socket.create_connection((host, int(port)), timeout=5)
        conn.sendall(b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n")
        answer = conn.recv(200)
        conn.close()
        ok.ok(b"429" in answer, "a third connection from the same address is refused",
              answer[:60])
        ok.ok(b"too many connections" in answer, "and says why", answer[:80])
        ok.ok(b'"code": "rate_limited"' in answer, "with the documented code, though written by hand", answer[:120])
    finally:
        for conn in held:
            conn.close()
        d.app.trusted_proxies, d.app.per_peer = was_proxies, was_cap

    # --- a file the browser already has ------------------------------------
    #
    # `no-cache` means "ask me before reusing this", and a browser can only ask
    # with a validator. Without one every reload fetched the whole app shell
    # again to be told the same bytes.
    ok.section("caching")
    code, body, h = _req(d.base, "GET", "/index.html")
    ok.eq(code, 200, "the app shell is served")
    tag = h.get("ETag")
    ok.ok(bool(tag), "with a validator", tag)
    code, body, h2 = _req(d.base, "GET", "/index.html", headers={"If-None-Match": tag})
    ok.eq(code, 304, "and a browser holding that version is told so")
    ok.eq(h2.get("ETag"), tag, "with the same validator back")
    code, body, h3 = _req(d.base, "GET", "/index.html",
                          headers={"If-None-Match": '"something-else"'})
    ok.eq(code, 200, "while a different version is sent in full")

    # --- the ledger an issuer can read -------------------------------------
    ok.section("ledger")
    code, r = req("GET", "/api/projects/helios/purchases", token=issuer_tok)
    ok.eq(code, 200, "the issuer can read what Levo recorded for its own sale")
    ok.ok(len(r["purchases"]) >= 1, "with the purchases in it", len(r["purchases"]))
    ok.ok(r["total"] >= len(r["purchases"]), "and a total to page through", r["total"])
    ok.ok(all("account" in e and "txid" in e for e in r["purchases"]),
          "each naming the account and the transaction")
    ok.ok("chain" in r["what_this_is"], "and saying what it is not")
    code, r = req("GET", "/api/projects/helios/purchases", token=buyer_tok)
    ok.eq(code, 403, "a buyer cannot read the whole ledger")
    code, r = req("GET", "/api/me", token=issuer_tok)
    ok.eq(r.get("operator"), True, "an operator is told they are one")
    code, r = req("GET", "/api/me", token=buyer_tok)
    ok.eq(r.get("operator"), False, "and an ordinary account is told it is not")

    # --- the ledger only records purchases that could have happened --------
    ok.section("ledger")
    for body, why in (
            ({"txid": "d1" * 32, "token_atoms": 1, "payment_atoms": 1},
             "a purchase below the covenant's minimum lot"),
            ({"txid": "d2" * 32, "token_atoms": total * 2, "payment_atoms": 1},
             "a purchase larger than the sale ever held")):
        code, r = req("POST", "/api/projects/helios/confirm", body, token=buyer_tok)
        ok.eq(code, 400, "%s is refused" % why)
    code, r = req("POST", "/api/projects/helios/confirm",
                  {"txid": "e1" * 32, "token_atoms": 100_000, "payment_atoms": 1},
                  token=issuer_tok)
    ok.eq(code, 400, "a purchase already recorded by another account is refused")
    ok.ok("another account" in (r.get("error") or ""), "saying so", r.get("error"))

    # --- every write endpoint, fed what a broken client sends --------------
    #
    # The bar is not that levod accepts any of this. It is that every refusal
    # is one levod chose: a 4xx it wrote, rather than a 500 from a shape nobody
    # validated. A handler that reads a field it assumes is a string is one
    # `{"txid": []}` away from a traceback in the journal for anyone who wants
    # one, and that mistake is invisible in review because the happy path is
    # unaffected. This walks the surface instead of trusting the reading.
    ok.section("hostile bodies")
    poison = [
        None, True, False, 0, -1, 2 ** 64, -(2 ** 64), 1.5,
        "", " ", "0", "-0", "00", "1e9", "0x10", "\u0663", "\u00bd", "nan", "Infinity",
        "\x00", "\n", "a" * 5000, "../../etc/passwd", "<script>", "%s", "{}",
        [], {}, [1, 2], {"a": 1}, [[[[[1]]]]],
    ]
    spk = "5120" + "aa" * 32
    made = [0]

    def a_listing():
        """A fresh sale for each endpoint.

        One poisoned body can leave the platform somewhere the next request
        reads as 404 -- a flag that hid the listing, a delete that removed it
        -- and everything after that would be answered by the router rather
        than by the handler under test. levod also caps how many unfunded
        listings one issuer may leave lying around, and refuses terms that
        derive an address another sale already has, so each one differs and
        the last goes before the next arrives.
        """
        if made[0]:
            req("DELETE", "/api/projects/hostile%d" % made[0], None, token=issuer_tok)
        made[0] += 1
        t = dict(terms, min_lot=terms["min_lot"] + made[0])
        code, r = req("POST", "/api/projects",
                      {"project": dict(meta, slug="hostile%d" % made[0]), "terms": t},
                      token=issuer_tok)
        ok.eq(code, 201, "a listing to aim hostile bodies at")
        return "/api/projects/hostile%d" % made[0]

    HERE_BE = [
        ("POST", "/api/auth/challenge", {"account": "x"}, issuer_tok),
        ("POST", "/api/auth/verify", {"message": "x", "signature": "x", "address": "x"}, None),
        ("POST", "/api/stake/challenge", {"staker_pubkey": "02" + "11" * 32}, issuer_tok),
        ("POST", "/api/stake/link",
         {"message": "x", "signature": "x", "staker_pubkey": "02" + "11" * 32}, issuer_tok),
        ("POST", "/api/stake/unlink", {"staker_pubkey": "02" + "11" * 32}, issuer_tok),
        ("POST", "/api/outputs/check", {"outputs": [], "asset": USDX}, issuer_tok),
        ("POST", "/api/projects", {"project": meta, "terms": terms}, issuer_tok),
        ("PATCH", "@", {"summary": "s", "links": {}}, issuer_tok),
        ("POST", "@/lock", {"txid": "aa" * 32, "vout": 0}, issuer_tok),
        ("POST", "@/buy", {"token_atoms": 100_000}, buyer_tok),
        ("POST", "@/transaction",
         {"token_atoms": 100_000, "inputs": [], "fee_atoms": 1000,
          "token_script_pubkey": spk, "change_script_pubkey": spk}, buyer_tok),
        ("POST", "@/reclaim", {"fee_atoms": 1000, "destination": spk}, issuer_tok),
        ("POST", "@/flag", {"hidden": True, "notice": "n"}, issuer_tok),
        ("POST", "@/confirm", {"txid": "bb" * 32, "token_atoms": 100_000}, buyer_tok),
        ("POST", "@/withdraw", {"fee_atoms": 1000, "destination": spk}, issuer_tok),
        ("DELETE", "@", None, issuer_tok),
    ]
    broke, tried = [], 0
    for method, path, template, token in HERE_BE:
        target = path.replace("@", a_listing()) if "@" in path else path
        bodies = []
        if template is None:
            bodies = [None, {}, {"x": 1}, []]
        else:
            for field in list(template):
                bodies += [dict(template, **{field: v}) for v in poison]
            bodies += [{}, [], "string", 5]
        for body in bodies:
            tried += 1
            try:
                code, r = req(method, target, body, token=token)
            except Exception as e:                       # noqa: BLE001
                broke.append("%s %s raised %s" % (method, path, e))
                continue
            if code >= 500:
                broke.append("%s %s -> %d on %s"
                             % (method, path, code, json.dumps(body, default=str)[:120]))
            if code == 404 and "@" in path:
                target = path.replace("@", a_listing())
    ok.eq(broke, [], "%d hostile bodies, and every refusal was levod's own" % tried)

    # --- a purchase Levo built is recorded whether or not the buyer says so --
    #
    # The cap gates planning and the ledger records what happened. A buyer who
    # built through Levo, broadcast, and never confirmed used to keep a ledger
    # of nothing, and was planned the whole cap again as soon as the covenant
    # re-rested. Levo knows the id of everything it builds, so the watcher
    # records those itself when their treasury credit appears.
    ok.section("attribution")
    t4 = dict(terms, min_lot=terms["min_lot"] + 7, reclaim_xonly="44" * 32)
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="quiet"), "terms": t4},
                  token=issuer_tok)
    ok.eq(code, 201, "a sale for a buyer who says nothing")
    qspk = r["lock"]["script_pubkey"]
    node.utxos[("a4" * 32, 0)] = {"scriptPubKey": {"hex": qspk}, "asset": TOKEN,
                                  "valueatoms": total, "confirmations": 1}
    node.unspents.append({"txid": "a4" * 32, "vout": 0, "scriptPubKey": qspk,
                          "amount": total / 1e8, "asset": TOKEN, "height": node.height})
    code, r = req("POST", "/api/projects/quiet/lock", {"txid": "a4" * 32, "vout": 0}, token=issuer_tok)
    ok.eq(code, 200, "funded")
    code, planned = req("POST", "/api/projects/quiet/buy", {"token_atoms": 100 * 100_000_000},
                        token=buyer_tok)
    ok.eq(code, 200, "planned")
    qbody = {"token_atoms": 100 * 100_000_000,
             "buyer": {"token_address": buyer_addr, "change_address": buyer_addr,
                       "inputs": [{"txid": "77" * 32, "vout": 0}],
                       "fee_atoms": planned["fee"]["suggested_atoms"]}}
    code, qbuilt = req("POST", "/api/projects/quiet/transaction", qbody, token=buyer_tok)
    ok.eq(code, 200, "built")
    qtx = qbuilt["txid"]
    ok.ok(len(qtx) == 64, "the transaction id is known before anything is signed")
    _, pos = req("GET", "/api/me/positions", token=buyer_tok)
    quiet = [p for p in pos["positions"] if p["slug"] == "quiet"]
    ok.eq(int(quiet[0]["committed_atoms"]) if quiet else 0, 0, "nothing committed yet")
    d.app.watcher.poll()
    _, pos = req("GET", "/api/me/positions", token=buyer_tok)
    quiet = [p for p in pos["positions"] if p["slug"] == "quiet"]
    ok.eq(int(quiet[0]["committed_atoms"]) if quiet else 0, 0,
          "and still nothing after a poll that saw no broadcast")
    # The buyer broadcasts and walks away: the treasury credit appears.
    node.utxos[(qtx, 0)] = {"scriptPubKey": {"hex": "5120" + TREASURY_PROG}, "asset": USDX,
                            "valueatoms": int(planned["payment_atoms"])}
    d.app.watcher.poll()
    _, pos = req("GET", "/api/me/positions", token=buyer_tok)
    quiet = [p for p in pos["positions"] if p["slug"] == "quiet"]
    ok.eq(int(quiet[0]["committed_atoms"]) if quiet else 0, int(planned["payment_atoms"]),
          "the watcher recorded the purchase against the buyer")
    ok.ok(any(e["txid"] == qtx and e.get("verified") for e in quiet[0]["purchases"]),
          "with the treasury payment checked")
    code, r = req("POST", "/api/projects/quiet/confirm",
                  {"txid": qtx, "token_atoms": 100 * 100_000_000,
                   "payment_atoms": int(planned["payment_atoms"])}, token=buyer_tok)
    ok.eq(code, 200, "the buyer confirming afterwards is fine")
    ok.eq(r.get("already_recorded"), True, "and is told it was already there")
    code, again = req("POST", "/api/projects/quiet/buy", {"token_atoms": 100 * 100_000_000},
                      token=buyer_tok)
    ok.eq(code, 200, "the buyer can plan again")
    ok.eq(int(again["allowance_after_atoms"]),
          int(planned["allowance_after_atoms"]) - int(planned["payment_atoms"]),
          "measured against a cap the recorded purchase has already used")

    # --- a shared link to a sale shows the sale --------------------------
    #
    # A crawler making a preview card runs no JavaScript and reads the head,
    # and the app is one file. levod fills the head in for a sale's own page
    # from what the board publishes, escaped, and for no other page.
    ok.section("head")
    shell = ('<!doctype html><html><head><title>Levo</title>'
             '<meta name="description" content="generic" />'
             '<meta property="og:type" content="website" />'
             '<meta property="og:title" content="Levo" />'
             '<meta property="og:description" content="generic" />'
             '<meta property="og:image" content="/og.png" />'
             '</head><body><noscript>Levo is built in the browser.</noscript>'
             '<div id="root"></div></body></html>')
    (d.webroot / "index.html").write_text(shell, encoding="utf-8")
    code, r = req("PATCH", "/api/projects/helios",
                  {"summary": 'Solar <b>microgrids</b> & "tokens"'}, token=issuer_tok)
    ok.eq(code, 200, "a summary with markup-looking characters is accepted as text")
    code, page, h = _req(d.base, "GET", "/p/helios")
    ok.eq(code, 200, "the sale's page answers")
    text = page.get("raw", "") if isinstance(page, dict) else str(page)
    ok.ok("<title>Helios Grid (HLX) \u00b7 Levo</title>" in text, "with the sale's name in the title", text[:160])
    ok.ok('content="Solar &lt;b&gt;microgrids&lt;/b&gt; &amp; &quot;tokens&quot;"' in text,
          "and its one-liner, escaped, as the description", text[:400])
    ok.ok('property="og:title" content="Helios Grid (HLX) \u00b7 Levo"' in text, "and in the social card")
    ok.ok("og:url" in text and "/p/helios" in text.split("og:url", 1)[1][:120], "with the page's own address")
    ok.ok(re.search(r'og:image" content="http[^"]*/og\.png"', text),
          "and the card's image as a full address, which is what a previewer needs", text[:600])
    code, home, _ = _req(d.base, "GET", "/")
    htext = home.get("raw", "") if isinstance(home, dict) else str(home)
    ok.ok(re.search(r'og:image" content="http[^"]*/og\.png"', htext),
          "the home page's card too", htext[:600])
    ok.ok(re.search(r'og:url" content="http[^"]*/"', htext), "and the home page's card names its own address", htext[:600])
    ok.ok("<title>Levo</title>" in htext, "with the title the bundle carries")
    etag_sale = h.get("ETag")
    code, generic, h2 = _req(d.base, "GET", "/p/nope-not-here")
    gtext = generic.get("raw", "") if isinstance(generic, dict) else str(generic)
    ok.ok("<title>Levo</title>" in gtext, "a page for no sale keeps the generic head")
    ok.eq(code, 404, "and answers 404: the app draws its own not-found page, and the status says so")
    for route, want in (("/nothing-here-at-all", 404), ("/p/helios", 200), ("/p/helios/", 200), ("/sales", 200),
                        ("/how-it-works/", 200), ("/" + "a" * 3000, 404), ("/projects", 200)):
        code, pg, h = _req(d.base, "GET", route)
        ptext = pg.get("raw", "") if isinstance(pg, dict) else str(pg)
        ok.eq(code, want, "%s answers %d" % (route[:30], want))
        ok.ok("<title>" in ptext or want != 200, "with the app shell", ptext[:80])
    code, _, _ = _req(d.base, "GET", "/nothing-here-at-all", headers={"If-None-Match": h.get("ETag") or "x"})
    ok.ok(code != 304, "a not-found page is never answered 304 as if it were the page it is not")
    for route, title, words in (("/projects", "Sales", "The sales on Levo"),
                                ("/how-it-works", "How it works", "not a custodian"),
                                ("/launch", "Launch a project", "staked Sequence"),
                                ("/account", "Account", "your positions")):
        code, pg, _ = _req(d.base, "GET", route)
        ptext = pg.get("raw", "") if isinstance(pg, dict) else str(pg)
        ok.ok("<title>%s \u00b7 Levo</title>" % title in ptext, "%s carries its own title in the head" % route, ptext[:160])
        ok.ok(words in ptext.split("</head>", 1)[0], "and its own first words as the description", ptext[:600])
        ok.ok(('og:url" content="' in ptext) and (route + '"') in ptext.split("og:url", 1)[1][:160],
              "and its own address on the card", ptext[:600])
        code, pg2, _ = _req(d.base, "GET", route + "/")
        p2 = pg2.get("raw", "") if isinstance(pg2, dict) else str(pg2)
        ok.ok("<title>%s \u00b7 Levo</title>" % title in p2, "with or without the trailing slash")
    for route in ("/sales", "/nothing-here-at-all"):
        code, pg, _ = _req(d.base, "GET", route)
        ptext = pg.get("raw", "") if isinstance(pg, dict) else str(pg)
        ok.ok("<title>Levo</title>" in ptext, "%s, which the app redirects or does not have, keeps the generic head" % route)
    ok.ok(etag_sale and etag_sale != h2.get("ETag"), "and the two are different entities to a cache")
    code, _, h3 = _req(d.base, "GET", "/p/helios", headers={"If-None-Match": etag_sale})
    ok.eq(code, 304, "a cache holding the sale's page is told it still holds it")
    req("PATCH", "/api/projects/helios", {"summary": "Solar microgrids, tokenised."}, token=issuer_tok)

    # --- what a crawler asks for first ------------------------------------
    # --- a body that could not be read is malformed, not refused -----------
    ok.section("malformed bodies")
    for raw, needle in ((b"{not json", "not valid JSON"), (b"[]", "must be a JSON object"),
                        (b'{"x":"' + b"a" * (d.server_mod.MAX_BODY + 10) + b'"}', "larger than")):
        code, r, _ = _req(d.base, "POST", "/api/projects", raw=raw, token=issuer_tok)
        ok.eq(code, 400, "a body that cannot be read is a 400")
        ok.eq((r or {}).get("code"), "malformed", "with the code malformed, since it was never understood")
        ok.ok(needle in (r or {}).get("error", ""), "and a sentence saying how", (r or {}).get("error"))

    ok.section("crawlers")
    code, robots, h = _req(d.base, "GET", "/robots.txt")
    rtext = robots.get("raw", "") if isinstance(robots, dict) else str(robots)
    ok.eq(code, 200, "robots.txt answers")
    ok.ok(rtext.startswith("User-agent: *\nAllow: /"), "and allows everything", rtext[:60])
    ok.ok("Sitemap: " in rtext and rtext.split("Sitemap: ", 1)[1].strip().endswith("/sitemap.xml"),
          "and names the sitemap", rtext)
    code, smap, h = _req(d.base, "GET", "/sitemap.xml")
    stext = smap.get("raw", "") if isinstance(smap, dict) else str(smap)
    ok.eq(code, 200, "sitemap.xml answers")
    ok.ok(h.get("Content-Type", "").startswith("application/xml"), "as XML", h.get("Content-Type"))
    ok.ok("<loc>" in stext and "/p/helios</loc>" in stext, "and names the sale's page", stext[:300])
    ok.ok("/projects</loc>" in stext and "/how-it-works</loc>" in stext, "and the board and the explainer")
    code, r = req("POST", "/api/projects/helios/flag", {"hidden": True}, token=issuer_tok)
    ok.eq(code, 200, "an operator takes the sale off the board")
    code, smap, h = _req(d.base, "GET", "/sitemap.xml")
    stext = smap.get("raw", "") if isinstance(smap, dict) else str(smap)
    ok.ok("/p/helios</loc>" not in stext, "and it leaves the sitemap with it")
    code, r = req("POST", "/api/projects/helios/flag", {"hidden": False}, token=issuer_tok)
    ok.eq(code, 200, "and comes back")
    code, _, h = _req(d.base, "HEAD", "/sitemap.xml")
    ok.eq(code, 200, "HEAD works for the sitemap, which is how some crawlers check it")
    code, feed, h = _req(d.base, "GET", "/feed.xml")
    ftext = feed.get("raw", "") if isinstance(feed, dict) else str(feed)
    ok.eq(code, 200, "feed.xml answers")
    ok.ok(h.get("Content-Type", "").startswith("application/atom+xml"), "as Atom", h.get("Content-Type"))
    ok.ok("<entry>" in ftext and "/p/helios</link>" not in ftext and 'href="' in ftext and "/p/helios" in ftext,
          "with an entry linking the sale's page", ftext[:400])
    ok.ok("Helios Grid (HLX) \u00b7 open" in ftext,
          "titled by the sale's name, ticker and the board's word for its state", ftext[:400])
    ok.ok(re.search(r"<updated>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z</updated>", ftext), "and dated in RFC 3339")
    code, r = req("POST", "/api/projects/helios/flag", {"hidden": True}, token=issuer_tok)
    code, feed, h = _req(d.base, "GET", "/feed.xml")
    ftext = feed.get("raw", "") if isinstance(feed, dict) else str(feed)
    ok.ok("/p/helios" not in ftext, "a hidden sale leaves the feed with the board")
    req("POST", "/api/projects/helios/flag", {"hidden": False}, token=issuer_tok)

    # --- the board, once per state rather than once per reader ------------
    ok.section("board cache")
    code, b1, h1 = _req(d.base, "GET", "/api/projects?status=all&limit=5")
    code, b2, h2 = _req(d.base, "GET", "/api/projects?status=all&limit=5")
    ok.eq(h1.get("X-Board-Cache"), "miss", "the first reader renders the board")
    ok.eq(h2.get("X-Board-Cache"), "hit", "the second, moments later, is answered from it")
    ok.eq(b1, b2, "with the same answer")
    code, r = req("PATCH", "/api/projects/helios", {"summary": "Edited under a cached board."}, token=issuer_tok)
    ok.eq(code, 200, "a write lands")
    code, b3, h3 = _req(d.base, "GET", "/api/projects?status=all&limit=50")
    ok.eq(h3.get("X-Board-Cache"), "miss", "and the next board is rendered afresh")
    ok.ok(any(p["summary"] == "Edited under a cached board." for p in b3["projects"]),
          "showing the write, not the cache")
    ok.ok(next(p for p in b3["projects"] if p["slug"] == "helios").get("updated_at"),
          "and the project says when it was last edited")
    code, smap, h = _req(d.base, "GET", "/sitemap.xml")
    stext = smap.get("raw", "") if isinstance(smap, dict) else str(smap)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    ok.ok("/p/helios</loc><lastmod>%s</lastmod>" % today in stext,
          "and the sitemap dates the page by that edit", stext[:400])
    code, b4, h4 = _req(d.base, "GET", "/api/projects?status=all&limit=50", token=issuer_tok)
    ok.eq(h4.get("X-Board-Cache"), "miss", "a different reader kind (the session's own view) is its own entry")
    req("PATCH", "/api/projects/helios", {"summary": "Solar microgrids, tokenised."}, token=issuer_tok)

    # --- the board finds a sale by its asset id ---------------------------
    ok.section("search by id")
    code, r = req("GET", "/api/projects?status=all&q=" + TOKEN)
    ok.ok(any(p["slug"] == "helios" for p in r["projects"]), "the full asset id finds the sale")
    code, r = req("GET", "/api/projects?status=all&q=" + TOKEN[:16].upper())
    ok.ok(any(p["slug"] == "helios" for p in r["projects"]), "so does a prefix of it, in either case")
    code, r = req("GET", "/api/projects?status=all&q=" + "f" * 32)
    ok.eq([p["slug"] for p in r["projects"]], [], "and an id nobody sells finds nothing")

    # --- the promise every answer keeps -----------------------------------
    #
    # doc/api.md: every field ending in _atoms, plus min_lot and total_atoms,
    # is a decimal string on the way out. A walk over the public answers found
    # four stake figures that were not. This walks every answer a client reads
    # and fails on the first number where a string was promised.
    ok.section("wire")
    def walk(o, path, found):
        if isinstance(o, dict):
            for k, v in o.items():
                if (k.endswith("_atoms") or k in ("min_lot", "total_atoms")) and v is not None:
                    if isinstance(v, dict):
                        if any(not isinstance(vv, str) for vv in v.values()):
                            found.append("%s.%s holds a non-string" % (path, k))
                    elif not isinstance(v, str):
                        found.append("%s.%s is %s" % (path, k, type(v).__name__))
                walk(v, path + "." + k, found)
        elif isinstance(o, list):
            for i, v in enumerate(o[:50]):
                walk(v, "%s[%d]" % (path, i), found)
    found = []
    for ep, tok in (("/api/config", None), ("/api/tiers", None), ("/api/rails", None),
                    ("/api/health", None), ("/api/watcher", None),
                    ("/api/projects?status=all&limit=50", None), ("/api/projects/helios", None),
                    ("/api/projects/helios/fee?kind=buy&inputs=1", None),
                    ("/api/me", buyer_tok), ("/api/me/positions", buyer_tok),
                    ("/api/me/projects", issuer_tok), ("/api/projects/helios/purchases", issuer_tok)):
        code, r = req("GET", ep, token=tok)
        ok.eq(code, 200, "wire walk reaches %s" % ep.split("?")[0])
        walk(r, ep.split("?")[0], found)
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": 100 * 100_000_000}, token=buyer_tok)
    walk(r, "/buy", found)
    ok.eq(found, [], "every atom count leaves as a decimal string")

    # --- and a string is taken on the way in, everywhere -------------------
    #
    # The other half of the promise. A listing with every number as a string,
    # decimals included, and a lock naming its output index as "0": both were
    # refused, by checks that asked for an int where an atom count beside
    # them took either.
    ok.section("wire in")
    t5 = {k: (str(v) if isinstance(v, int) else v) for k, v in dict(terms, min_lot=terms["min_lot"] + 11).items()}
    code, r = req("POST", "/api/projects", {"project": dict(meta, slug="strings", decimals="8"), "terms": t5}, token=issuer_tok)
    ok.eq(code, 201, "a listing with every number as a string, decimals included")
    sspk = r["lock"]["script_pubkey"]
    node.utxos[("a5" * 32, 0)] = {"scriptPubKey": {"hex": sspk}, "asset": TOKEN, "valueatoms": total, "confirmations": 1}
    code, r = req("POST", "/api/projects/strings/lock", {"txid": "a5" * 32, "vout": "0"}, token=issuer_tok)
    ok.eq(code, 200, "a lock naming its output index as a string")
    code, r = req("POST", "/api/projects/strings/buy", {"payment_atoms": str(25 * 100_000_000)}, token=buyer_tok)
    ok.eq(code, 200, "a plan by a payment amount given as a string")
    code, r = req("POST", "/api/projects/strings/lock", {"txid": "a5" * 32, "vout": "-1"}, token=issuer_tok)
    ok.eq(code, 400, "and a string that is not an index is still refused")

    # --- a body that is not the documented shape is refused ----------------
    ok.section("shape")
    code, r = req("POST", "/api/outputs/check", {"outputs": "x"}, token=buyer_tok)
    ok.eq(code, 400, "outputs that are not a list are refused, not read as none")
    ok.ok("list" in r.get("error", ""), "saying what shape is wanted", r.get("error"))
    code, r = req("POST", "/api/outputs/check", {"outputs": []}, token=buyer_tok)
    ok.eq(code, 200, "an empty list is an answer about nothing")
    ok.eq(r.get("outputs"), [], "and says so")

    # --- a Lightning listing refuses plain HTTP or loopback receivers --------
    ln_bad = dict(terms, min_lot=terms["min_lot"] + 23,
                  lightning={"receiver_xonly": R_XONLY if "R_XONLY" in locals() else terms["reclaim_xonly"],
                             "receiver_url": "http://127.0.0.1:8098",
                             "btc_num": 1, "btc_den": 1000, "bond_asset": USDX,
                             "bond_atoms": 20_000, "fee_allowance": 10_000})
    code, r = req("POST", "/api/projects",
                  {"project": dict(meta, slug="bad-ln-url"), "terms": ln_bad}, token=issuer_tok)
    ok.eq(code, 400, "a Lightning listing pointing at an unallowlisted local http receiver is refused")
    ok.ok("https" in r.get("error", ""), "saying that https is required", r.get("error"))

    # --- every refusal carries a documented code ---------------------------
    #
    # doc/api.md: a refusal is {code, error}, code from a fixed list a client
    # may branch on. Every write route and the reads that can refuse, each
    # given a body or query it must refuse.
    ok.section("codes")
    documented = {"sign_in_required", "not_allowed", "not_found", "method_not_allowed", "refused",
                  "cap_exceeded", "malformed", "rate_limited", "node_unavailable", "busy", "internal"}
    refusals = [("POST", "/api/auth/verify", {"message": "x", "signature": "x"}, None),
                ("POST", "/api/stake/link", {}, buyer_tok), ("POST", "/api/stake/unlink", {"staker_pubkey": "zz"}, buyer_tok),
                ("POST", "/api/outputs/check", {"outputs": "x"}, buyer_tok), ("POST", "/api/projects", {"project": {}, "terms": {}}, buyer_tok),
                ("PATCH", "/api/projects/nope", {}, buyer_tok), ("DELETE", "/api/projects/nope", None, buyer_tok),
                ("POST", "/api/projects/nope/lock", {}, buyer_tok), ("POST", "/api/projects/nope/buy", {}, buyer_tok),
                ("POST", "/api/projects/nope/transaction", {}, buyer_tok), ("POST", "/api/projects/nope/reclaim", {}, buyer_tok),
                ("POST", "/api/projects/nope/flag", {}, buyer_tok), ("POST", "/api/projects/nope/confirm", {}, buyer_tok),
                ("GET", "/api/projects/nope", None, None), ("GET", "/api/nope", None, None), ("PUT", "/api/health", None, None),
                ("GET", "/api/me", None, None), ("POST", "/api/projects", {"project": {}, "terms": {}}, None),
                ("GET", "/api/projects?status=weird", None, None), ("GET", "/api/projects?limit=abc", None, None)]
    wrong = []
    for m_, path, body, t in refusals:
        code, r = req(m_, path, body, token=t)
        if code < 400:
            wrong.append("%s %s answered %d" % (m_, path, code))
        elif not isinstance(r, dict) or not r.get("code") or not str(r.get("error", "")).strip():
            wrong.append("%s %s -> %d without code and error" % (m_, path, code))
        elif r["code"] not in documented:
            wrong.append("%s %s -> code %r is not documented" % (m_, path, r["code"]))
    ok.eq(wrong, [], "%d refusals, each with a documented code and a sentence" % len(refusals))
    code, r, h = _req(d.base, "GET", "/api/rails")
    ok.ok("max-age=30" in (h.get("Cache-Control") or ""), "rails may be held for half a minute, as the document says")

    # --- 409 carries the allowance, as the document says -------------------
    ok.section("409")
    code, r = req("POST", "/api/projects/helios/buy", {"token_atoms": 4_001 * 100_000_000}, token=buyer_tok)
    ok.eq(code, 409, "a plan past the cap is a 409")
    ok.eq(r.get("code"), "cap_exceeded", "with the documented code")
    ok.ok(isinstance(r.get("allowance_atoms"), str) and r["allowance_atoms"].isdigit(),
          "and the allowance beside it, as a decimal string", r.get("allowance_atoms"))
    ok.eq(r.get("enforced_by"), "levo", "labelled as policy, not consensus")
    ok.ok("tier" in r.get("error", "") and "USDX" in r.get("error", ""),
          "and a sentence naming the tier and the figures", r.get("error"))

    # --- a disk that will not take the write --------------------------------
    #
    # The change is in memory, the store has recorded the failure, health says
    # so, and the watcher retries. The request that carried the write must
    # therefore complete, not turn into a 500 with the change already made.
    ok.section("read-only disk")
    import stat as _stat
    state_dir = d.state.parent
    os.chmod(state_dir, _stat.S_IRUSR | _stat.S_IXUSR)
    try:
        code, r = req("PATCH", "/api/projects/helios", {"summary": "Edited on a read-only disk."}, token=issuer_tok)
        ok.eq(code, 200, "an edit completes although the disk will not take the write")
        code, h = req("GET", "/api/health")
        ok.eq(h["state_file"]["writable"], False, "and health says the file cannot be written")
        ok.ok(h["state_file"]["last_error"], "with the reason", h["state_file"].get("last_error"))
        ok.eq(h["ok"], False, "so the uptime check goes red")
        code, p = req("GET", "/api/projects/helios")
        ok.eq(p["summary"], "Edited on a read-only disk.", "the change is served from memory meanwhile")
    finally:
        os.chmod(state_dir, _stat.S_IRWXU)
    code, r = req("PATCH", "/api/projects/helios", {"summary": "Solar microgrids, tokenised."}, token=issuer_tok)
    ok.eq(code, 200, "the next write, with the disk back, saves")
    code, h = req("GET", "/api/health")
    ok.eq(h["state_file"]["writable"], True, "and health is clean again")

    # --- the statement a wallet is asked to sign ---------------------------
    ok.section("login")
    code, ch = req("POST", "/api/auth/challenge")
    ok.ok("Site: http" in ch["message"], "the login statement names the site it signs in to",
          ch["message"].splitlines()[:2])


def main():
    d = Drill()
    try:
        run(d)
    except Exception:
        d.ok.failed.append("the drill raised:\n" + traceback.format_exc())
    finally:
        d.close()
    return d.ok.report()


if __name__ == "__main__":
    sys.exit(main())
