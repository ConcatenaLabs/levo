"""Lightning receiver and platform guards: slug allowlists, fee-pot caps,
settlement recovery across crashes, incoming HTLC CLTV expiry margins,
receiver URL SSRF/redirect/size bounds, and per-sale tier-cap accounting and
order retention.
"""

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE.parent))

import covenant as C  # noqa: E402
import lnsale as L  # noqa: E402
import market as M  # noqa: E402
import receiver as RCV  # noqa: E402
import sale as S  # noqa: E402
import secp256k1 as EC  # noqa: E402
import store as ST  # noqa: E402
import tiers as T  # noqa: E402
import watcher as W  # noqa: E402
from test_receiver_vest import Arca as StubArca  # noqa: E402

SECRET = int("45" * 32, 16)
R = EC.xonly_pubkey(SECRET)
RECLAIM = EC.xonly_pubkey(int("23" * 32, 16))
TREASURY = EC.xonly_pubkey(int("24" * 32, 16))
BUYER_SEC = int("33" * 32, 16)
BUYER_PUB = "02" + EC.xonly_pubkey(BUYER_SEC).hex()
ISSUER_PUB = "02" + EC.xonly_pubkey(int("12" * 32, 16)).hex()
DEST_SPK = "0014" + "66" * 20
TOKEN = "aa" * 32
USDX = M.DEFAULT_PAYMENT_ASSET
NOW = 1_800_000_000


def _sale_terms(bond_atoms=20_000, fee_allowance=10_000, bond_asset=USDX,
                receiver_url="https://receiver.example/ln", vest_locktime=0,
                total_atoms=1_000_000, receiver_xonly=None, timeout_seconds=21_600):
    ln = {
        "receiver_xonly": (receiver_xonly or R.hex()),
        "receiver_url": receiver_url,
        "btc_num": 1,
        "btc_den": 100,
        "bond_asset": bond_asset,
        "bond_atoms": bond_atoms,
        "fee_allowance": fee_allowance,
        "timeout_seconds": timeout_seconds,
        "vest_locktime": vest_locktime,
    }
    return C.SaleTerms(TOKEN, USDX, 1, 1, TREASURY.hex(), 1_000, NOW + 86_400,
                       RECLAIM.hex(), total_atoms=total_atoms, lightning=ln)


class StubChainNode:
    """Minimal Sequentia node stand-in that tracks unspent outputs and spends
    `vin` entries when `sendrawtransaction` broadcasts a serialized transaction."""

    def __init__(self, state_path=None):
        self.height = 500
        self.median = NOW
        self.utxos = {
            ("cc" * 32, 0): {"confirmations": 6, "amount": 1.0, "asset": USDX},
            ("dd" * 32, 0): {"confirmations": 6, "amount": 0.01, "asset": TOKEN},
        }
        self.sent = []
        self.on_send = None
        self.state_path = state_path

    def txout(self, txid, vout, include_mempool=True):
        return self.utxos.get((txid, int(vout)))

    def chain_height(self):
        return self.height

    def chain_info(self):
        return {"blocks": self.height, "chain": "test", "mediantime": self.median,
                "initialblockdownload": False}

    def median_time(self):
        return self.median

    def min_relay_fee_atoms_per_kvb(self):
        return 100_000

    def call(self, method, *a):
        if method == "getblockchaininfo":
            return {"blocks": self.height, "mediantime": self.median}
        if method == "getblockcount":
            return self.height
        if method == "getblockhash":
            return "00" * 32
        if method == "getblockheader":
            return {"height": self.height, "mediantime": NOW - 600}
        if method == "scantxoutset":
            descriptors = [d[4:-1].lower() for d in (a[1] if len(a) > 1 else ())
                           if isinstance(d, str) and d.startswith("raw(") and d.endswith(")")]
            unspents = []
            if "5120" + R.hex() in descriptors and ("cc" * 32, 0) in self.utxos:
                unspents.append({"txid": "cc" * 32, "vout": 0, "asset": USDX, "amount": 1.0,
                                 "scriptPubKey": "5120" + R.hex()})
            for (txid, vout), u in list(self.utxos.items()):
                raw_spk = u.get("scriptPubKey")
                spk = (raw_spk.get("hex") if isinstance(raw_spk, dict) else (raw_spk or "")).lower()
                if spk and spk in descriptors:
                    entry = {"txid": txid, "vout": vout, "asset": u.get("asset"),
                             "scriptPubKey": spk, "height": u.get("height", self.height)}
                    if "valueatoms" in u:
                        entry["valueatoms"] = u["valueatoms"]
                    elif "amount" in u:
                        entry["amount"] = u["amount"]
                    unspents.append(entry)
            return {"success": True, "unspents": unspents}
        if method == "sendrawtransaction":
            raw_hex = a[0]
            if self.on_send is not None:
                self.on_send(raw_hex)
            txid = _parse_and_spend(self.utxos, raw_hex)
            self.sent.append((txid, raw_hex))
            return txid
        if method == "getfeeexchangerates":
            return {"USDX": 100_000_000, "SBTC": 6_400_000_000_000}
        if method == "dumpassetlabels":
            return {"USDX": USDX}
        if method == "getrawmempool":
            return []
        if method == "getrawtransaction":
            return None
        if method == "getblock":
            return {"tx": list(getattr(self, "mined_txids", ()))}
        raise AssertionError("unexpected node call %s" % method)


def _read_compact_size(b, pos):
    first = b[pos]
    if first < 0xfd:
        return first, pos + 1
    if first == 0xfd:
        return int.from_bytes(b[pos + 1:pos + 3], "little"), pos + 3
    if first == 0xfe:
        return int.from_bytes(b[pos + 1:pos + 5], "little"), pos + 5
    return int.from_bytes(b[pos + 1:pos + 9], "little"), pos + 9


def _parse_and_spend(utxos, raw_hex):
    """Compute the real Elements non-witness txid, remove spent prevouts from
    `utxos`, and add unspent non-fee outputs so lock -> claim / rerest
    transitions mirror a real node's `gettxout(..., include_mempool=True)`."""
    b = bytes.fromhex(raw_hex)
    version = b[:4]
    flag = b[4]
    pos = 5 if flag in (0, 1) else 4
    in_start = pos
    n_in, pos = _read_compact_size(b, pos)
    vins = []
    for _ in range(n_in):
        prev_txid = b[pos:pos + 32][::-1].hex()
        prev_vout = int.from_bytes(b[pos + 32:pos + 36], "little") & 0x3fffffff
        vins.append((prev_txid, prev_vout))
        slen, pos = _read_compact_size(b, pos + 36)
        pos += slen + 4
    n_out, pos = _read_compact_size(b, pos)
    non_fee_vouts = []
    for vout_idx in range(n_out):
        # explicit asset (1 + 32), explicit value (1 + 8), nonce (1 = 0x00)
        pos += 33 + 9 + 1
        spk_len, pos = _read_compact_size(b, pos)
        if spk_len > 0:
            non_fee_vouts.append(vout_idx)
        pos += spk_len
    pos += 4  # locktime
    non_witness = version + b"\x00" + b[in_start:pos]
    txid = hashlib.sha256(hashlib.sha256(non_witness).digest()).digest()[::-1].hex()
    for k in vins:
        utxos.pop(k, None)
    for vout_idx in non_fee_vouts:
        utxos[(txid, vout_idx)] = {"confirmations": 0}
    return txid


class StubLn:
    def __init__(self):
        self.state = "waiting"
        self.cltv_expiry = 240
        self.blockheight = 200
        self.settled = []
        self.cancelled = []
        self.fail_settle = 0

    def hold(self, h, msat):
        pass

    def invoice(self, msat, label, desc, expiry, preimage):
        return {"payment_hash": hashlib.sha256(bytes.fromhex(preimage)).hexdigest(),
                "bolt11": "lnbcrt1test", "expires_at": NOW + expiry}

    def held(self, h):
        out = {"state": self.state, "received_msat": 10 ** 12}
        if self.cltv_expiry is not None:
            out["cltv_expiry"] = self.cltv_expiry
        if self.blockheight is not None:
            out["blockheight"] = self.blockheight
        return out

    def settle(self, h, preimage):
        if self.fail_settle > 0:
            self.fail_settle -= 1
            raise RCV.ReceiverError("transient Lightning RPC timeout during settle")
        self.settled.append((h, preimage))
        self.state = "settled"

    def cancel(self, h):
        self.cancelled.append(h)
        self.state = "cancelled"


