#!/usr/bin/env python3
"""Run Levo end to end without a Sequentia node.

Everything real stays real: the covenant addresses are derived by the same
builder, signatures are recovered the same way, and the tier arithmetic is the
shipped code. Only the node is replaced, by a stub that answers the read-only
questions levod asks -- who is staking, how tall is the chain, what rests at an
address, and what the fee table says.

    python3 levod/demo.py            # then open http://127.0.0.1:8099

Use it to click through the platform, not to prove anything about the chain. A
sale here is funded because the stub says so.
"""

import os
import sys
import tempfile
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))

import secp256k1 as K  # noqa: E402

FLOOR = 4_000_000_000_000          # 40,000 SEQ
USDX = "2a515539da5e6a60caa7766ecd65bac0c10d15717ddd2088844ba58f4d04b9de"


class StubNode:
    def __init__(self):
        self.weights = {}
        self.delegated = {}      # controller -> pool signer
        self.utxos = {}
        self.unspents = []
        self.height = 94_200

    def staker_weights(self):
        return dict(self.weights)

    def staking_floor(self):
        return FLOOR

    def controller_weights(self):
        # An upgraded node's answer: weight keyed by the controller that owns
        # it, with the pool it is delegated to where that applies.
        return ({k: {"weight_atoms": v,
                     "delegated": k in self.delegated,
                     "signer": self.delegated.get(k)}
                 for k, v in self.weights.items()}, True)

    def delegations(self):
        return dict(self.delegated)

    def chain_height(self):
        return self.height

    def chain_info(self):
        return {"blocks": self.height, "chain": "demo",
                "mediantime": 1_760_000_000, "initialblockdownload": False}

    def chain_name(self):
        return "demo"

    def median_time(self):
        return None

    def min_relay_fee_atoms_per_kvb(self):
        return 100_000

    def txout(self, txid, vout, include_mempool=True):
        return self.utxos.get((txid, int(vout)))

    def call(self, method, *params):
        if method == "getfeeexchangerates":
            return {"SBTC": 6400000000000, "USDX": 100000000}
        if method == "dumpassetlabels":
            return {"USDX": USDX, "SBTC": "5bf4" + "00" * 30}
        if method == "getblockhash":
            return "ddd11d54c87a2bd94400fd31ce05d8e1110bb4b78e7103f738342086fc4ea92e"
        if method == "scantxoutset":
            return {"success": True, "unspents": list(self.unspents)}
        if method == "getblockchaininfo":
            return {"blocks": self.height, "chain": "demo"}
        if method == "getrawmempool":
            return []
        if method == "getblockheader":
            # The watcher asks for one when it has to place a funding in time.
            # The demo's chain is one height with one hash, so this is the
            # honest answer for it: yes, that block, at this height.
            return {"height": self.height, "confirmations": 1}
        if method == "getrawtransaction":
            return None                 # this chain remembers no transactions
        # Anything else is a call levod makes and the demo has never seen. The
        # raise is deliberate: a stub that quietly answers everything hides the
        # day levod started asking the node something new.
        raise RuntimeError("unexpected call %s" % method)