class FixedStake:
    """Tier policy with Contributor (cap 1,000) and Founder (cap 100,000, may_list)."""

    def __init__(self, stakes=None):
        self.policy = T.TierPolicy([
            T.Tier(0, "Visitor", 0, 0, False, ""),
            T.Tier(1, "Contributor", 100 * 10 ** 8, 1_000 * 10 ** 8, False, ""),
            T.Tier(2, "Founder", 1_000_000 * 10 ** 8, 100_000 * 10 ** 8, True, ""),
        ], payment_decimals=8)
        self.links = T.StakeLinks()
        self.stakes = dict(stakes or {})

    def standing(self, account):
        atoms = int(self.stakes.get(account, 0))
        tier = self.policy.for_stake(atoms)
        return {"account": account, "stake_atoms": atoms, "tier": tier.to_json()}


# --- 1. Receiver slug allowlist & bond/proceeds validation -------------------

def test_receiver_requires_explicit_slug_allowlist_and_caps_bond(t):
    node, ln = StubChainNode(), StubLn()
    state_dir = Path(tempfile.mkdtemp())
    terms = _sale_terms()
    funding = {"txid": "dd" * 32, "vout": 0, "atoms": 1_000_000}
    asked = []

    def sale_of(slug):
        asked.append(slug)
        return terms, funding

    for empty in (None, [], "", " ,  "):
        try:
            RCV.Receiver(SECRET, ln, node, sale_of, state_dir / "s.json", slugs=empty,
                         now=lambda: NOW)
            t.ok(False, "receiver refuses empty slugs (%r)" % (empty,))
        except RCV.ReceiverError as e:
            t.ok("LEVO_RECEIVER_SLUGS" in str(e),
                 "receiver refuses empty slugs (%r)" % (empty,), str(e))

    rcv = RCV.Receiver(SECRET, ln, node, sale_of, state_dir / "ok.json", slugs=["allowed-sale"],
                       now=lambda: NOW)
    try:
        rcv.invoice("foreign-drain", 1_000, DEST_SPK, DEST_SPK)
        t.ok(False, "receiver refuses a foreign listing that copied its key")
    except RCV.ReceiverError as e:
        t.ok("does not serve" in str(e), "receiver refuses a foreign listing", str(e))
    t.eq(asked, [], "foreign slug is rejected before querying levod")

    inv = rcv.invoice("allowed-sale", 1_000, DEST_SPK, DEST_SPK)
    t.eq(len(inv["payment_hash"]), 64, "allowlisted sale receives an invoice")

    # Excessive bond_atoms is refused even on an allowlisted slug.
    rich_terms = _sale_terms(bond_atoms=500_000, fee_allowance=10_000)
    rcv_cap = RCV.Receiver(SECRET, ln, node, lambda s: (rich_terms, funding),
                           state_dir / "cap.json", slugs=["allowed-sale"],
                           max_bond_atoms=100_000, now=lambda: NOW)
    try:
        rcv_cap.invoice("allowed-sale", 1_000, DEST_SPK, DEST_SPK)
        t.ok(False, "receiver refuses bond_atoms above max_bond_atoms")
    except RCV.ReceiverError as e:
        t.ok("LEVO_RECEIVER_MAX_BOND_ATOMS" in str(e),
             "receiver refuses bond_atoms above max_bond_atoms", str(e))

    # Pinned bond_asset refuses a sale naming another asset for the fee pot.
    other_asset = "ee" * 32
    rcv_asset = RCV.Receiver(SECRET, ln, node, lambda s: (terms, funding),
                             state_dir / "asset.json", slugs=["allowed-sale"],
                             bond_asset=other_asset, now=lambda: NOW)
    try:
        rcv_asset.invoice("allowed-sale", 1_000, DEST_SPK, DEST_SPK)
        t.ok(False, "receiver refuses mismatched bond_asset")
    except RCV.ReceiverError as e:
        t.ok(other_asset in str(e), "receiver refuses mismatched bond_asset", str(e))

    # Order larger than total_atoms is refused.
    try:
        rcv.invoice("allowed-sale", 2_000_000, DEST_SPK, DEST_SPK)
        t.ok(False, "receiver refuses lot larger than total_atoms")
    except RCV.ReceiverError as e:
        t.ok("total allocation" in str(e), "receiver refuses lot larger than total_atoms", str(e))

    # Mid-order term swap (levod mutating bond_atoms after invoice was issued) is refused
    # and cancels the held payment without spending receiver funds.
    mutable = {"terms": _sale_terms(bond_atoms=20_000, fee_allowance=10_000)}
    ln_swap, node_swap = StubLn(), StubChainNode()
    rcv_swap = RCV.Receiver(SECRET, ln_swap, node_swap, lambda s: (mutable["terms"], funding),
                            state_dir / "swap.json", slugs=["allowed-sale"],
                            max_bond_atoms=100_000, now=lambda: NOW)
    h_swap = rcv_swap.invoice("allowed-sale", 1_000, DEST_SPK, DEST_SPK)["payment_hash"]
    mutable["terms"] = _sale_terms(bond_atoms=90_000, fee_allowance=10_000)
    ln_swap.state = "accepted"
    done = rcv_swap.poll()
    t.eq(done[0][:2], ("cancelled", h_swap), "mid-order bond_atoms mutation cancels the hold")
    t.eq(node_swap.sent, [], "no on-chain lock is broadcast when published bond_atoms drifted")
    t.eq(ln_swap.cancelled, [h_swap], "held payment is failed back to the buyer")


def test_receiver_cli_fails_closed_without_slugs(t):
    key_file = Path(tempfile.mkdtemp()) / "key"
    key_file.write_text("%064x\n" % SECRET)
    env = dict(os.environ,
               LEVO_RECEIVER_KEY_FILE=str(key_file),
               LEVO_RECEIVER_LIGHTNING="lightning-cli",
               LEVO_RECEIVER_LEVO="http://127.0.0.1:8099",
               LEVO_RECEIVER_SLUGS="")
    r = subprocess.run([sys.executable, str(ROOT / "levod" / "receiver.py")],
                       capture_output=True, text=True, env=env, timeout=15)
    t.eq(r.returncode, RCV.BAD_CONFIG_EXIT, "receiver CLI exits 78 when LEVO_RECEIVER_SLUGS is empty")
    t.ok("LEVO_RECEIVER_SLUGS" in r.stderr, "and explains that LEVO_RECEIVER_SLUGS is required",
         r.stderr)


# --- 2. SSRF, DNS-rebinding IP pinning, redirects, and byte caps -------------