def build(app, node):
    """Seed three sales: one open, one still a draft, one reclaimed."""
    import covenant as C
    import market as M
    import sale as S
    import signhelper as SH

    issuer_sec = 0x51ee0000000000000000000000000000000000000000000000000000000000a1
    issuer = SH.pubkey_of(issuer_sec)
    stake_key = SH.pubkey_of(0x51ee0000000000000000000000000000000000000000000000000000000000a2)
    node.weights[stake_key] = 30 * FLOOR
    # This stake is delegated to a pool. It still counts for the key that owns
    # it, which is the whole point: the signer view would show nothing here.
    node.delegated[stake_key] = "03" + "ab" * 32
    app.links.link(issuer, stake_key)
    app.market.local_receivers.add("http://127.0.0.1:9/receiver")

    listings = [
        dict(slug="helios-grid", name="Helios Grid", ticker="HLX",
             summary="Rooftop solar microgrids, financed by the households on them.",
             description=(
                 "Helios Grid builds neighbourhood-scale solar microgrids and sells "
                 "the output to the households connected to them.\n"
                 "Token holders take a share of metered revenue. This listing funds "
                 "the first four installations."),
             links={"Website": "https://example.com/helios",
                    "Registry entry": "https://example.com/registry/hlx"},
             token="a1" * 32, price_num=25_000_000, total=1_000_000, min_lot=50,
             fund=True),
        dict(slug="tidewater", name="Tidewater Freight", ticker="TDW",
             summary="Short-sea container routes along the Baltic coast.",
             description=(
                 "Tidewater runs small container vessels on routes the large "
                 "operators have abandoned.\n"
                 "This sale funds two additional hulls."),
             links={},
             token="b2" * 32, price_num=8_000_000, total=500_000, min_lot=100,
             fund=False),
        # A sale that has run its course: funded, part sold, closed, and the
        # rest taken back by the project. The board's Finished filter and the
        # page's past tense both need one to show.
        dict(slug="meridian-salt", name="Meridian Salt", ticker="MSL",
             summary="Solar salt pans on the Meridian flats, sold by the tonne.",
             description=(
                 "Meridian Salt evaporates seawater on reclaimed flats and sells "
                 "the harvest forward.\n"
                 "This sale funded the first season. It closed, and what did "
                 "not sell went back to the project."),
             links={},
             token="c3" * 32, price_num=2_000_000, total=200_000, min_lot=50,
             fund=True, ended=True),
    ]

    for i, L in enumerate(listings):
        # Real keys, because Levo refuses a sale whose reclaim path could never
        # be signed or whose treasury could never spend: about half of all
        # 32-byte numbers are not points on the curve, and a demo built on one
        # would be demonstrating something that cannot exist.
        terms = {
            "token_asset": L["token"], "payment_asset": USDX,
            "price_num": L["price_num"], "price_den": 100_000_000,
            "treasury_prog": K.xonly_pubkey(0x30 + i).hex(),
            "min_lot": L["min_lot"] * 100_000_000,
            # A sale that has ended closes a few blocks on; the chain is moved
            # past that close once it is listed, since Levo refuses to list a
            # sale that would be closed the moment it opened.
            "close_locktime": (node.height + 2) if L.get("ended") else 2_000_000_000,
            "reclaim_xonly": K.xonly_pubkey(0x40 + i).hex(),
            "total_atoms": L["total"] * 100_000_000,
        }
        if i == 0:
            # The first sale also sells for BTC over Lightning. No receiver
            # runs in the demo, so the page shows the form and a reservation
            # says the receiver cannot be reached.
            terms["lightning"] = {
                "receiver_xonly": K.xonly_pubkey(0x50).hex(),
                "receiver_url": "http://127.0.0.1:9/receiver",
                "btc_num": 1, "btc_den": 25_600, "bond_asset": USDX,
                "bond_atoms": 100_000_000, "fee_allowance": 100_000,
                "timeout_seconds": 6 * 3600}
        meta = {k: L[k] for k in ("slug", "name", "ticker", "summary", "description", "links")}
        p = app.market.list_project(issuer, meta, terms)
        if L["fund"]:
            txid = ("%02x" % (0xf0 + i)) * 32
            node.utxos[(txid, 0)] = {
                "scriptPubKey": {"hex": p.sale.script_pubkey},
                "asset": L["token"],
                "valueatoms": terms["total_atoms"],
            }
            app.market.confirm_lock(issuer, L["slug"], txid, 0)
            # A previous buyer has already taken a slice, so the sale shows a
            # partial fill resting at the same address.
            sold = 120_000 * 100_000_000
            sale = app.market.projects[L["slug"]].sale
            sale.record_purchase("02" + "9a" * 32, 30_000 * 100_000_000, sold,
                                 txid=("%02x" % (0xe0 + i)) * 32, verified=True)
            sale.locked_atoms -= sold
            sale.sold_atoms += sold
            sale.status = S.PARTIAL
            sale.funding = {"txid": txid, "vout": 1, "atoms": sale.locked_atoms,
                            "height": node.height - 3, "block": "demo-block"}
            node.utxos[(txid, 1)] = {
                "scriptPubKey": {"hex": p.sale.script_pubkey},
                "asset": L["token"], "valueatoms": sale.locked_atoms,
                "confirmations": 3}
            del node.utxos[(txid, 0)]
            if L.get("ended"):
                # The close has passed and the project swept the remainder:
                # nothing rests at the address, and the page says so.
                reclaim = ("%02x" % (0xd0 + i)) * 32
                sale.note_reclaim(reclaim)
                sale.locked_atoms = 0
                sale.status = S.RECLAIMED
                del node.utxos[(txid, 1)]
                node.height = max(node.height, terms["close_locktime"] + 3)
            app.market.save()

    # A buyer's wallet, for clicking through a purchase: unblinded USDX at a
    # v0 address, which is what a browser wallet's own outputs look like.
    node.utxos[("dd" * 32, 0)] = {
        "scriptPubKey": {"hex": "0014" + "cc" * 20},
        "asset": USDX, "valueatoms": 5_000 * 100_000_000, "confirmations": 12}
    return issuer