def test_receiver_url_ssrf_redirects_and_response_limits(t):
    # Strict URL syntax refusals enforced on listing and receiver dialing.
    for bad, what in (
        ("ftp://receiver.example", "non-http scheme"),
        ("https://", "missing host"),
        ("https://user:pw@receiver.example", "embedded credentials"),
        ("https://receiver.example/ln?foo=1", "query string"),
        ("https://receiver.example/ln#frag", "fragment"),
        ("https://receiver.example:70000", "port out of range"),
        ("https://receiver.example/a/../b", "relative path traversal"),
        ("https://receiver.example/ln\r\nX-Evil: 1", "control characters"),
    ):
        try:
            L._check_receiver_url_syntax(bad)
            t.ok(False, "_check_receiver_url_syntax refuses %s" % what)
        except ValueError:
            t.ok(True, "_check_receiver_url_syntax refuses %s" % what)

    # Blocked IP classes (IPv4 + IPv6 + mapped/translated/metadata).
    blocked_ips = [
        "0.0.0.0", "127.0.0.1", "127.255.255.1", "10.0.0.1", "100.64.0.1",
        "100.100.100.200", "169.254.169.254", "172.16.0.1", "172.31.255.1",
        "192.168.1.1", "198.18.0.1", "224.0.0.1", "240.0.0.1", "255.255.255.255",
        "::", "::1", "::127.0.0.1", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
        "::ffff:10.0.0.1", "64:ff9b::127.0.0.1", "64:ff9b:1::1", "100::1",
        "2001::1", "2001:db8::1", "2002:7f00:1::", "fc00::1", "fd00:ec2::254",
        "fe80::1", "febf::1", "fe80::1%eth0", "ff02::1",
    ]
    for ip in blocked_ips:
        t.eq(M._is_public_ip(ip), False, "non-public IP %s is blocked" % ip)
    for pub in ("1.1.1.1", "93.184.216.34", "::ffff:93.184.216.34",
                "2606:4700:4700::1111", "2001:4860:4860::8888"):
        t.eq(M._is_public_ip(pub), True, "public IP %s is permitted" % pub)

    state_dir = Path(tempfile.mkdtemp())
    stake = FixedStake({ISSUER_PUB: 2_000_000 * 10 ** 8, BUYER_PUB: 1_000 * 10 ** 8})
    node = StubChainNode()

    dns_table = {}
    dns_calls = []

    def fake_resolver(host, port, family=0, socktype=0):
        dns_calls.append((host, port))
        ips = dns_table.get(host)
        if not ips:
            raise socket.gaierror("unknown host")
        out = []
        for ip in ips:
            af = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if af == socket.AF_INET6 else (ip, port)
            out.append((af, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
        return out

    plat = M.Platform(ST.Store(state_dir / "p.json"), stake, None, node,
                      payment_asset=USDX, payment_label="USDX", resolver=fake_resolver,
                      receiver_timeout=1.5)
    meta = {"slug": "ssrf-check", "name": "Solar Grid", "ticker": "SLR",
            "summary": "s", "description": "d"}

    # Plain HTTP is refused by default even when resolving to a public IP.
    dns_table["pub.example"] = ["93.184.216.34"]
    try:
        plat.list_project(ISSUER_PUB, meta,
                          _sale_terms(receiver_url="http://pub.example:8098").to_json())
        t.ok(False, "plain http receiver_url is refused in production mode")
    except M.PlatformError as e:
        t.ok("https" in str(e), "plain http receiver_url is refused in production mode", str(e))

    # HTTPS resolving to any private/loopback/metadata IP (including mixed A records) is refused.
    for host, ips in (
        ("loop.example", ["127.0.0.1"]),
        ("meta.example", ["169.254.169.254"]),
        ("ula.example", ["fd00:ec2::254"]),
        ("mixed.example", ["93.184.216.34", "10.0.0.5"]),
    ):
        dns_table[host] = ips
        try:
            plat.list_project(ISSUER_PUB, meta,
                              _sale_terms(receiver_url="https://" + host).to_json())
            t.ok(False, "https://%s (%s) is refused at listing" % (host, ips))
        except M.PlatformError as e:
            t.ok("non-public IP" in str(e), "https://%s is refused at listing" % host, str(e))

    # DNS-rebinding defense: listed while resolving to a public IP, then rebound
    # to 127.0.0.1 before lightning_reserve is called -> fails closed with zero sockets opened.
    dns_table["rebind.example"] = ["93.184.216.34"]
    p = plat.list_project(ISSUER_PUB, meta,
                          _sale_terms(receiver_url="https://rebind.example").to_json())
    node.utxos[("f1" * 32, 0)] = {"scriptPubKey": {"hex": p.sale.script_pubkey},
                                  "asset": TOKEN, "valueatoms": 1_000_000, "confirmations": 2}
    plat.confirm_lock(ISSUER_PUB, "ssrf-check", "f1" * 32, 0)
    dns_table["rebind.example"] = ["127.0.0.1"]
    dns_calls.clear()
    try:
        plat.lightning_reserve(BUYER_PUB, "ssrf-check",
                               {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
        t.ok(False, "DNS rebinding to 127.0.0.1 at reserve time is refused")
    except M.PlatformError as e:
        t.ok("non-public IP" in str(e), "DNS rebinding to 127.0.0.1 is refused", str(e))
    t.eq(len(dns_calls), 1, "DNS was resolved once and rejected before connecting")

    # Spin up real local HTTP servers to verify:
    # 1. Exact LEVOD_LOCAL_RECEIVERS scoping (other loopback ports stay blocked)
    # 2. HTTP 302/307 redirects to loopback are never followed
    # 3. Oversized 200 and 500 bodies (> MAX_RECEIVER_ANSWER) are cut off cleanly
    # 4. Hanging servers hit the finite timeout
    secret_hits = []

    class SecretInternalHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            secret_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"secret":true}')

        do_POST = do_GET

    mode = {"what": "redirect", "target": ""}

    class MaliciousReceiverHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _handle(self):
            clen = int(self.headers.get("Content-Length") or 0)
            if clen > 0:
                self.rfile.read(clen)
            w = mode["what"]
            if w == "redirect":
                self.send_response(307)
                self.send_header("Location", mode["target"])
                self.end_headers()
                return
            if w == "huge200":
                payload = b'{"pad":"' + (b"x" * (M.MAX_RECEIVER_ANSWER + 4096)) + b'"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except OSError:
                    pass
                return
            if w == "huge500":
                payload = b"E" * (M.MAX_RECEIVER_ANSWER + 4096)
                self.send_response(500)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except OSError:
                    pass
                return
            if w == "reset500":
                self.send_response(500)
                self.send_header("Content-Length", "4096")
                self.end_headers()
                try:
                    self.wfile.write(b'{"error":"partial')
                    self.wfile.flush()
                    time.sleep(0.6)
                except OSError:
                    pass
                return
            if w == "drip200":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "4096")
                self.end_headers()
                for _ in range(40):
                    try:
                        self.wfile.write(b" ")
                        self.wfile.flush()
                    except OSError:
                        return
                    time.sleep(0.05)
                return
            if w == "bad_hash":
                body = json.dumps({"amount_msat": 10_000, "payment_hash": "../../secret",
                                   "bolt11": "lnbc1", "expires_at": NOW + 600}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if w == "newline_hash":
                body = json.dumps({"amount_msat": 10_000, "payment_hash": ("ab" * 32) + "\n",
                                   "bolt11": "lnbc1", "expires_at": NOW + 600}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if w == "hang":
                time.sleep(1.2)
                return

        do_POST = _handle
        do_GET = _handle

    secret_srv = ThreadingHTTPServer(("127.0.0.1", 0), SecretInternalHandler)
    mal_srv = ThreadingHTTPServer(("127.0.0.1", 0), MaliciousReceiverHandler)
    threading.Thread(target=secret_srv.serve_forever, daemon=True).start()
    threading.Thread(target=mal_srv.serve_forever, daemon=True).start()
    try:
        secret_url = "http://127.0.0.1:%d" % secret_srv.server_address[1]
        mal_url = "http://127.0.0.1:%d" % mal_srv.server_address[1]
        mode["target"] = secret_url + "/internal-rpc"

        plat2 = M.Platform(ST.Store(state_dir / "p2.json"), stake, None, node,
                           payment_asset=USDX, payment_label="USDX",
                           local_receivers=(mal_url,), receiver_timeout=0.4)
        # Non-allowlisted loopback port is still refused!
        try:
            plat2.list_project(ISSUER_PUB, dict(meta, slug="wrong-port"),
                               _sale_terms(receiver_url=secret_url).to_json())
            t.ok(False, "unallowlisted loopback port is refused")
        except M.PlatformError:
            t.ok(True, "unallowlisted loopback port is refused")

        p2 = plat2.list_project(ISSUER_PUB, dict(meta, slug="mal-sale"),
                                _sale_terms(receiver_url=mal_url).to_json())
        node.utxos[("f2" * 32, 0)] = {"scriptPubKey": {"hex": p2.sale.script_pubkey},
                                      "asset": TOKEN, "valueatoms": 1_000_000, "confirmations": 2}
        plat2.confirm_lock(ISSUER_PUB, "mal-sale", "f2" * 32, 0)

        # 307 redirect to internal loopback port fails closed; secret_srv receives 0 hits.
        mode["what"] = "redirect"
        try:
            plat2.lightning_reserve(BUYER_PUB, "mal-sale",
                                    {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
            t.ok(False, "HTTP 307 redirect to internal port is refused")
        except M.PlatformError as e:
            t.ok("redirected" in str(e), "HTTP 307 redirect is refused", str(e))
        t.eq(secret_hits, [], "redirect target was never contacted")

        # Oversized 200 response is refused.
        mode["what"] = "huge200"
        try:
            plat2.lightning_reserve(BUYER_PUB, "mal-sale",
                                    {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
            t.ok(False, "oversized 200 response is refused")
        except M.PlatformError as e:
            t.ok("larger than" in str(e), "oversized 200 response is refused", str(e))

        # Oversized 500 error body is bounded and refused cleanly.
        mode["what"] = "huge500"
        try:
            plat2.lightning_reserve(BUYER_PUB, "mal-sale",
                                    {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
            t.ok(False, "oversized 500 response is refused")
        except M.PlatformError as e:
            t.ok("status 500" in str(e), "oversized 500 response is bounded and refused", str(e))

        # Stalled / reset 500 error body converts cleanly to PlatformError (never raw socket errors).
        mode["what"] = "reset500"
        try:
            plat2.lightning_reserve(BUYER_PUB, "mal-sale",
                                    {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
            t.ok(False, "stalled 500 error body is refused")
        except M.PlatformError as e:
            t.ok("receiver" in str(e), "stalled 500 error body raises clean PlatformError", str(e))

        # Slow-drip 200 body (1 byte every 50ms) hits the inescapable wall-clock deadline!
        mode["what"] = "drip200"
        t0 = time.monotonic()
        try:
            plat2.lightning_reserve(BUYER_PUB, "mal-sale",
                                    {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
            t.ok(False, "slow-drip 200 response hits wall-clock deadline")
        except M.PlatformError as e:
            t.ok("timed out" in str(e), "slow-drip 200 response hits wall-clock deadline", str(e))
        t.ok(time.monotonic() - t0 < 1.2, "wall-clock deadline cut off slow-drip stream")

        # Non-hex payment_hash from receiver is refused (including trailing newline!).
        for bad_mode in ("bad_hash", "newline_hash"):
            mode["what"] = bad_mode
            try:
                plat2.lightning_reserve(BUYER_PUB, "mal-sale",
                                        {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
                t.ok(False, "%s payment_hash is refused" % bad_mode)
            except M.PlatformError as e:
                t.ok("64-hex payment hash" in str(e), "%s payment_hash is refused" % bad_mode, str(e))

        # Hanging receiver triggers finite timeout.
        mode["what"] = "hang"
        t0 = time.monotonic()
        try:
            plat2.lightning_reserve(BUYER_PUB, "mal-sale",
                                    {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
            t.ok(False, "hanging receiver times out")
        except M.PlatformError as e:
            t.ok("cannot be reached" in str(e), "hanging receiver times out", str(e))
        t.ok(time.monotonic() - t0 < 3.0, "timeout bounded request duration")
    finally:
        secret_srv.shutdown()
        mal_srv.shutdown()


# --- 3. Settle-after-claim durability & HTLC CLTV expiry margins --------------

def test_settle_retries_after_claim_broadcast_and_across_restart(t):
    state_path = Path(tempfile.mkdtemp()) / "receiver-state.json"
    node, ln = StubChainNode(state_path=state_path), StubLn()
    terms = _sale_terms()
    funding = {"txid": "dd" * 32, "vout": 0, "atoms": 1_000_000}
    rcv = RCV.Receiver(SECRET, ln, node, lambda s: (terms, funding), state_path,
                       slugs=["helios"], now=lambda: NOW)

    inv = rcv.invoice("helios", 10_000, DEST_SPK, DEST_SPK)
    h = inv["payment_hash"]
    ln.state = "accepted"

    # Poll 1: payment held -> receiver locks lot on chain.
    done = rcv.poll()
    t.eq(done[0][:2], ("reserved", h), "held payment locks lot")
    reserve_txid = rcv.lots[h]["reserve_txid"]
    node.utxos[(reserve_txid, 0)] = {"confirmations": 1}

    # Verify on-disk persistence happens BEFORE sendrawtransaction broadcasts claim!
    persisted_before_send = {}

    def check_persisted(_raw):
        saved = json.loads(state_path.read_text())["lots"][h]
        persisted_before_send["state"] = saved.get("state")
        persisted_before_send["claim_txid"] = saved.get("claim_txid")

    node.on_send = check_persisted
    # Fail settle twice: once in this process, once after a full restart from disk!
    ln.fail_settle = 2
    done = rcv.poll()
    t.eq(done, [], "transient settle failure does not report delivered prematurely")
    t.eq(persisted_before_send.get("state"), "claiming",
         "claiming state was persisted to disk BEFORE sendrawtransaction")
    t.ok(bool(persisted_before_send.get("claim_txid")),
         "deterministic claim_txid was persisted BEFORE sendrawtransaction")
    t.eq(node.txout(reserve_txid, 0), None,
         "claim spend consumed reserve_txid:0 in the node's UTXO set")
    t.eq(ln.settled, [], "HTLC has not settled yet because settle raised")

    # Simulate process restart from state_path while reserve_txid:0 is already spent!
    node.on_send = None
    rcv_restarted = RCV.Receiver(SECRET, ln, node, lambda s: (terms, funding), state_path,
                                 slugs=["helios"], now=lambda: NOW)
    # Second settle attempt still fails once: order stays in claiming and is not abandoned.
    t.eq(rcv_restarted.poll(), [], "second transient settle failure keeps order active")
    t.eq(rcv_restarted.lots[h]["state"], "claiming", "order remains in claiming state")

    # Third poll succeeds even though node.txout(reserve_txid, 0) is None!
    done = rcv_restarted.poll()
    t.eq(done[0][:2], ("delivered", h),
         "receiver retries settle after reserve_txid:0 is spent and completes delivery")
    t.eq(len(ln.settled), 1, "holdinvoicesettle succeeded with the preimage")
    t.eq(rcv_restarted.lots[h]["state"], "delivered", "order state is now delivered")


def test_cltv_margin_enforced_before_reserve_claim_and_vest(t):
    state_dir = Path(tempfile.mkdtemp())
    terms = _sale_terms()
    funding = {"txid": "dd" * 32, "vout": 0, "atoms": 1_000_000}

    # Case A: incoming HTLC arrives with insufficient CLTV margin (or missing cltv_expiry)
    # -> cancelled immediately at `issued`, zero on-chain transactions broadcast.
    for cltv_exp, desc in ((200 + RCV.MIN_HTLC_CLTV_BLOCKS - 1, "tight CLTV"),
                           (None, "missing CLTV")):
        node, ln = StubChainNode(), StubLn()
        ln.blockheight = 200
        ln.cltv_expiry = cltv_exp
        rcv = RCV.Receiver(SECRET, ln, node, lambda s: (terms, funding),
                           state_dir / ("a-%s.json" % cltv_exp), slugs=["helios"],
                           now=lambda: NOW)
        h = rcv.invoice("helios", 10_000, DEST_SPK, DEST_SPK)["payment_hash"]
        ln.state = "accepted"
        done = rcv.poll()
        t.eq(done[0][:2], ("cancelled", h), "refuses lock on %s" % desc)
        t.eq(node.sent, [], "broadcasts no lock transaction on %s" % desc)
        t.eq(ln.cancelled, [h], "fails held payment back on %s" % desc)

    # Case B: CLTV margin was adequate when locking, then Bitcoin blocks advance while
    # waiting for Sequentia confirmation so remaining CLTV drops below MIN_HTLC_CLTV_BLOCKS
    # -> receiver refuses to broadcast build_claim (keeps preimage secret!), cancels the
    # held HTLC, and re-rests the tokens back to the sale after the lock timeout!
    node, ln = StubChainNode(), StubLn()
    ln.blockheight = 200
    ln.cltv_expiry = 225
    rcv = RCV.Receiver(SECRET, ln, node, lambda s: (terms, funding),
                       state_dir / "b.json", slugs=["helios"], now=lambda: NOW)
    h = rcv.invoice("helios", 10_000, DEST_SPK, DEST_SPK)["payment_hash"]
    ln.state = "accepted"
    t.eq(rcv.poll()[0][0], "reserved", "lot locks while CLTV margin is 25 blocks")
    reserve_txid = rcv.lots[h]["reserve_txid"]
    node.utxos[(reserve_txid, 0)] = {"confirmations": 1}
    # Advance Bitcoin tip so only 5 blocks remain (< MIN_HTLC_CLTV_BLOCKS = 12).
    ln.blockheight = 220
    sent_before = len(node.sent)
    t.eq(rcv.poll(), [], "claim is NOT broadcast when HTLC is near CLTV expiry")
    t.eq(len(node.sent), sent_before, "preimage-revealing claim tx was never sent")
    t.eq(ln.cancelled, [h], "held HTLC is cancelled cleanly instead")
    t.eq(ln.settled, [], "nothing settled")
    # Once the Sequentia lock timeout passes, receiver re-rests tokens to sale.
    node.median = NOW + 30_000
    done = rcv.poll()
    t.eq(done[0][:2], ("returned", h), "expired lock re-rests tokens back to the sale")

    # Case C: Vesting sale enforces MIN_VEST_CLTV_BLOCKS (18) before every _distribute
    # call, including when transitioning out of `boarding` with 12..17 blocks left!
    for rem_blocks in (17, 12):
        vterms = _sale_terms(vest_locktime=NOW + 10 * 86_400)
        node_v, ln_v, arca_v = StubChainNode(), StubLn(), StubArca()
        ln_v.blockheight = 200
        ln_v.cltv_expiry = 200 + RCV.MIN_VEST_CLTV_BLOCKS
        rcv_v = RCV.Receiver(SECRET, ln_v, node_v, lambda s: (vterms, funding),
                             state_dir / ("v-%d.json" % rem_blocks), slugs=["vest"],
                             arca=arca_v, now=lambda: NOW)
        hv = rcv_v.invoice("vest", 10_000, DEST_SPK, DEST_SPK, BUYER_PUB)["payment_hash"]
        ln_v.state = "accepted"
        t.eq(rcv_v.poll()[0][0], "stocking",
             "vesting lot stocks while CLTV margin is 18 blocks (rem=%d test)" % rem_blocks)
        stock_txid = rcv_v.lots[hv]["stock_txid"]
        node_v.utxos[(stock_txid, 0)] = {"confirmations": 1}
        t.eq(rcv_v.poll()[0][0], "boarding",
             "vesting lot boards while CLTV margin is 18 blocks (rem=%d test)" % rem_blocks)
        # Advance Bitcoin tip so `rem_blocks` (17 or 12, both < 18) remain in `boarding`.
        ln_v.blockheight = ln_v.cltv_expiry - rem_blocks
        done = rcv_v.poll()
        t.eq(done[0][:2], ("cancelled", hv),
             "boarding refuses _distribute when %d (<18) CLTV blocks remain" % rem_blocks)
        t.eq([c for c in arca_v.calls if isinstance(c, tuple) and c[0] == "distribute"], [],
             "Arca distribute is never called with %d blocks remaining" % rem_blocks)
        t.eq(ln_v.cancelled, [hv],
             "vesting payment is cancelled back to buyer (%d blocks left)" % rem_blocks)


# --- 4. Per-sale tier caps & non-evicting sale.lots ---------------------------

def test_lightning_orders_count_against_tier_caps_and_preserve_paid_orders(t):
    state_dir = Path(tempfile.mkdtemp())
    # Buyer is Contributor (cap = 1,000 USDX = 100,000,000,000 atoms); price is 1:1.
    cap_atoms = 1_000 * 10 ** 8
    buyers = {ISSUER_PUB: 2_000_000 * 10 ** 8, BUYER_PUB: 200 * 10 ** 8}
    many_buyers = []
    for i in range(45):
        pk = "02" + EC.xonly_pubkey(1000 + i).hex()
        buyers[pk] = 200 * 10 ** 8
        many_buyers.append(pk)
    stake = FixedStake(buyers)
    node = StubChainNode()

    orders_db = {}
    order_seq = {"n": 0}
    slow_invoice = {"delay": 0.0}

    class StubReceiverHTTP(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if slow_invoice["delay"]:
                time.sleep(slow_invoice["delay"])
            b = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            order_seq["n"] += 1
            pre = hashlib.sha256(("pre-%d" % order_seq["n"]).encode()).digest()
            h = hashlib.sha256(pre).hexdigest()
            sats = -(-int(b["token_atoms"]) * 1 // 100)
            rec = {"state": "issued", "held": False, "preimage": pre.hex(),
                   "expires_at": int(time.time()) + 600}
            orders_db[h] = rec
            self._send(200, {"payment_hash": h, "amount_msat": sats * 1000,
                             "bolt11": "lnbc1%d" % order_seq["n"],
                             "expires_at": rec["expires_at"]})

        def do_GET(self):
            h = self.path.rsplit("/", 1)[-1]
            rec = orders_db.get(h)
            if not rec:
                return self._send(400, {"error": "unknown hash"})
            self._send(200, rec)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), StubReceiverHTTP)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        rurl = "http://127.0.0.1:%d" % srv.server_address[1]
        store_path = state_dir / "levo.json"
        plat = M.Platform(ST.Store(store_path), stake, None, node,
                          payment_asset=USDX, payment_label="USDX",
                          local_receivers=(rurl,))
        terms_dict = _sale_terms(receiver_url=rurl, total_atoms=100_000 * 10 ** 8).to_json()
        terms_dict["min_lot"] = 10 * 10 ** 8
        p = plat.list_project(ISSUER_PUB, {"slug": "cap-sale", "name": "Cap Sale",
                                           "ticker": "CPS", "summary": "s", "description": "d"},
                              terms_dict)
        node.utxos[("e1" * 32, 0)] = {"scriptPubKey": {"hex": p.sale.script_pubkey},
                                      "asset": TOKEN, "valueatoms": 100_000 * 10 ** 8,
                                      "confirmations": 3}
        plat.confirm_lock(ISSUER_PUB, "cap-sale", "e1" * 32, 0)

        # 1. Ordering 600 tokens holds 600 USDX of the buyer's 1,000 USDX cap.
        lot1 = plat.lightning_reserve(BUYER_PUB, "cap-sale",
                                      {"token_atoms": str(600 * 10 ** 8),
                                       "token_script_pubkey": DEST_SPK})["lot"]
        h1 = lot1["payment_hash"]
        tier = plat.stake.policy.for_stake(200 * 10 ** 8)
        t.eq(p.sale.allowance_for(BUYER_PUB, tier), 400 * 10 ** 8,
             "in-flight Lightning order holds 600 of the buyer's 1,000 cap")

        # Another 500 over Lightning (or direct buy!) exceeds remaining 400 -> CapExceeded!
        for fn, label in (
            (lambda: plat.lightning_reserve(BUYER_PUB, "cap-sale",
                                            {"token_atoms": str(500 * 10 ** 8),
                                             "token_script_pubkey": DEST_SPK}),
             "Lightning order past remaining tier cap"),
            (lambda: plat.plan_buy(BUYER_PUB, "cap-sale", token_atoms=500 * 10 ** 8),
             "direct purchase past Lightning-held tier cap"),
        ):
            try:
                fn()
                t.ok(False, "%s is refused" % label)
            except S.CapExceeded as e:
                t.eq(e.allowance_atoms, 400 * 10 ** 8, "%s reports exact remaining allowance" % label)

        # 2. Once delivered,Watcher.poll() records it permanently into sale.allocations
        # and sale.purchases without double-counting!
        claim1 = "c1" * 32
        orders_db[h1].update(state="delivered", reserve_txid="b1" * 32, bond_vout=2,
                             claim_txid=claim1)
        W.Watcher(plat, node).poll()
        t.eq(p.sale.allocations.get(BUYER_PUB), 600 * 10 ** 8,
             "watcher records delivered Lightning order into sale.allocations")
        t.eq(p.sale.allowance_for(BUYER_PUB, tier), 400 * 10 ** 8,
             "delivered order is counted once (not double-subtracted)")
        t.eq(len(p.sale.purchases.get(BUYER_PUB, [])), 1,
             "delivered Lightning order is recorded in sale.purchases")

        # 3. Concurrent parallel lightning_reserve calls cannot race past remaining 400 cap!
        slow_invoice["delay"] = 0.15
        results, errs = [], []

        def try_order():
            try:
                r = plat.lightning_reserve(BUYER_PUB, "cap-sale",
                                           {"token_atoms": str(300 * 10 ** 8),
                                            "token_script_pubkey": DEST_SPK})
                results.append(r["lot"]["payment_hash"])
            except Exception as e:
                errs.append(e)

        threads = [threading.Thread(target=try_order) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(5)
        slow_invoice["delay"] = 0.0
        t.eq(len(results), 1, "only 1 of 4 concurrent 300-USDX orders fits in 400-USDX allowance")
        t.eq(len(errs), 3, "the other 3 concurrent orders are refused by the pre-HTTP cap hold")
        t.ok(all(isinstance(e, S.CapExceeded) for e in errs), "all 3 refused with CapExceeded")

        # Expire that unpaid 300-USDX invoice -> buyer's 400-USDX headroom is restored!
        orders_db[results[0]]["state"] = "expired"
        plat.lightning_status("cap-sale", results[0])
        t.eq(p.sale.allowance_for(BUYER_PUB, tier), 400 * 10 ** 8,
             "expired unpaid invoice restores buyer's cap headroom")

        # 4. Per-account unpaid invoice bound (MAX_UNPAID_LOTS_PER_ACCOUNT = 4).
        acct0 = many_buyers[0]
        unpaid_hashes = []
        for _ in range(S.MAX_UNPAID_LOTS_PER_ACCOUNT):
            lot = plat.lightning_reserve(acct0, "cap-sale",
                                         {"token_atoms": str(10 * 10 ** 8),
                                          "token_script_pubkey": DEST_SPK})["lot"]
            unpaid_hashes.append(lot["payment_hash"])
        try:
            plat.lightning_reserve(acct0, "cap-sale",
                                   {"token_atoms": str(10 * 10 ** 8),
                                    "token_script_pubkey": DEST_SPK})
            t.ok(False, "5th simultaneous unpaid invoice for one account is refused")
        except M.PlatformError as e:
            t.ok("unpaid Lightning invoices" in str(e),
                 "per-account unpaid invoice limit enforced", str(e))
        for uh in unpaid_hashes:
            orders_db[uh]["state"] = "expired"
            plat.lightning_status("cap-sale", uh)

        # 5. Active paid orders are NEVER evicted past 32 orders, and self-claim still works!
        paid_buyer = many_buyers[1]
        paid_lot = plat.lightning_reserve(paid_buyer, "cap-sale",
                                          {"token_atoms": str(50 * 10 ** 8),
                                           "token_script_pubkey": DEST_SPK})["lot"]
        ph_paid = paid_lot["payment_hash"]
        orders_db[ph_paid].update(state="reserved", held=True, reserve_txid="a9" * 32, bond_vout=2)
        t.eq(plat.lightning_status("cap-sale", ph_paid)["state"], "paid",
             "active buyer's order is paid and locked")

        # Issue 40 unpaid orders across other accounts (and expire half, keep half unpaid):
        # previously `sale.lots[-32:]` evicted `ph_paid`!
        for idx, other in enumerate(many_buyers[2:42]):
            lh = plat.lightning_reserve(other, "cap-sale",
                                        {"token_atoms": str(10 * 10 ** 8),
                                         "token_script_pubkey": DEST_SPK})["lot"]["payment_hash"]
            if idx < 20:
                orders_db[lh]["state"] = "expired"
                plat.lightning_status("cap-sale", lh)

        st_paid = plat.lightning_status("cap-sale", ph_paid)
        t.eq(st_paid["state"], "paid", "active paid order was NOT evicted after 40+ newer orders")
        claim = plat.lightning_claim("cap-sale", ph_paid, orders_db[ph_paid]["preimage"])
        t.eq(len(claim["txid"]), 64,
             "active buyer's trustless self-claim endpoint still builds the claim transaction")

        # Reload from Store on disk and confirm allocations and active paid lot survive intact.
        plat_reloaded = M.Platform(ST.Store(store_path), stake, None, node,
                                   payment_asset=USDX, payment_label="USDX",
                                   local_receivers=(rurl,))
        reloaded_sale = plat_reloaded.projects["cap-sale"].sale
        t.eq(reloaded_sale.allocations.get(BUYER_PUB), 600 * 10 ** 8,
             "Lightning allocation commitment survives Store reload")
        t.eq(plat_reloaded.lightning_status("cap-sale", ph_paid)["state"], "paid",
             "active paid lot survives Store reload")
    finally:
        srv.shutdown()


# --- 5. Additional adversarial edge cases ------------------------------------

def test_rerest_after_failed_claim_cancels_htlc_without_settling(t):
    """If sendrawtransaction(claim) fails and someone spends reserve_txid:0 via
    the signatureless RE-REST path after timeout, Receiver must verify that
    `claim_txid` itself is absent and cancel (NEVER settle) the held HTLC."""
    state_path = Path(tempfile.mkdtemp()) / "r.json"
    node, ln = StubChainNode(), StubLn()
    terms = _sale_terms()
    funding = {"txid": "dd" * 32, "vout": 0, "atoms": 1_000_000}
    rcv = RCV.Receiver(SECRET, ln, node, lambda s: (terms, funding), state_path,
                       slugs=["helios"], now=lambda: NOW)
    h = rcv.invoice("helios", 10_000, DEST_SPK, DEST_SPK)["payment_hash"]
    ln.state = "accepted"
    t.eq(rcv.poll()[0][0], "reserved", "lot is locked")
    reserve_txid = rcv.lots[h]["reserve_txid"]
    node.utxos[(reserve_txid, 0)] = {"confirmations": 1}

    # Fail sendrawtransaction when broadcasting claim!
    def reject_claim(_raw):
        raise RuntimeError("node RPC failed before claim reached mempool")

    node.on_send = reject_claim
    t.eq(rcv.poll(), [], "failed claim broadcast leaves order in claiming without settling")
    t.eq(rcv.lots[h]["state"], "claiming", "order recorded claiming state before failed send")
    t.ok(not rcv.lots[h].get("claim_broadcast"), "claim_broadcast is not set when send failed")
    t.eq(ln.settled, [], "HTLC was not settled")

    # Now simulate a third party spending reserve_txid:0 via RE-REST after timeout!
    node.on_send = None
    node.utxos.pop((reserve_txid, 0), None)
    node.utxos.pop((reserve_txid, rcv.lots[h]["bond_vout"]), None)

    done = rcv.poll()
    t.eq(done[0][:2], ("cancelled", h),
         "when reserve_txid:0 is spent and claim_txid is absent, receiver cancels the HTLC")
    t.eq(ln.settled, [], "receiver NEVER settles the buyer's HTLC after RE-REST")
    t.eq(ln.cancelled, [h], "receiver cancels the held HTLC so buyer gets their BTC back")
    t.eq(rcv.lots[h]["state"], "cancelled", "order is marked cancelled")

    # Contrast: if claim_txid WAS mined and the buyer already spent both outputs
    # (claim_txid:0 and claim_txid:1 gone from gettxout), block walk finds claim_txid and settles!
    state_path2 = Path(tempfile.mkdtemp()) / "r2.json"
    node2, ln2 = StubChainNode(), StubLn()
    rcv2 = RCV.Receiver(SECRET, ln2, node2, lambda s: (terms, funding), state_path2,
                        slugs=["helios"], now=lambda: NOW)
    h2 = rcv2.invoice("helios", 10_000, DEST_SPK, DEST_SPK)["payment_hash"]
    ln2.state = "accepted"
    rcv2.poll()
    res2 = rcv2.lots[h2]["reserve_txid"]
    node2.utxos[(res2, 0)] = {"confirmations": 1}
    ln2.fail_settle = 1
    rcv2.poll()
    claim2 = rcv2.lots[h2]["claim_txid"]
    # Buyer immediately spends both claim outputs before next poll, while block contains claim2.
    node2.utxos.pop((claim2, 0), None)
    node2.utxos.pop((claim2, 1), None)
    node2.mined_txids = [claim2]
    done2 = rcv2.poll()
    t.eq(done2[0][:2], ("delivered", h2),
         "confirmed claim_txid whose outputs were already spent by buyer still settles via block check")
    t.eq(len(ln2.settled), 1, "holdinvoicesettle ran once claim_txid was verified in block")


def test_settle_completes_when_levod_is_down_or_receiver_config_changes(t):
    """Once tokens are released (`claiming` on chain or `distributing` via Arca),
    settlement finishes from the pinned order record even if `levod` is down or
    the operator changed `slugs` / `max_bond_atoms` on restart."""
    state_dir = Path(tempfile.mkdtemp())
    terms = _sale_terms(bond_atoms=50_000, fee_allowance=10_000)
    funding = {"txid": "dd" * 32, "vout": 0, "atoms": 1_000_000}
    levod_up = {"ok": True}

    def flaky_sale_of(slug):
        if not levod_up["ok"]:
            raise OSError("levod is unreachable")
        return terms, funding

    # Standard claim flow: settle fails transiently, then levod goes down AND
    # receiver restarts with another slug list and a lower max_bond_atoms!
    sp1 = state_dir / "s1.json"
    node1, ln1 = StubChainNode(), StubLn()
    rcv1 = RCV.Receiver(SECRET, ln1, node1, flaky_sale_of, sp1, slugs=["helios"],
                        max_bond_atoms=100_000, now=lambda: NOW)
    h1 = rcv1.invoice("helios", 10_000, DEST_SPK, DEST_SPK)["payment_hash"]
    ln1.state = "accepted"
    rcv1.poll()
    node1.utxos[(rcv1.lots[h1]["reserve_txid"], 0)] = {"confirmations": 1}
    ln1.fail_settle = 1
    rcv1.poll()
    t.eq(rcv1.lots[h1]["state"], "claiming", "claim broadcast succeeded while settle failed once")

    levod_up["ok"] = False
    rcv1_restart = RCV.Receiver(SECRET, ln1, node1, flaky_sale_of, sp1, slugs=["other-sale"],
                                max_bond_atoms=15_000, now=lambda: NOW)
    done1 = rcv1_restart.poll()
    t.eq(done1[0][:2], ("delivered", h1),
         "claiming order settles from pinned record while levod is down and config changed")
    t.eq(len(ln1.settled), 1, "HTLC settled without losing project BTC")

    # Vesting flow: distribution submitted, then levod goes down AND config changes!
    levod_up["ok"] = True
    vterms = _sale_terms(bond_atoms=50_000, fee_allowance=10_000, vest_locktime=NOW + 10 * 86_400)
    sp2 = state_dir / "s2.json"
    node2, ln2, arca2 = StubChainNode(), StubLn(), StubArca()
    arca2.coins_held = [500_000]
    rcv2 = RCV.Receiver(SECRET, ln2, node2,
                        lambda s: (vterms, funding) if levod_up["ok"] else (_ for _ in ()).throw(OSError("down")),
                        sp2, slugs=["vest"], arca=arca2, max_bond_atoms=100_000,
                        now=lambda: NOW)
    h2 = rcv2.invoice("vest", 10_000, DEST_SPK, DEST_SPK, BUYER_PUB)["payment_hash"]
    ln2.state = "accepted"
    t.eq(rcv2.poll()[0][0], "distributing", "vesting lot enters distributing")
    levod_up["ok"] = False
    arca2.claim_state = "vesting"
    rcv2_restart = RCV.Receiver(SECRET, ln2, node2,
                                lambda s: (_ for _ in ()).throw(OSError("levod offline")),
                                sp2, slugs=["different-slug"], arca=arca2,
                                max_bond_atoms=15_000, now=lambda: NOW)
    done2 = rcv2_restart.poll()
    t.eq(done2[0][:2], ("delivered", h2),
         "distributing vesting order settles without calling levod or failing on changed config")
    t.eq(len(ln2.settled), 1, "vesting HTLC settled")


def test_slow_drip_receiver_does_not_stall_watcher_chain_reconciliation(t):
    """Watcher reconciles on-chain state BEFORE polling receivers, enforces a
    wall-clock deadline against a slow-drip receiver, and backs off on later polls."""
    state_dir = Path(tempfile.mkdtemp())
    stake = FixedStake({ISSUER_PUB: 2_000_000 * 10 ** 8, BUYER_PUB: 500 * 10 ** 8})
    node = StubChainNode()

    drip_hits = []
    chain_before_drip = []
    drip_Active = {"drip": False}
    fast_ref = {}

    class DripReceiver(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            clen = int(self.headers.get("Content-Length") or 0)
            b = json.loads(self.rfile.read(clen))
            pre = hashlib.sha256(b"drip-order").digest()
            h = hashlib.sha256(pre).hexdigest()
            sats = -(-int(b["token_atoms"]) * 1 // 100)
            raw = json.dumps({"payment_hash": h, "amount_msat": sats * 1000,
                              "bolt11": "lnbc1drip", "expires_at": int(time.time()) + 600}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            drip_hits.append(time.monotonic())
            if "sale" in fast_ref:
                chain_before_drip.append((fast_ref["sale"].status, fast_ref["sale"].locked_atoms))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "4096")
            self.end_headers()
            if drip_Active["drip"]:
                for _ in range(50):
                    try:
                        self.wfile.write(b" ")
                        self.wfile.flush()
                    except OSError:
                        return
                    time.sleep(0.04)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), DripReceiver)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        rurl = "http://127.0.0.1:%d" % srv.server_address[1]
        plat = M.Platform(ST.Store(state_dir / "w.json"), stake, None, node,
                          payment_asset=USDX, payment_label="USDX",
                          local_receivers=(rurl,), receiver_timeout=1.0,
                          watcher_receiver_timeout=0.25,
                          watcher_sale_lot_budget=0.35,
                          watcher_total_lot_budget=0.5)
        # Sale 1: Lightning sale with a slow-drip receiver.
        p1 = plat.list_project(ISSUER_PUB, {"slug": "slow-ln", "name": "Slow LN",
                                            "ticker": "SLW", "summary": "s", "description": "d"},
                               _sale_terms(receiver_url=rurl).to_json())
        node.utxos[("d1" * 32, 0)] = {"scriptPubKey": {"hex": p1.sale.script_pubkey},
                                      "asset": TOKEN, "valueatoms": 1_000_000, "confirmations": 3}
        plat.confirm_lock(ISSUER_PUB, "slow-ln", "d1" * 32, 0)
        plat.lightning_reserve(BUYER_PUB, "slow-ln",
                               {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})

        # Sale 2: Ordinary sale whose funding moves on chain (partial purchase).
        t2 = C.SaleTerms(TOKEN, USDX, 1, 1, TREASURY.hex(), 1_000, NOW + 86_400,
                         EC.xonly_pubkey(int("29" * 32, 16)).hex(), total_atoms=500_000).to_json()
        p2 = plat.list_project(ISSUER_PUB, {"slug": "fast-chain", "name": "Fast Chain",
                                            "ticker": "FST", "summary": "s", "description": "d"},
                               t2)
        fast_ref["sale"] = p2.sale
        node.utxos[("d2" * 32, 0)] = {"scriptPubKey": {"hex": p2.sale.script_pubkey},
                                      "asset": TOKEN, "valueatoms": 500_000, "confirmations": 3}
        plat.confirm_lock(ISSUER_PUB, "fast-chain", "d2" * 32, 0)

        # Spend fast-chain's UTXO on chain leaving a 300_000 remainder while
        # slow-ln's receiver starts slow-dripping for 2.0s!
        drip_Active["drip"] = True
        node.utxos.pop(("d2" * 32, 0), None)
        node.utxos[("d3" * 32, 1)] = {"scriptPubKey": {"hex": p2.sale.script_pubkey},
                                      "asset": TOKEN, "valueatoms": 300_000, "confirmations": 1}
        watcher = W.Watcher(plat, node)

        t0 = time.monotonic()
        res1 = watcher.poll()
        dt1 = time.monotonic() - t0
        t.ok("fast-chain" in res1["changed"] and p2.sale.status == S.PARTIAL
             and p2.sale.locked_atoms == 300_000,
             "watcher reconciles other sales on chain despite slow-drip receiver")
        t.eq(chain_before_drip, [(S.PARTIAL, 300_000)],
             "chain state was reconciled BEFORE contacting the slow receiver")
        t.ok(dt1 < 1.2, "first watcher poll bounded by watcher_receiver_timeout (%.2fs)" % dt1)
        t.eq(len(drip_hits), 1, "slow receiver was contacted once and placed in backoff")
        t.eq(watcher.last_error, None, "slow project receiver does not mark watcher unhealthy")

        # Immediate second poll skips the backed-off slow receiver in ~0ms while
        # still reconciling another on-chain purchase on fast-chain!
        node.utxos.pop(("d3" * 32, 1), None)
        node.utxos[("d4" * 32, 1)] = {"scriptPubKey": {"hex": p2.sale.script_pubkey},
                                      "asset": TOKEN, "valueatoms": 100_000, "confirmations": 1}
        t1 = time.monotonic()
        res2 = watcher.poll()
        dt2 = time.monotonic() - t1
        t.ok("fast-chain" in res2["changed"] and p2.sale.locked_atoms == 100_000,
             "second poll reconciles chain state immediately while slow receiver is backed off")
        t.eq(len(drip_hits), 1, "backed-off slow receiver is skipped on the next poll")
        t.ok(dt2 < 0.2, "backed-off poll completes immediately (%.3fs)" % dt2)
    finally:
        srv.shutdown()


def test_legacy_state_loads_cleanly_and_trailing_newlines_are_refused(t):
    """Pre-upgrade state files with legacy receiver_url strings load cleanly on
    startup, while outgoing calls to them are refused; TXID_RE rejects trailing
    newlines."""
    t.eq(bool(M.TXID_RE.match("a" * 64)), True, "64 hex chars match TXID_RE")
    t.eq(bool(M.TXID_RE.match(("a" * 64) + "\n")), False,
         "64 hex chars with trailing newline do NOT match TXID_RE")
    t.eq(bool(M.ASSET_RE.match(("b" * 64) + "\n")), False,
         "64 hex chars with trailing newline do NOT match ASSET_RE")
    t.eq(bool(M.SLUG_RE.match("helios\n")), False,
         "slug with trailing newline does NOT match SLUG_RE")

    state_path = Path(tempfile.mkdtemp()) / "legacy-state.json"
    legacy_terms = _sale_terms(receiver_url="http://legacy.example/a/../ln?token=1").to_json()
    cov = C.derive(C.SaleTerms.from_json(legacy_terms))
    legacy_data = {
        "version": 1,
        "stake_links": {},
        "projects": {
            "legacy-ln": {
                "slug": "legacy-ln",
                "name": "Legacy Sale",
                "ticker": "LGC",
                "summary": "s",
                "description": "d",
                "issuer_account": ISSUER_PUB,
                "links": {},
                "decimals": 8,
                "created_at": NOW,
                "sale": {
                    "terms": legacy_terms,
                    "status": "live",
                    "funding": {"txid": "ab" * 32, "vout": 0, "atoms": 1_000_000},
                    "locked_atoms": 1_000_000,
                    "sold_atoms": 0,
                    "script_pubkey": cov.spk_hex,
                    "created_at": NOW,
                },
            }
        },
    }
    state_path.write_text(json.dumps(legacy_data))
    stake = FixedStake({ISSUER_PUB: 2_000_000 * 10 ** 8, BUYER_PUB: 500 * 10 ** 8})
    plat = M.Platform(ST.Store(state_path), stake, None, StubChainNode(),
                      payment_asset=USDX, payment_label="USDX")
    t.ok("legacy-ln" in plat.projects, "pre-upgrade state file loads cleanly on startup")
    try:
        plat.lightning_reserve(BUYER_PUB, "legacy-ln",
                               {"token_atoms": "1000", "token_script_pubkey": DEST_SPK})
        t.ok(False, "legacy invalid receiver_url is still refused when contacted")
    except M.PlatformError as e:
        t.ok("query string" in str(e) or "https" in str(e) or "relative" in str(e),
             "legacy invalid receiver_url is refused at call time", str(e))


def test_unknown_receiver_states_fail_closed_and_dead_receiver_grace_recovers(t):
    """Unrecognised receiver state strings keep holding cap headroom (fail
    closed), and an unreachable receiver releases unpaid orders after the grace
    window while still recording late `delivered` reports into allocations."""
    state_dir = Path(tempfile.mkdtemp())
    stake = FixedStake({ISSUER_PUB: 2_000_000 * 10 ** 8, BUYER_PUB: 200 * 10 ** 8})
    node = StubChainNode()

    srv_state = {"online": True, "orders": {}}

    class EdgeReceiver(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            clen = int(self.headers.get("Content-Length") or 0)
            b = json.loads(self.rfile.read(clen))
            n = len(srv_state["orders"]) + 1
            h = hashlib.sha256(("edge-%d" % n).encode()).hexdigest()
            sats = -(-int(b["token_atoms"]) * 1 // 100)
            exp = int(time.time()) - 10  # already past invoice expiry for grace testing
            srv_state["orders"][h] = {"state": "mystery_future_state", "held": False}
            self._send(200, {"payment_hash": h, "amount_msat": sats * 1000,
                             "bolt11": "lnbc1edge%d" % n, "expires_at": exp})

        def do_GET(self):
            if not srv_state["online"]:
                return self._send(503, {"error": "receiver offline"})
            h = self.path.rsplit("/", 1)[-1]
            self._send(200, srv_state["orders"][h])

    srv = ThreadingHTTPServer(("127.0.0.1", 0), EdgeReceiver)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        rurl = "http://127.0.0.1:%d" % srv.server_address[1]
        plat = M.Platform(ST.Store(state_dir / "edge.json"), stake, None, node,
                          payment_asset=USDX, payment_label="USDX",
                          local_receivers=(rurl,), unpaid_grace_seconds=5)
        terms_dict = _sale_terms(receiver_url=rurl, total_atoms=100_000 * 10 ** 8).to_json()
        terms_dict["min_lot"] = 10 * 10 ** 8
        p = plat.list_project(ISSUER_PUB, {"slug": "edge-sale", "name": "Edge Sale",
                                           "ticker": "EDG", "summary": "s", "description": "d"},
                              terms_dict)
        node.utxos[("e9" * 32, 0)] = {"scriptPubKey": {"hex": p.sale.script_pubkey},
                                      "asset": TOKEN, "valueatoms": 100_000 * 10 ** 8,
                                      "confirmations": 3}
        plat.confirm_lock(ISSUER_PUB, "edge-sale", "e9" * 32, 0)
        tier = plat.stake.policy.for_stake(200 * 10 ** 8)

        # Order 700 USDX out of 1,000 cap; receiver returns unknown state string.
        lot = plat.lightning_reserve(BUYER_PUB, "edge-sale",
                                     {"token_atoms": str(700 * 10 ** 8),
                                      "token_script_pubkey": DEST_SPK})["lot"]
        h = lot["payment_hash"]
        # Keep expires_at in the future first so only unknown-state handling is tested.
        p.sale.lots[-1]["expires_at"] = int(time.time()) + 600
        st = plat.lightning_status("edge-sale", h)
        t.ok(st["state"] in S.LOT_HOLDS,
             "unknown receiver state maps fail-closed to an active holding state")
        t.eq(p.sale.allowance_for(BUYER_PUB, tier), 300 * 10 ** 8,
             "unknown receiver state continues holding 700 USDX of buyer's cap")

        # Now receiver goes offline and invoice is past expires_at + unpaid_grace_seconds (5s):
        # refresh releases the wedged unpaid reservation with stale_unconfirmed=True!
        srv_state["online"] = False
        p.sale.lots[-1]["expires_at"] = int(time.time()) - 20
        plat.refresh_sale_lots("edge-sale", background=True)
        t.eq(p.sale.allowance_for(BUYER_PUB, tier), 1_000 * 10 ** 8,
             "dead receiver past grace window releases unpaid order's cap hold")
        t.eq(bool(p.sale.lots[-1].get("stale_unconfirmed")), True,
             "grace-expired unpaid order stays flagged stale_unconfirmed for late discovery")

        # Receiver comes back online and reports the order actually delivered (e.g. clock skew):
        # watcher / status still polls it and records the 700 USDX commitment permanently!
        srv_state["online"] = True
        plat._receiver_backoff.clear()
        srv_state["orders"][h] = {"state": "delivered", "claim_txid": "c9" * 32,
                                  "reserve_txid": "b9" * 32, "bond_vout": 2}
        plat.refresh_sale_lots("edge-sale", background=True)
        t.eq(p.sale.allocations.get(BUYER_PUB), 700 * 10 ** 8,
             "late delivered report after unreachable grace expiry still commits to allocations")
        t.eq(p.sale.allowance_for(BUYER_PUB, tier), 300 * 10 ** 8,
             "allowance reflects the late-discovered delivered purchase")
        t.eq(len(p.sale.purchases.get(BUYER_PUB, [])), 1,
             "late-discovered delivered purchase is recorded in purchases ledger")
    finally:
        srv.shutdown()