USAGE = """levod demo -- the whole platform over a stub node, no chain needed.

    python3 levod/demo.py                 # then open http://127.0.0.1:8099

It takes no arguments. It seeds three sales -- one open, one not yet funded,
one reclaimed -- and a buyer's wallet, and keeps its state in a file of its
own under the temp directory unless LEVOD_STATE names one. LEVOD_HOST and
LEVOD_PORT move it; the rest of levod's settings apply as the README says.
"""


def main():
    # Before anything else, the server module included: help is answered
    # and a stray argument refused without starting a thing.
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        sys.stdout.write(USAGE)
        return
    if sys.argv[1:]:
        sys.stderr.write("the demo takes no arguments; --help says what it does\n")
        sys.exit(2)
    # A demo is throwaway: left to itself it starts from nothing every time,
    # in a file of its own under the temp directory. Told where to keep its
    # state, it keeps it there and touches nothing else -- two demos at once,
    # or a demo beside a real levod, each have a file of their own. Overriding
    # the setting instead put every demo on one path and deleted that path on
    # the way in, so starting a second demo emptied the first one's state
    # from under it before the lock on the file could refuse the second.
    if os.environ.get("LEVOD_STATE"):
        state = Path(os.environ["LEVOD_STATE"])
    else:
        state = Path(tempfile.gettempdir()) / "levo-demo-state.json"
        if state.exists():
            state.unlink()
        os.environ["LEVOD_STATE"] = str(state)
    os.environ.setdefault("LEVOD_SECRET", "levo-demo-secret")
    os.environ.setdefault("LEVOD_LOCAL_RECEIVERS", "http://127.0.0.1:9/receiver")

    import server

    node = StubNode()
    app = server.App(node=node)
    server.Handler.app = app

    issuer = build(app, node)

    host = os.environ.get("LEVOD_HOST", "127.0.0.1")
    port = int(os.environ.get("LEVOD_PORT", "8099"))
    srv = ThreadingHTTPServer((host, port), server.Handler)
    print("Levo demo on http://%s:%d" % (host, port), flush=True)
    print("  serving %s" % app.webroot, flush=True)
    print("  state in %s" % state, flush=True)
    print("  seeded issuer account %s" % issuer, flush=True)
    if not (app.webroot / "index.html").is_file():
        print("  NOTE: the web app is not built yet -- run: cd web && npm install && npm run build",
              flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
