"""Launchpad commission split checks: 96% / 4% covenant, tx layout, floor rounding, and disabled default."""

import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import address as ADDR  # noqa: E402
import covenant as C  # noqa: E402
import leaves as LV  # noqa: E402
import lnsale as LN  # noqa: E402
import market as M  # noqa: E402
import rails as R  # noqa: E402
import sale as S  # noqa: E402
import secp256k1 as EC  # noqa: E402
import store as ST  # noqa: E402
import tiers as T  # noqa: E402
import tx as TX  # noqa: E402

USDX = "2a515539da5e6a60caa7766ecd65bac0c10d15717ddd2088844ba58f4d04b9de"
GOLD = "3a0f9192219db59f8d7f87d93ac6311095dfe1255d149727b87baaa7d2cc71a1"
TREASURY_X = EC.xonly_pubkey(0x11).hex()
RECLAIM_X = EC.xonly_pubkey(0x22).hex()
FEE_X = EC.xonly_pubkey(0x33).hex()
RECEIVER_X = EC.xonly_pubkey(0x44).hex()
TOP = 25 * T.POS_MIN_STAKE_ATOMS


def _terms(**kw):
    base = dict(
        token_asset=GOLD,
        payment_asset=USDX,
        price_num=1,
        price_den=4,
        treasury_prog=TREASURY_X,
        min_lot=50 * 10**8,
        close_locktime=2_000_000_000,
        reclaim_xonly=RECLAIM_X,
        total_atoms=100_000 * 10**8,
    )
    base.update(kw)
    return C.SaleTerms(**base)


def _sale(fee_bps=400, fee_prog=FEE_X, fee_ver=1, total=100_000 * 10**8,
          min_lot=50 * 10**8, price=(1, 4)):
    terms = _terms(
        price_num=price[0],
        price_den=price[1],
        min_lot=min_lot,
        total_atoms=total,
        fee_bps=fee_bps,
        fee_prog=fee_prog,
        fee_ver=fee_ver,
    )
    s = S.Sale("t", terms, "issuer")
    s.confirm_lock("ab" * 32, 0, s.script_pubkey, total, GOLD)
    return s


def _buyer(**kw):
    b = {
        "token_script_pubkey": TX.v1_script_pubkey("aa" * 32).hex(),
        "change_script_pubkey": TX.v1_script_pubkey("bb" * 32).hex(),
        "inputs": [{"txid": "cd" * 32, "vout": 1, "asset": USDX,
                    "value_atoms": 100_000 * 10**8}],
        "fee_atoms": 1000,
        "fee_asset": USDX,
    }
    b.update(kw)
    return b


def test_split_payment_exact_and_floor_rounding(t):
    terms = _terms(fee_bps=400, fee_prog=FEE_X)
    t.ok(terms.has_fee, "400 bps enables fee split")
    t.eq(terms.slot_stride, 4, "fee-split sales reserve 4 output slots per covenant input")
    for k in (0, 1, 2, 5):
        t.eq(terms.treasury_vout(k), 4 * k + 1, "treasury sits at odd slot 4k+1 for k=%d" % k)
        t.eq(terms.remainder_vout(k), 4 * k + 2, "remainder sits at even slot 4k+2 for k=%d" % k)
        t.eq(terms.fee_vout(k), 4 * k + 3, "platform fee sits at odd slot 4k+3 for k=%d" % k)
        t.eq(terms.treasury_vout(k) % 2, 1, "treasury index is strictly odd")
        t.eq(terms.fee_vout(k) % 2, 1, "fee index is strictly odd")
        t.eq(terms.remainder_vout(k) % 2, 0, "remainder index is strictly even")

    # Exact 96% / 4% splits.
    t.eq(terms.split_payment(10_000), (9_600, 400), "10,000 splits 9,600 / 400")
    t.eq(terms.split_payment(250 * 10**8), (240 * 10**8, 10 * 10**8), "250 USDX splits 240 / 10")
    t.eq(terms.split_payment(100), (96, 4), "100 splits 96 / 4")

    # Floor rounding on fee; remainder goes to project treasury so sum is exact.
    for total, want_treasury, want_fee in [
        (99, 96, 3),        # floor(99 * 400 / 10000) = 3
        (25, 24, 1),        # floor(25 * 400 / 10000) = 1
        (24, 24, 0),        # floor(24 * 400 / 10000) = 0
        (1, 1, 0),          # floor(1 * 400 / 10000) = 0
        (123_456_789, 118_518_518, 4_938_271),
    ]:
        tr, fe = terms.split_payment(total)
        t.eq((tr, fe), (want_treasury, want_fee), "floor split for %d" % total)
        t.eq(tr + fe, total, "treasury + fee == total for %d" % total)


def test_disabled_when_unset(t):
    plain = _terms()
    t.ok(not plain.has_fee, "fee split is disabled by default")
    t.eq(plain.fee_bps, 0, "default fee_bps is 0")
    t.eq(plain.fee_prog, None, "default fee_prog is None")
    t.eq(plain.fee_spk, None, "default fee_spk is None")
    t.eq(plain.slot_stride, 2, "disabled fee split keeps 2-slot stride")
    t.eq(plain.split_payment(250 * 10**8), (250 * 10**8, 0), "100% goes to treasury when disabled")
    j = plain.to_json()
    t.ok("fee_bps" not in j and "fee_prog" not in j and "fee_ver" not in j,
         "disabled terms omit fee keys from JSON")

    # Even if fee_prog is supplied with fee_bps=0, fee remains disabled and matches plain address.
    zero = _terms(fee_bps=0, fee_prog=FEE_X)
    t.ok(not zero.has_fee, "fee_bps=0 disables fee even when fee_prog is passed")
    t.eq(C.derive(zero).spk_hex, C.derive(plain).spk_hex, "zero fee derives identical address")


def test_covenant_commits_to_fee_terms_and_validates(t):
    plain = C.derive(_terms()).spk_hex
    with_fee = C.derive(_terms(fee_bps=400, fee_prog=FEE_X)).spk_hex
    diff_bps = C.derive(_terms(fee_bps=500, fee_prog=FEE_X)).spk_hex
    diff_prog = C.derive(_terms(fee_bps=400, fee_prog=RECEIVER_X)).spk_hex
    v0_fee = C.derive(_terms(fee_bps=400, fee_prog="55" * 20, fee_ver=0)).spk_hex
    t.ok(with_fee != plain, "enabling fee split changes the sale address")
    t.ok(with_fee != diff_bps, "changing fee_bps changes the sale address")
    t.ok(with_fee != diff_prog, "changing fee_prog changes the sale address")
    t.ok(with_fee != v0_fee, "v0 fee collector derives a different sale address")

    # Round-trip through JSON reproduces the exact same covenant.
    terms = _terms(fee_bps=400, fee_prog=FEE_X, fee_ver=1)
    rt = C.SaleTerms.from_json(terms.to_json())
    t.eq(rt.fee_bps, 400, "fee_bps survives JSON round-trip")
    t.eq(rt.fee_prog, FEE_X, "fee_prog survives JSON round-trip")
    t.eq(rt.fee_ver, 1, "fee_ver survives JSON round-trip")
    t.eq(C.derive(rt).spk_hex, C.derive(terms).spk_hex, "round-trip derives identical address")

    # Refusals.
    for label, kw in [
        ("fee_bps without fee_prog", dict(fee_bps=400)),
        ("fee_bps >= 10000", dict(fee_bps=10_000, fee_prog=FEE_X)),
        ("negative fee_bps", dict(fee_bps=-1, fee_prog=FEE_X)),
        ("invalid fee_ver", dict(fee_bps=400, fee_prog=FEE_X, fee_ver=2)),
        ("wrong v1 fee_prog length", dict(fee_bps=400, fee_prog="55" * 20, fee_ver=1)),
        ("wrong v0 fee_prog length", dict(fee_bps=400, fee_prog="55" * 19, fee_ver=0)),
        ("capped sale with fee", dict(fee_bps=400, fee_prog=FEE_X,
                                      allocations=[(TREASURY_X, 100 * 10**8)])),
    ]:
        try:
            _terms(**kw)
            t.ok(False, "should refuse %s" % label)
        except ValueError:
            t.ok(True, "refuses %s" % label)


def test_partial_and_full_buy_tx_layout_with_fee_split(t):
    # Partial buy: 1000 tokens at 1/4 = 250 USDX total -> 240 treasury, 10 fee.
    s = _sale(fee_bps=400, fee_prog=FEE_X)
    plan = s.plan_buy("b", T.TierPolicy().for_stake(TOP), token_atoms=1000 * 10**8, height=1)
    t.eq(plan.payment_atoms, 250 * 10**8, "total payment is 250 USDX")
    t.eq(plan.treasury_atoms, 240 * 10**8, "treasury gets 96% (240 USDX)")
    t.eq(plan.fee_atoms, 10 * 10**8, "fee collector gets 4% (10 USDX)")

    pj = plan.to_json()
    t.eq(pj["treasury_atoms"], str(240 * 10**8), "plan JSON includes treasury_atoms")
    t.eq(pj["fee_atoms"], str(10 * 10**8), "plan JSON includes fee_atoms")
    t.eq(pj["fee_bps"], 400, "plan JSON includes fee_bps")
    t.eq(len(pj["required_outputs"]), 3, "partial fee-split buy has 3 required outputs")
    t.eq(pj["required_outputs"][0]["index"], 1, "treasury sits at output index 1 (4k+1)")
    t.eq(pj["required_outputs"][1]["index"], 2, "remainder sits at output index 2 (4k+2)")
    t.eq(pj["required_outputs"][2]["index"], 3, "platform fee sits at output index 3 (4k+3)")
    t.eq(pj["required_outputs"][2]["min_atoms"], str(10 * 10**8), "platform fee min_atoms is 10 USDX")

    built = TX.build_buy(s, plan, _buyer())
    outs = built["outputs"]
    t.eq(outs[0]["asset"], GOLD, "output 0 is buyer tokens (unchecked 4k+0 slot)")
    t.eq(outs[0]["atoms"], 1000 * 10**8, "output 0 delivers bought tokens")
    t.eq(outs[1]["asset"], USDX, "output 1 is USDX treasury credit (4k+1)")
    t.eq(outs[1]["atoms"], 240 * 10**8, "output 1 pays 96% to treasury")
    t.eq(outs[1]["script_pubkey"], s.terms.treasury_spk.hex(), "output 1 targets treasury")
    t.eq(outs[2]["asset"], GOLD, "output 2 is remainder (4k+2)")
    t.eq(outs[2]["atoms"], 99_000 * 10**8, "output 2 re-rests unsold tokens")
    t.eq(outs[2]["script_pubkey"], s.cov.script_pubkey.hex(), "output 2 targets covenant")
    t.eq(outs[3]["asset"], USDX, "output 3 is USDX platform fee (4k+3)")
    t.eq(outs[3]["atoms"], 10 * 10**8, "output 3 pays 4% to fee collector")
    t.eq(outs[3]["script_pubkey"], s.terms.fee_spk.hex(), "output 3 targets fee collector")
    t.ok("platform fee" in outs[3]["role"], "output 3 role labels platform fee")

    # Full buy with 4% split: output 0 tokens, output 1 treasury, output 2 non-token change, output 3 platform fee.
    full = _sale(fee_bps=400, fee_prog=FEE_X, total=1000 * 10**8)
    fplan = full.plan_buy("b", T.TierPolicy().for_stake(TOP), token_atoms=1000 * 10**8, height=1)
    fbuilt = TX.build_buy(full, fplan, _buyer())
    fouts = fbuilt["outputs"]
    t.eq(fouts[0]["asset"], GOLD, "full buy output 0 is buyer tokens")
    t.eq(fouts[0]["atoms"], 1000 * 10**8, "full buy delivers all tokens")
    t.eq(fouts[1]["atoms"], 240 * 10**8, "full buy output 1 pays 96% to treasury")
    t.ok(fouts[2]["asset"] != GOLD, "full buy output 2 is not the sale token")
    t.eq(fouts[3]["atoms"], 10 * 10**8, "full buy output 3 pays 4% to fee collector")
    t.eq(fouts[3]["script_pubkey"], full.terms.fee_spk.hex(), "full buy output 3 targets fee collector")


def test_zero_floor_fee_omits_fee_output(t):
    # Tiny buy: 20 atoms at 1/1 -> total 20, floor(20 * 400 / 10000) == 0.
    s = _sale(fee_bps=400, fee_prog=FEE_X, total=1000, min_lot=10, price=(1, 1))
    plan = s.plan_buy("b", T.TierPolicy().for_stake(TOP), token_atoms=20, height=1)
    t.eq(plan.payment_atoms, 20, "total payment is 20 atoms")
    t.eq(plan.treasury_atoms, 20, "treasury gets all 20 atoms when fee floors to 0")
    t.eq(plan.fee_atoms, 0, "fee floors to 0")
    built = TX.build_buy(s, plan, _buyer(inputs=[{"txid": "cd" * 32, "vout": 1, "asset": USDX,
                                                 "value_atoms": 5000}], fee_atoms=100))
    fee_outs = [o for o in built["outputs"] if o["script_pubkey"] == s.terms.fee_spk.hex()]
    t.eq(len(fee_outs), 0, "no zero-value fee output emitted when fee floors to 0")
    t.eq(built["outputs"][0]["asset"], GOLD, "buyer tokens sit at output 0")
    t.eq(built["outputs"][1]["atoms"], 20, "treasury receives full 20 atoms at output 1")
    t.eq(built["outputs"][2]["asset"], GOLD, "remainder sits at output 2")


def test_lightning_and_leaves_with_fee_split(t):
    ln_terms = _terms(
        fee_bps=400,
        fee_prog=FEE_X,
        lightning={
            "receiver_xonly": RECEIVER_X,
            "receiver_url": "https://receiver.example.test",
            "btc_num": 1,
            "btc_den": 1000,
            "bond_asset": USDX,
            "bond_atoms": 10_000,
            "fee_allowance": 500,
        },
    )
    cov = C.derive(ln_terms)
    t.ok(cov.sell_leaf is not None, "non-vesting Lightning sale retains its sell leaf")
    t.ok(bytes.fromhex(FEE_X) in cov.sell_leaf, "Lightning sale sell leaf commits to fee collector")

    s = S.Sale("ln-fee", ln_terms, "issuer")
    s.confirm_lock("ab" * 32, 0, s.script_pubkey, ln_terms.total_atoms, GOLD)
    t.ok(LV.fillable(s) is not None, "fee-split sales report non-fillable for plain leaf rounds")

    lot = {
        "account": "buyer1",
        "payment_hash": "12" * 32,
        "token_atoms": 1000 * 10**8,
        "payment_atoms": 250 * 10**8,
        "sats": 100_000,
        "claim_txid": "ef" * 32,
        "state": S.LOT_PAID,
    }
    s.add_lot(lot)
    s.update_lot(lot, S.LOT_DELIVERED)
    entry = s.purchases["buyer1"][0]
    t.eq(entry["treasury_atoms"], 240 * 10**8, "Lightning delivery records 96% treasury_atoms")
    t.eq(entry["fee_atoms"], 10 * 10**8, "Lightning delivery records 4% fee_atoms")
    t.eq(entry["treasury_sats"], 96_000, "Lightning delivery records 96% treasury_sats")
    t.eq(entry["fee_sats"], 4_000, "Lightning delivery records 4% fee_sats")


def test_platform_wires_fee_config_to_new_listings(t):
    class StubStake:
        policy = T.TierPolicy()
        links = T.StakeLinks()

        def standing(self, account):
            tier = self.policy.for_stake(TOP)
            return {"stake_atoms": TOP, "tier": {"name": tier.name, "may_list": True,
                                                 "cap_atoms": tier.cap_atoms}}

    fee_addr = ADDR.encode_segwit("tb", 1, bytes.fromhex(FEE_X))
    treasury_addr = ADDR.encode_segwit("tb", 1, bytes.fromhex(TREASURY_X))

    with tempfile.TemporaryDirectory() as td:
        store_on = ST.Store(Path(td) / "on.json")
        rails = R.Rails(USDX, "USDX", rate_source=None)
        plat_on = M.Platform(store_on, StubStake(), rails, rpc=None, hrp="tb",
                             payment_asset=USDX, payment_label="USDX",
                             fee_bps=400, fee_address=fee_addr)
        res = plat_on.list_project(
            "founder1",
            {"slug": "fee-sale", "name": "Fee Sale", "ticker": "FEE1",
             "summary": "Sale with 4% fee split.", "description": "Testing 4% commission."},
            {"token_asset": GOLD, "price_num": 1, "price_den": 4,
             "treasury_address": treasury_addr, "min_lot": 50 * 10**8,
             "close_locktime": 2_000_000_000, "reclaim_xonly": RECLAIM_X,
             "total_atoms": 1000 * 10**8},
        )
        t.eq(res.sale.terms.fee_bps, 400, "Platform attaches configured fee_bps")
        t.eq(res.sale.terms.fee_prog, FEE_X, "Platform decodes LEVOD_FEE_ADDRESS")
        t.eq(res.sale.terms.fee_ver, 1, "Platform records taproot fee_ver")

        store_off = ST.Store(Path(td) / "off.json")
        plat_off = M.Platform(store_off, StubStake(), rails, rpc=None, hrp="tb",
                              payment_asset=USDX, payment_label="USDX")
        res_off = plat_off.list_project(
            "founder1",
            {"slug": "plain-sale", "name": "Plain Sale", "ticker": "PLN1",
             "summary": "Sale with fee disabled.", "description": "Default 0 bps."},
            {"token_asset": GOLD, "price_num": 1, "price_den": 4,
             "treasury_address": treasury_addr, "min_lot": 50 * 10**8,
             "close_locktime": 2_000_000_000, "reclaim_xonly": RECLAIM_X,
             "total_atoms": 1000 * 10**8},
        )
        t.ok("fee_bps" not in res_off.sale.terms.to_json(), "disabled Platform omits fee_bps")
        t.ok(res.sale.script_pubkey != res_off.sale.script_pubkey,
             "fee-enabled listing derives a distinct covenant address")

        # When deployment fees are disabled, lister-supplied fee_bps/fee_prog are refused.
        try:
            plat_off.list_project(
                "founder1",
                {"slug": "sneaky-fee", "name": "Sneaky", "ticker": "SNK1",
                 "summary": "s", "description": "d"},
                {"token_asset": GOLD, "price_num": 1, "price_den": 4,
                 "treasury_address": treasury_addr, "min_lot": 50 * 10**8,
                 "close_locktime": 2_000_000_000, "reclaim_xonly": RECLAIM_X,
                 "total_atoms": 1000 * 10**8, "fee_bps": 400, "fee_prog": FEE_X},
            )
            t.ok(False, "disabled Platform should refuse lister-supplied fee_bps")
        except M.PlatformError:
            t.ok(True, "disabled Platform refuses lister-supplied fee_bps")

        # Fee-split sales advise the larger base vsize.
        adv_on = plat_on.fee_advice(res.sale, n_inputs=1)
        adv_off = plat_off.fee_advice(res_off.sale, n_inputs=1)
        t.ok(adv_on["vsize_estimate"] >= M.BUY_FEE_SPLIT_BASE_VSIZE + M.PER_INPUT_VSIZE,
             "fee-split sale uses larger vsize estimate")
        t.ok(adv_on["vsize_estimate"] > adv_off["vsize_estimate"],
             "fee-split vsize estimate exceeds fee-free estimate")


def test_watcher_emptied_by_respects_stride_4_at_input_1(t):
    import watcher as W
    s = _sale(fee_bps=400, fee_prog=FEE_X)
    # Simulate a transaction spending the sale covenant at input index k = 1,
    # re-resting the remainder at output 4*1 + 2 = 6 (NOT at output 2*1 + 1 = 3).
    raw_tx = {
        "vin": [
            {"txid": "00" * 32, "vout": 0},
            {"txid": s.funding["txid"], "vout": s.funding["vout"]},
        ],
        "vout": [
            {"asset": USDX, "scriptPubKey": {"hex": "5120" + "aa" * 32}},  # 0
            {"asset": USDX, "scriptPubKey": {"hex": "5120" + "bb" * 32}},  # 1
            {"asset": USDX, "scriptPubKey": {"hex": "5120" + "cc" * 32}},  # 2
            {"asset": USDX, "scriptPubKey": {"hex": "5120" + "dd" * 32}},  # 3 (2k+1, NOT remainder)
            {"asset": GOLD, "scriptPubKey": {"hex": "5120" + "ee" * 32}},  # 4 (4k+0 buyer tokens)
            {"asset": USDX, "scriptPubKey": {"hex": s.terms.treasury_spk.hex()}},  # 5 (4k+1 treasury)
            {"asset": GOLD, "scriptPubKey": {"hex": s.script_pubkey}},     # 6 (4k+2 remainder)
            {"asset": USDX, "scriptPubKey": {"hex": s.terms.fee_spk.hex()}},  # 7 (4k+3 fee)
        ],
    }

    class StubRPC:
        def call(self, method, *args):
            if method == "getrawtransaction":
                return raw_tx
            return None

    w = W.Watcher(None, StubRPC())
    t.eq(w._emptied_by("fe" * 32, s), False,
         "partial buy of fee-split sale at input 1 (remainder at vout 6) is NOT marked emptied")

    # Replace output 6 with non-covenant output -> full buy -> emptied is True.
    raw_tx["vout"][6] = {"asset": USDX, "scriptPubKey": {"hex": "5120" + "ff" * 32}}
    t.eq(w._emptied_by("fe" * 32, s), True,
         "full buy of fee-split sale at input 1 is marked emptied")


def test_watcher_emptied_by_lightning_fee_split_reservation(t):
    import watcher as W
    ln_terms = _terms(
        fee_bps=400,
        fee_prog=FEE_X,
        lightning={
            "receiver_xonly": RECEIVER_X,
            "receiver_url": "https://receiver.example.test",
            "btc_num": 1,
            "btc_den": 1000,
            "bond_asset": USDX,
            "bond_atoms": 10_000,
            "fee_allowance": 500,
        },
    )
    s = S.Sale("ln-res", ln_terms, "issuer")
    s.confirm_lock("ab" * 32, 0, s.script_pubkey, ln_terms.total_atoms, GOLD)

    # Lightning RESERVE spend at input 0: output 0 is lot lock, output 1 is
    # covenant remainder (2k+1), output 2 is bond lock (NOT remainder).
    reserve_tx = {
        "vin": [{"txid": s.funding["txid"], "vout": s.funding["vout"]}],
        "vout": [
            {"asset": GOLD, "scriptPubKey": {"hex": "5120" + "aa" * 32}},  # 0 lot lock
            {"asset": GOLD, "scriptPubKey": {"hex": s.script_pubkey}},     # 1 remainder (2k+1)
            {"asset": USDX, "scriptPubKey": {"hex": "5120" + "bb" * 32}},  # 2 bond lock
            {"asset": USDX, "scriptPubKey": {"hex": ""}},                  # 3 fee
        ],
    }

    class StubRPC:
        def __init__(self, tx):
            self.tx = tx

        def call(self, method, *args):
            if method == "getrawtransaction":
                return self.tx
            return None

    w = W.Watcher(None, StubRPC(reserve_tx))
    t.eq(w._emptied_by("f1" * 32, s), False,
         "Lightning fee-split reservation with remainder at output 1 is NOT marked SOLD_OUT")

    # Full Lightning reservation (no remainder at output 1 or 2) -> emptied is True.
    full_reserve_tx = {
        "vin": [{"txid": s.funding["txid"], "vout": s.funding["vout"]}],
        "vout": [
            {"asset": GOLD, "scriptPubKey": {"hex": "5120" + "aa" * 32}},  # 0 lot lock
            {"asset": USDX, "scriptPubKey": {"hex": "5120" + "bb" * 32}},  # 1 bond lock
            {"asset": USDX, "scriptPubKey": {"hex": ""}},                  # 2 fee
        ],
    }
    w_full = W.Watcher(None, StubRPC(full_reserve_tx))
    t.eq(w_full._emptied_by("f2" * 32, s), True,
         "full Lightning fee-split reservation with no remainder IS marked emptied")

    # Direct SELL partial buy on the same Lightning fee-split sale (remainder at output 2) -> False.
    sell_tx = {
        "vin": [{"txid": s.funding["txid"], "vout": s.funding["vout"]}],
        "vout": [
            {"asset": GOLD, "scriptPubKey": {"hex": "5120" + "aa" * 32}},          # 0 buyer tokens
            {"asset": USDX, "scriptPubKey": {"hex": s.terms.treasury_spk.hex()}},  # 1 treasury
            {"asset": GOLD, "scriptPubKey": {"hex": s.script_pubkey}},             # 2 remainder (4k+2)
            {"asset": USDX, "scriptPubKey": {"hex": s.terms.fee_spk.hex()}},       # 3 platform fee
        ],
    }
    w_sell = W.Watcher(None, StubRPC(sell_tx))
    t.eq(w_sell._emptied_by("f3" * 32, s), False,
         "direct SELL partial buy on Lightning fee-split sale (remainder at output 2) is NOT emptied")


def test_cli_check_before_signing_fee_split(t):
    src = open(str(HERE.parent.parent / "bin" / "levo")).read()
    ns = {"__file__": "bin/levo"}
    exec(compile(src.split("def main(")[0], "bin/levo", "exec"), ns)
    check = ns["_check_before_signing"]

    want = {
        "treasury_spk": "5120" + TREASURY_X,
        "sale_spk": "5120" + "bb" * 32,
        "payment_asset": USDX,
        "token_asset": GOLD,
        "payment_atoms": 250 * 10**8,
        "token_atoms": 1000 * 10**8,
        "remainder_atoms": 9000 * 10**8,
        "dest_spk": "0014" + "11" * 20,
        "change_spk": "0014" + "22" * 20,
        "fee_bps": 400,
        "fee_spk": "5120" + FEE_X,
        "funding": ("ab" * 32, 0),
    }

    def tx(outs, vin=None):
        return lambda _hex: {
            "vin": vin if vin is not None else [{"txid": "ab" * 32, "vout": 0}],
            "vout": [{"scriptPubKey": {"hex": o[0]}, "asset": o[1], "value": o[2] / 1e8}
                     for o in outs],
        }

    honest_partial = [
        (want["dest_spk"], GOLD, 1000 * 10**8),      # 0: buyer tokens (4k+0)
        (want["treasury_spk"], USDX, 240 * 10**8),   # 1: 96% treasury (4k+1)
        (want["sale_spk"], GOLD, 9000 * 10**8),      # 2: remainder (4k+2)
        (want["fee_spk"], USDX, 10 * 10**8),         # 3: 4% platform fee (4k+3)
        (want["change_spk"], USDX, 50 * 10**8),      # 4: buyer change
        ("", USDX, 1000),                            # 5: network fee
    ]
    check("00", want, tx(honest_partial))
    t.ok(True, "CLI accepts honest partial fee-split purchase")

    # Full buy with non-token change at output 2 and fee at output 3.
    full_want = dict(want, remainder_atoms=0)
    honest_full = [
        (want["dest_spk"], GOLD, 1000 * 10**8),
        (want["treasury_spk"], USDX, 240 * 10**8),
        (want["change_spk"], USDX, 50 * 10**8),
        (want["fee_spk"], USDX, 10 * 10**8),
        ("", USDX, 1000),
    ]
    check("00", full_want, tx(honest_full))
    t.ok(True, "CLI accepts honest full fee-split purchase")

    # Tiny buy where floor fee == 0 (no fee output emitted).
    zero_want = dict(want, payment_atoms=20, token_atoms=20, remainder_atoms=980)
    honest_zero = [
        (want["dest_spk"], GOLD, 20),
        (want["treasury_spk"], USDX, 20),
        (want["sale_spk"], GOLD, 980),
        (want["change_spk"], USDX, 4880),
        ("", USDX, 100),
    ]
    check("00", zero_want, tx(honest_zero))
    t.ok(True, "CLI accepts honest fee-split purchase when fee floors to 0")

    # Tampered fee-split transactions MUST be refused.
    for label, w_use, outs in [
        ("wrong treasury script", want,
         [honest_partial[0], ("5120" + "ee" * 32, USDX, 240 * 10**8)] + honest_partial[2:]),
        ("wrong treasury amount", want,
         [honest_partial[0], (want["treasury_spk"], USDX, 239 * 10**8)] + honest_partial[2:]),
        ("wrong fee collector script", want,
         honest_partial[:3] + [("5120" + "ee" * 32, USDX, 10 * 10**8)] + honest_partial[4:]),
        ("wrong fee amount", want,
         honest_partial[:3] + [(want["fee_spk"], USDX, 9 * 10**8)] + honest_partial[4:]),
        ("missing fee output", want, honest_partial[:3]),
        ("wrong remainder", want,
         honest_partial[:2] + [("0014" + "33" * 20, GOLD, 9000 * 10**8)] + honest_partial[3:]),
        ("diverted buyer tokens", want,
         [("0014" + "44" * 20, GOLD, 1000 * 10**8)] + honest_partial[1:]),
        ("stray recipient output", want,
         honest_partial[:4] + [("0014" + "55" * 20, USDX, 50 * 10**8), honest_partial[5]]),
        ("full buy with sale token at output 2", full_want,
         [honest_full[0], honest_full[1], (want["dest_spk"], GOLD, 1), honest_full[3], honest_full[4]]),
        ("sneaky fee output when fee floors to 0", zero_want,
         honest_zero[:3] + [(want["fee_spk"], USDX, 1), honest_zero[3], honest_zero[4]]),
    ]:
        try:
            check("00", w_use, tx(outs))
            t.ok(False, "CLI should refuse: %s" % label)
        except SystemExit as e:
            t.ok("do NOT sign" in str(e) or "do not sign" in str(e),
                 "CLI refuses %s" % label, str(e)[:90])


def test_full_buy_zero_fee_with_token_network_fee_refused(t):
    # Tiny full buy where floor(20 * 400 / 10000) == 0, exact payment input
    # (no non-token change), and network fee paid in the sale token: must raise
    # BuildError so the token fee output cannot land at output 2 (4k+2).
    s = _sale(fee_bps=400, fee_prog=FEE_X, total=20, min_lot=10, price=(1, 1))
    plan = s.plan_buy("b", T.TierPolicy().for_stake(TOP), token_atoms=20, height=1)
    t.eq(plan.remainder_atoms, 0, "full buy has zero remainder")
    t.eq(plan.fee_atoms, 0, "tiny buy fee floors to zero")
    try:
        TX.build_buy(s, plan, _buyer(
            inputs=[
                {"txid": "cd" * 32, "vout": 1, "asset": USDX, "value_atoms": 20},
                {"txid": "ef" * 32, "vout": 0, "asset": GOLD, "value_atoms": 5},
            ],
            fee_atoms=5,
            fee_asset=GOLD,
        ))
        t.ok(False, "must refuse full buy when token network fee would occupy output 2")
    except TX.BuildError as e:
        t.ok("output 2" in str(e), "refuses full buy when token network fee would occupy output 2", str(e))


def test_verify_committed_terms_and_capped_vesting_edge_cases(t):
    class StubStake:
        policy = T.TierPolicy()
        links = T.StakeLinks()

        def standing(self, account):
            tier = self.policy.for_stake(TOP)
            return {"stake_atoms": TOP, "tier": {"name": tier.name, "may_list": True,
                                                 "cap_atoms": tier.cap_atoms}}

    class DustPlatform(M.Platform):
        def dust_atoms(self, asset, spk_len=34):
            return 500

    fee_addr = ADDR.encode_segwit("tb", 1, bytes.fromhex(FEE_X))
    treasury_addr = ADDR.encode_segwit("tb", 1, bytes.fromhex(TREASURY_X))

    with tempfile.TemporaryDirectory() as td:
        rails = R.Rails(USDX, "USDX", rate_source=None)
        plat = DustPlatform(ST.Store(Path(td) / "st.json"), StubStake(), rails, rpc=None,
                            hrp="tb", payment_asset=USDX, payment_label="USDX",
                            fee_bps=400, fee_address=fee_addr,
                            local_receivers=("http://127.0.0.1:8098",))

        # 1. verify.committed includes fee_bps/fee_prog/fee_ver on fee-split sale.
        plat.list_project(
            "founder1",
            {"slug": "verify-fee", "name": "Verify Fee", "ticker": "VFE1",
             "summary": "s", "description": "d"},
            {"token_asset": GOLD, "price_num": 1, "price_den": 4,
             "treasury_address": treasury_addr, "min_lot": 50 * 10**8,
             "close_locktime": 2_000_000_000, "reclaim_xonly": RECLAIM_X,
             "total_atoms": 1000 * 10**8},
        )
        detail = plat.project_detail("verify-fee")
        for field in ("fee_bps", "fee_prog", "fee_ver"):
            t.ok(field in detail["verify"]["committed"],
                 "verify.committed includes %s for fee-split sale" % field)

        # 2. Capped sale with lister-supplied fee_bps when deployment fees are enabled
        # gets the capped-specific refusal message (not "deployment fees are disabled").
        try:
            plat.list_project(
                "founder1",
                {"slug": "capped-fee", "name": "Capped Fee", "ticker": "CAP1",
                 "summary": "s", "description": "d"},
                {"token_asset": GOLD, "price_num": 1, "price_den": 4,
                 "treasury_address": treasury_addr, "min_lot": 50 * 10**8,
                 "close_locktime": 2_000_000_000, "reclaim_xonly": RECLAIM_X,
                 "total_atoms": 1000 * 10**8,
                 "allocations": [{"key": TREASURY_X, "cap_atoms": 500 * 10**8}],
                 "fee_bps": 400, "fee_prog": FEE_X},
            )
            t.ok(False, "capped listing with fee_bps should be refused")
        except M.PlatformError as e:
            t.ok("capped sale" in str(e) and "disabled" not in str(e),
                 "capped listing refusal mentions capped sale, not disabled fees", str(e))

        # 3. Vesting Lightning sale skips fee-output dust check (min payment 2000 atoms:
        # treasury 1920 >= 500 dust, but 4% fee = 80 < 500 dust).
        import time as _time
        vest_ts = int(_time.time()) + 10 * 86_400
        vest_ln = {
            "receiver_xonly": RECEIVER_X,
            "receiver_url": "http://127.0.0.1:8098",
            "btc_num": 1, "btc_den": 1000,
            "bond_asset": USDX, "bond_atoms": 10_000, "fee_allowance": 500,
            "vest_locktime": vest_ts,
        }
        plat.list_project(
            "founder1",
            {"slug": "vest-small-fee", "name": "Vest Small", "ticker": "VST1",
             "summary": "s", "description": "d"},
            {"token_asset": GOLD, "price_num": 1, "price_den": 1,
             "treasury_address": treasury_addr, "min_lot": 2000,
             "close_locktime": 2_000_000_000, "reclaim_xonly": RECLAIM_X,
             "total_atoms": 100_000, "lightning": vest_ln},
        )
        vdetail = plat.project_detail("vest-small-fee")
        t.ok("fee_bps" not in vdetail["verify"]["committed"],
             "vesting sale has no SELL leaf so verify.committed omits fee_bps")

        # Same small min_lot on a NON-vesting sale IS refused by the fee dust check.
        try:
            plat.list_project(
                "founder1",
                {"slug": "direct-small-fee", "name": "Direct Small", "ticker": "DST1",
                 "summary": "s", "description": "d"},
                {"token_asset": GOLD, "price_num": 1, "price_den": 1,
                 "treasury_address": treasury_addr, "min_lot": 2000,
                 "close_locktime": 2_000_000_000, "reclaim_xonly": RECLAIM_X,
                 "total_atoms": 100_000},
            )
            t.ok(False, "non-vesting sale with sub-dust fee output should be refused")
        except M.PlatformError as e:
            t.ok("platform fee collector" in str(e) and "dust" in str(e),
                 "non-vesting sale still enforces fee-output dust floor", str(e))

    # 4. BuyPlan.to_json() token_slot_note handles general k and full-buy-with-fee note.
    s_full = _sale(fee_bps=400, fee_prog=FEE_X, total=1000 * 10**8)
    bp = S.BuyPlan(s_full, "b", 1000 * 10**8, 250 * 10**8, 0, covenant_input_index=2)
    note = bp.to_json()["your_tokens"]["why"]
    t.ok("index 8" in note and "index 12" in note,
         "BuyPlan token hint reflects k=2 (4k=8, 4k+4=12)", note)
    t.ok("output 10" in note and "output 11" in note,
         "BuyPlan full-buy hint notes non-token output 4k+2=10 before fee at 4k+3=11", note)


def _eval_sell_leaf(leaf_bytes, in_spk, in_atoms, vouts, k=0):
    """Execute the Elements tapscript opcodes compiled by build_sell_leaf
    against explicit inputs/outputs so covenant byte-level acceptance and
    rejection are exercised without an external daemon."""
    import script as K
    import struct

    def cscript_int(b):
        if not b:
            return 0
        neg = bool(b[-1] & 0x80)
        raw = bytearray(b)
        raw[-1] &= 0x7f
        n = int.from_bytes(raw, "little")
        return -n if neg else n

    def truthy(b):
        return any(x != 0 for x in b[:-1]) or (bool(b) and b[-1] not in (0, 0x80))

    def i64(b):
        if len(b) != 8:
            raise RuntimeError("expected 8-byte int64")
        return struct.unpack("<q", b)[0]

    def b64(n):
        return struct.pack("<q", n)

    I64_MIN, I64_MAX = -(1 << 63), (1 << 63) - 1
    stack = []
    cond = []
    i, n = 0, len(leaf_bytes)
    while i < n:
        op = leaf_bytes[i]
        i += 1
        active = all(cond)
        if 1 <= op <= 0x4b:
            data = leaf_bytes[i:i + op]
            if len(data) != op:
                return False
            i += op
            if active:
                stack.append(data)
            continue
        if op == K.OP_IF:
            if active:
                if not stack:
                    return False
                cond.append(truthy(stack.pop()))
            else:
                cond.append(False)
            continue
        if op == K.OP_ELSE:
            if not cond:
                return False
            if all(cond[:-1]):
                cond[-1] = not cond[-1]
            continue
        if op == K.OP_ENDIF:
            if not cond:
                return False
            cond.pop()
            continue
        if not active:
            continue
        if op == K.OP_0:
            stack.append(b"")
        elif K.OP_1 <= op <= K.OP_1 + 15:
            stack.append(K.bn2vch(op - K.OP_1 + 1))
        elif op == K.OP_VERIFY:
            if not stack or not truthy(stack.pop()):
                return False
        elif op == K.OP_DROP:
            if not stack:
                return False
            stack.pop()
        elif op == K.OP_DUP:
            if not stack:
                return False
            stack.append(stack[-1])
        elif op == K.OP_NIP:
            if len(stack) < 2:
                return False
            del stack[-2]
        elif op == K.OP_OVER:
            if len(stack) < 2:
                return False
            stack.append(stack[-2])
        elif op == K.OP_SWAP:
            if len(stack) < 2:
                return False
            stack[-1], stack[-2] = stack[-2], stack[-1]
        elif op == K.OP_ROT:
            if len(stack) < 3:
                return False
            stack.append(stack.pop(-3))
        elif op in (K.OP_EQUAL, K.OP_EQUALVERIFY):
            if len(stack) < 2:
                return False
            b, a = stack.pop(), stack.pop()
            eq = (a == b)
            if op == K.OP_EQUALVERIFY:
                if not eq:
                    return False
            else:
                stack.append(b"\x01" if eq else b"")
        elif op == K.OP_1ADD:
            stack.append(K.bn2vch(cscript_int(stack.pop()) + 1))
        elif op == K.OP_ADD:
            b, a = cscript_int(stack.pop()), cscript_int(stack.pop())
            stack.append(K.bn2vch(a + b))
        elif op == K.OP_LESSTHAN:
            b, a = cscript_int(stack.pop()), cscript_int(stack.pop())
            stack.append(b"\x01" if a < b else b"")
        elif op == K.OP_PUSHCURRENTINPUTINDEX:
            stack.append(K.bn2vch(k))
        elif op == K.OP_INSPECTNUMOUTPUTS:
            stack.append(K.bn2vch(len(vouts)))
        elif op == K.OP_INSPECTINPUTVALUE:
            idx = cscript_int(stack.pop())
            if idx != k:
                return False
            stack.extend([b64(in_atoms), b"\x01"])
        elif op == K.OP_INSPECTINPUTSCRIPTPUBKEY:
            idx = cscript_int(stack.pop())
            if idx != k:
                return False
            ver = 0 if in_spk[0] == 0 else in_spk[0] - 0x50
            stack.extend([in_spk[2:], K.bn2vch(ver)])
        elif op == K.OP_INSPECTOUTPUTASSET:
            idx = cscript_int(stack.pop())
            if not 0 <= idx < len(vouts):
                return False
            stack.extend([C.asset_to_wire(vouts[idx]["asset"]), b"\x01"])
        elif op == K.OP_INSPECTOUTPUTVALUE:
            idx = cscript_int(stack.pop())
            if not 0 <= idx < len(vouts):
                return False
            stack.extend([b64(int(vouts[idx]["atoms"])), b"\x01"])
        elif op == K.OP_INSPECTOUTPUTSCRIPTPUBKEY:
            idx = cscript_int(stack.pop())
            if not 0 <= idx < len(vouts):
                return False
            raw = bytes.fromhex(vouts[idx]["script_pubkey"])
            if len(raw) < 2:
                stack.extend([raw, K.bn2vch(-1)])
            else:
                ver = 0 if raw[0] == 0 else raw[0] - 0x50
                stack.extend([raw[2:], K.bn2vch(ver)])
        elif op in (K.OP_ADD64, K.OP_SUB64, K.OP_MUL64):
            b, a = i64(stack.pop()), i64(stack.pop())
            res = (a + b) if op == K.OP_ADD64 else (a - b if op == K.OP_SUB64 else a * b)
            if not I64_MIN <= res <= I64_MAX:
                stack.append(b"")
            else:
                stack.extend([b64(res), b"\x01"])
        elif op == K.OP_DIV64:
            b, a = i64(stack.pop()), i64(stack.pop())
            if b == 0 or (a == I64_MIN and b == -1):
                stack.append(b"")
            else:
                # Euclid division: remainder r in [0, |b|), a == q * b + r.
                mod = abs(b)
                r = a % mod
                q = (a - r) // b
                stack.extend([b64(r), b64(q), b"\x01"])
        elif op == K.OP_GREATERTHANOREQUAL64:
            b, a = i64(stack.pop()), i64(stack.pop())
            stack.append(b"\x01" if a >= b else b"")
        else:
            raise RuntimeError("unhandled opcode 0x%02x" % op)
    return not cond and len(stack) == 1 and truthy(stack[0])


def test_staker_fee_drip_preset_covenant_and_spend_rules(t):
    import hashlib
    import os
    import server as SV

    drip_prog = "583c3a46f329e53f91c25e80802b3c5a6a6754599c24e52ba1c989039c9c8c4c"
    drip_spk = "5120" + drip_prog
    t.eq(C.STAKER_FEE_DRIP_PROGRAM_HEX, drip_prog, "covenant exports STAKER_FEE_DRIP_PROGRAM_HEX")
    t.eq(C.STAKER_FEE_DRIP_SPK_HEX, drip_spk, "covenant exports STAKER_FEE_DRIP_SPK_HEX")
    t.eq(C.DEFAULT_STAKER_FEE_DRIP_BPS, 400, "DEFAULT_STAKER_FEE_DRIP_BPS is 400")
    t.ok(EC.lift_x(int(drip_prog, 16)) is not None, "StakerFeeDrip program is a valid curve point")

    # 1. Frozen vectors.json and default fee_bps=0 stay byte-for-byte unchanged.
    vectors_raw = (HERE.parent / "vectors.json").read_bytes()
    t.eq(hashlib.sha256(vectors_raw).hexdigest(),
         "0d1528cede154e6eb1709b217cb53293b522d1d7ebad38edb518a2713c27b1c8",
         "levod/vectors.json is byte-for-byte unchanged")
    plain_terms = _terms()
    t.eq(plain_terms.fee_bps, 0, "default SaleTerms fee_bps remains 0")
    t.ok(not plain_terms.is_staker_fee_drip, "fee-free terms are not StakerFeeDrip")

    # 2. SaleTerms + SaleCovenant with fee_bps=400 + StakerFeeDrip, and tapscript execution.
    s = _sale(fee_bps=C.DEFAULT_STAKER_FEE_DRIP_BPS, fee_prog=drip_prog, fee_ver=1)
    t.ok(s.terms.has_fee and s.terms.is_staker_fee_drip, "SaleTerms marks StakerFeeDrip destination")
    t.eq(s.terms.fee_spk.hex(), drip_spk, "SaleTerms fee_spk equals STAKER_FEE_DRIP_SPK_HEX")
    t.ok(not _terms(fee_bps=400, fee_prog=FEE_X).is_staker_fee_drip,
         "custom explicit fee collector is not marked StakerFeeDrip")

    plan = s.plan_buy("b", T.TierPolicy().for_stake(TOP), token_atoms=1000 * 10**8, height=1)
    built = TX.build_buy(s, plan, _buyer())
    t.eq(built["outputs"][3]["script_pubkey"], drip_spk,
         "partial buy routes output 3 (4k+3) to STAKER_FEE_DRIP_SPK_HEX")
    t.eq(built["outputs"][3]["atoms"], 10 * 10**8, "output 3 pays 4.00% (10 USDX) to StakerFeeDrip")
    t.eq(built["outputs"][1]["atoms"], 240 * 10**8, "output 1 pays 96.00% (240 USDX) to treasury")

    in_spk = bytes.fromhex(s.script_pubkey)
    locked = s.terms.total_atoms
    t.ok(_eval_sell_leaf(s.cov.sell_leaf, in_spk, locked, built["outputs"]),
         "compiled SELL leaf accepts honest 400 bps StakerFeeDrip partial buy")

    # Full buy with StakerFeeDrip.
    s_full = _sale(fee_bps=C.DEFAULT_STAKER_FEE_DRIP_BPS, fee_prog=drip_prog,
                   fee_ver=1, total=1000 * 10**8)
    fplan = s_full.plan_buy("b", T.TierPolicy().for_stake(TOP), token_atoms=1000 * 10**8, height=1)
    fbuilt = TX.build_buy(s_full, fplan, _buyer())
    t.ok(_eval_sell_leaf(s_full.cov.sell_leaf, bytes.fromhex(s_full.script_pubkey),
                         1000 * 10**8, fbuilt["outputs"]),
         "compiled SELL leaf accepts honest 400 bps StakerFeeDrip full buy")

    # 1-atom fee underpayment (even when redirected to treasury) MUST be rejected by SELL leaf.
    under_fee = [dict(o) for o in built["outputs"]]
    under_fee[1]["atoms"] += 1
    under_fee[3]["atoms"] -= 1
    t.ok(not _eval_sell_leaf(s.cov.sell_leaf, in_spk, locked, under_fee),
         "compiled SELL leaf rejects 1-atom StakerFeeDrip underpayment")

    # 1-atom treasury underpayment (even when overpaying StakerFeeDrip) MUST be rejected.
    under_treasury = [dict(o) for o in built["outputs"]]
    under_treasury[1]["atoms"] -= 1
    under_treasury[3]["atoms"] += 1
    t.ok(not _eval_sell_leaf(s.cov.sell_leaf, in_spk, locked, under_treasury),
         "compiled SELL leaf rejects 1-atom treasury underpayment")

    # Wrong fee script at output 4k+3 MUST be rejected by SELL leaf.
    wrong_script = [dict(o) for o in built["outputs"]]
    wrong_script[3]["script_pubkey"] = "5120" + FEE_X
    t.ok(not _eval_sell_leaf(s.cov.sell_leaf, in_spk, locked, wrong_script),
         "compiled SELL leaf rejects wrong fee scriptPubKey")

    # 3. CLI pre-signing check and destination formatting for StakerFeeDrip vs explicit address.
    src = open(str(HERE.parent.parent / "bin" / "levo")).read()
    ns = {"__file__": "bin/levo"}
    exec(compile(src.split("def main(")[0], "bin/levo", "exec"), ns)
    check = ns["_check_before_signing"]
    fmt_dest = ns["_format_fee_dest"]

    t.eq(fmt_dest(drip_spk, "tb"),
         "tb1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xqc7ashq [StakerFeeDrip]",
         "CLI labels StakerFeeDrip destination on testnet")
    t.eq(fmt_dest(drip_spk, "ert"),
         "ert1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xqy5lgt7 [StakerFeeDrip]",
         "CLI labels StakerFeeDrip destination on regtest")
    explicit_spk = "5120" + FEE_X
    t.eq(fmt_dest(explicit_spk, "tb"), ADDR.from_script_pubkey(explicit_spk, "tb"),
         "CLI leaves explicit non-drip collector address unchanged")

    want_cli = {
        "treasury_spk": s.terms.treasury_spk.hex(),
        "sale_spk": s.script_pubkey,
        "payment_asset": USDX,
        "token_asset": GOLD,
        "payment_atoms": 250 * 10**8,
        "token_atoms": 1000 * 10**8,
        "remainder_atoms": 99_000 * 10**8,
        "dest_spk": built["outputs"][0]["script_pubkey"],
        "change_spk": built["outputs"][4]["script_pubkey"],
        "fee_bps": 400,
        "fee_spk": drip_spk,
        "funding": ("ab" * 32, 0),
    }

    def as_decoded(outs):
        return lambda _hex: {
            "vin": [{"txid": "ab" * 32, "vout": 0}],
            "vout": [{"scriptPubKey": {"hex": o["script_pubkey"]}, "asset": o["asset"],
                      "value": o["atoms"] / 1e8} for o in outs],
        }

    check("00", want_cli, as_decoded(built["outputs"]))
    t.ok(True, "CLI pre-signing check accepts honest StakerFeeDrip purchase")

    under_fee_cli = [dict(o) for o in built["outputs"]]
    under_fee_cli[3]["atoms"] -= 1
    under_fee_cli[4]["atoms"] += 1
    try:
        check("00", want_cli, as_decoded(under_fee_cli))
        t.ok(False, "CLI must refuse 1-atom StakerFeeDrip underpayment")
    except SystemExit as e:
        t.ok("platform fee" in str(e) and "do NOT sign" in str(e),
             "CLI refuses 1-atom StakerFeeDrip underpayment", str(e))

    try:
        check("00", want_cli, as_decoded(wrong_script))
        t.ok(False, "CLI must refuse wrong script on StakerFeeDrip sale")
    except SystemExit as e:
        t.ok("StakerFeeDrip" in str(e) and "do NOT sign" in str(e),
             "CLI refusal names StakerFeeDrip when fee script mismatches", str(e))

    # 4. Platform + server.App resolution of LEVOD_FEE_ADDRESS=staker-fee-drip across networks.
    class StubStake:
        policy = T.TierPolicy()
        links = T.StakeLinks()

        def standing(self, account):
            tier = self.policy.for_stake(TOP)
            return {"stake_atoms": TOP, "tier": {"name": tier.name, "may_list": True,
                                                 "cap_atoms": tier.cap_atoms}}

    class StubNode:
        def __init__(self, chain):
            self._chain = chain

        def chain_name(self):
            return self._chain

        def staking_floor(self):
            return 0

    def release_app(app):
        if getattr(app.store, "_lock_fd", None) is not None:
            app.store._lock_fd.close()

    with tempfile.TemporaryDirectory() as td:
        rails = R.Rails(USDX, "USDX", rate_source=None)
        derived_spks = set()
        for hrp, want_addr in ADDR.STAKER_FEE_DRIP_ADDRESSES.items():
            plat = M.Platform(ST.Store(Path(td) / ("p-%s.json" % hrp)), StubStake(), rails,
                              rpc=None, hrp=hrp, payment_asset=USDX, payment_label="USDX",
                              fee_bps=C.DEFAULT_STAKER_FEE_DRIP_BPS,
                              fee_address="staker-fee-drip")
            t.eq(plat.fee_address, want_addr,
                 "Platform resolves staker-fee-drip on %s" % hrp)
            treasury_addr = ADDR.encode_segwit(hrp, 1, bytes.fromhex(TREASURY_X))
            res = plat.list_project(
                "founder1",
                {"slug": "drip-%s" % hrp, "name": "Drip", "ticker": "DRP",
                 "summary": "s", "description": "d"},
                {"token_asset": GOLD, "price_num": 1, "price_den": 4,
                 "treasury_address": treasury_addr, "min_lot": 50 * 10**8,
                 "close_locktime": 2_000_000_000, "reclaim_xonly": RECLAIM_X,
                 "total_atoms": 1000 * 10**8},
            )
            t.eq(res.sale.terms.fee_bps, 400, "Platform commits 400 bps on %s" % hrp)
            t.eq(res.sale.terms.fee_prog, drip_prog, "Platform commits StakerFeeDrip program on %s" % hrp)
            t.eq(res.sale.terms.fee_ver, 1, "Platform commits witness v1 on %s" % hrp)
            derived_spks.add(res.sale.script_pubkey)
        t.eq(len(derived_spks), 1,
             "StakerFeeDrip covenant scriptPubKey is identical across tb/ert/bc HRPs")

        disabled = M.Platform(ST.Store(Path(td) / "disabled.json"), StubStake(), rails,
                              hrp="unknown-hrp", fee_bps=0, fee_address="staker-fee-drip")
        t.eq(disabled.fee_bps, 0, "disabled fee skips static network validation")

        # Static unknown network on Platform raises ValueError immediately.
        try:
            M.Platform(ST.Store(Path(td) / "bad1.json"), StubStake(), rails, rpc=None,
                       hrp="unknown-hrp", payment_asset=USDX, payment_label="USDX",
                       fee_bps=400, fee_address="staker-fee-drip")
            t.ok(False, "Platform must refuse unknown static network for staker-fee-drip")
        except ValueError as e:
            t.ok("unknown network" in str(e), "Platform refuses unknown static network", str(e))

        # Dynamic unknown network on Platform raises PlatformError on listing.
        plat_dyn = M.Platform(ST.Store(Path(td) / "bad2.json"), StubStake(), rails, rpc=None,
                              hrp=lambda: "tb", fee_network=lambda: "signet",
                              payment_asset=USDX, payment_label="USDX",
                              fee_bps=400, fee_address="staker-fee-drip")
        try:
            plat_dyn.list_project(
                "founder1",
                {"slug": "drip-bad", "name": "Drip", "ticker": "DRP",
                 "summary": "s", "description": "d"},
                {"token_asset": GOLD, "price_num": 1, "price_den": 4,
                 "treasury_address": ADDR.encode_segwit("tb", 1, bytes.fromhex(TREASURY_X)),
                 "min_lot": 50 * 10**8, "close_locktime": 2_000_000_000,
                 "reclaim_xonly": RECLAIM_X, "total_atoms": 1000 * 10**8},
            )
            t.ok(False, "Platform must refuse unknown dynamic network for staker-fee-drip")
        except M.PlatformError as e:
            t.ok("unknown network" in str(e), "Platform refuses unknown dynamic network", str(e))

        # server.App environment wiring: default disabled, active network resolution, and refusal on unknown chain.
        saved = dict(os.environ)
        stderr_orig = sys.stderr
        try:
            import io
            sys.stderr = io.StringIO()
            os.environ.pop("LEVOD_FEE_BPS", None)
            os.environ.pop("LEVOD_FEE_ADDRESS", None)
            os.environ.pop("LEVOD_HRP", None)
            os.environ.pop("LEVOD_CHAIN", None)
            os.environ["LEVOD_STATE"] = str(Path(td) / "app-default.json")
            os.environ["LEVOD_PAYMENT_ASSET"] = USDX
            app_def = SV.App(node=StubNode("test"))
            t.eq(app_def.fee_bps, 0, "LEVOD_FEE_BPS defaults to 0")
            t.eq(app_def.config()["fee"], None, "/api/config fee is None by default")
            release_app(app_def)

            for chain, want_addr in (
                ("test", ADDR.STAKER_FEE_DRIP_ADDRESSES["tb"]),
                ("elementsregtest", ADDR.STAKER_FEE_DRIP_ADDRESSES["ert"]),
                ("sequentia", ADDR.STAKER_FEE_DRIP_ADDRESSES["bc"]),
            ):
                os.environ["LEVOD_STATE"] = str(Path(td) / ("app-%s.json" % chain))
                os.environ["LEVOD_FEE_BPS"] = "400"
                os.environ["LEVOD_FEE_ADDRESS"] = "staker-fee-drip"
                app_on = SV.App(node=StubNode(chain))
                t.eq(app_on.fee_address, want_addr,
                     "App resolves LEVOD_FEE_ADDRESS=staker-fee-drip for chain %s" % chain)
                t.eq(app_on.config()["fee"], {"bps": 400, "address": want_addr},
                     "/api/config exposes resolved StakerFeeDrip address on %s" % chain)
                release_app(app_on)

            # Unknown chain without valid LEVOD_HRP MUST refuse startup with BAD_STATE_EXIT.
            os.environ["LEVOD_STATE"] = str(Path(td) / "app-unknown.json")
            try:
                SV.App(node=StubNode("liquidv1"))
                t.ok(False, "App must refuse staker-fee-drip on unknown chain")
            except SystemExit as e:
                t.eq(e.code, ST.BAD_STATE_EXIT,
                     "App exits BAD_STATE_EXIT when staker-fee-drip sees unknown chain")
        finally:
            sys.stderr = stderr_orig
            os.environ.clear()
            os.environ.update(saved)


class _BootNode:
    """A node that has not answered yet (chain None) until `chain` is set."""

    def __init__(self, chain=None):
        self.chain = chain
        self.asked = 0

    def chain_name(self):
        self.asked += 1
        return self.chain

    def staking_floor(self):
        return 0

    def chain_height(self):
        return 100


def _check_fee_http(t, app, status, cache):
    import http.client
    import json
    import threading
    from http.server import HTTPServer
    import server as SV

    class Handler(SV.Handler):
        pass

    Handler.app = app
    with HTTPServer(("127.0.0.1", 0), Handler) as srv:
        thread = threading.Thread(target=srv.serve_forever, args=(0.01,))
        thread.start()
        try:
            for path in ("/api/config", "/api/health"):
                conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
                try:
                    conn.request("GET", path)
                    response = conn.getresponse()
                    body = json.load(response)
                    t.eq(response.status, status, "GET %s returns %d" % (path, status))
                    if path == "/api/config":
                        t.eq(response.getheader("Cache-Control"), cache, "config cache policy")
                        t.eq(body, SV._wire(app.config()), "config preserves the full diagnostic payload")
                    else:
                        t.eq(body["fee"], app.fee_config(), "health reports the same fee")
                        t.ok(body["node"]["reachable"], "health probe reaches the node")
                finally:
                    conn.close()
        finally:
            srv.shutdown()
            thread.join()


def _app_env(td, name, **env):
    """Set exactly the LEVOD_* settings these checks are about."""
    import os
    for k in ("LEVOD_FEE_BPS", "LEVOD_FEE_ADDRESS", "LEVOD_HRP", "LEVOD_CHAIN", "LEVOD_WEBROOT", "LEVOD_API_ONLY"):
        os.environ.pop(k, None)
    os.environ["LEVOD_STATE"] = str(Path(td) / ("%s.json" % name))
    os.environ["LEVOD_PAYMENT_ASSET"] = USDX
    os.environ["LEVOD_API_ONLY"] = "1"
    for k, v in env.items():
        os.environ[k] = v


def _release(app):
    if getattr(app.store, "_lock_fd", None) is not None:
        app.store._lock_fd.close()


def test_staker_fee_drip_boot_race_and_hrp_precedence(t):
    import io
    import os
    import server as SV

    drip = ADDR.STAKER_FEE_DRIP_ADDRESSES
    on = {"LEVOD_FEE_BPS": "400", "LEVOD_FEE_ADDRESS": "staker-fee-drip"}
    saved = dict(os.environ)
    stderr_orig = sys.stderr
    try:
        with tempfile.TemporaryDirectory() as td:
            # The shared chain table and the mainnet list agree: a chain whose
            # addresses are 'bc' is exactly a chain /api/config calls real.
            t.eq({c for c, h in ADDR.CHAIN_HRP.items() if h == "bc"}, set(SV.MAINNET_CHAINS),
                 "CHAIN_HRP's bc chains are exactly MAINNET_CHAINS")

            # 1. Node unavailable, LEVOD_CHAIN names the chain: resolved at once.
            for chain, hrp, testnet in (("sequentia", "bc", False), ("elementsregtest", "ert", True)):
                sys.stderr = io.StringIO()
                _app_env(td, "boot-%s" % chain, LEVOD_CHAIN=chain, **on)
                app = SV.App(node=_BootNode(None))
                t.eq(app.hrp, hrp, "node down + LEVOD_CHAIN=%s: hrp is %s" % (chain, hrp))
                t.eq(app.fee_address, drip[hrp],
                     "node down + LEVOD_CHAIN=%s: staker-fee-drip resolves to %s" % (chain, hrp))
                cfg = app.config()
                t.eq(cfg["fee"], {"bps": 400, "address": drip[hrp]},
                     "node down + LEVOD_CHAIN=%s: /api/config fee names the %s collector" % (chain, hrp))
                t.eq(cfg["testnet"], testnet, "node down + LEVOD_CHAIN=%s: testnet is %s" % (chain, testnet))
                t.eq(app.market.fee_address, drip[hrp],
                     "node down + LEVOD_CHAIN=%s: listings commit the %s collector" % (chain, hrp))
                _release(app)

            # 2. An unsupported chain only blocks startup when commission is enabled.
            _app_env(td, "disabled-liquid", LEVOD_CHAIN="liquidv1",
                     LEVOD_FEE_BPS="0", LEVOD_FEE_ADDRESS="staker-fee-drip")
            app = SV.App(node=_BootNode(None))
            t.eq(app.config()["fee"], None, "disabled fee allows startup on liquidv1")
            _release(app)

            sys.stderr = io.StringIO()
            _app_env(td, "boot-liquid", LEVOD_CHAIN="liquidv1", **on)
            try:
                SV.App(node=_BootNode(None))
                t.ok(False, "node down + LEVOD_CHAIN=liquidv1 must refuse staker-fee-drip")
            except SystemExit as e:
                t.eq(e.code, ST.BAD_STATE_EXIT, "node down + LEVOD_CHAIN=liquidv1 exits BAD_STATE_EXIT")
                t.ok("liquidv1" in sys.stderr.getvalue() and "LEVOD_FEE_ADDRESS" in sys.stderr.getvalue(),
                     "the refusal names the setting and the chain", sys.stderr.getvalue())

            # 3. True boot race: nothing names the network until the node
            #    answers. Pending is reported as pending, never as fee-free.
            sys.stderr = io.StringIO()
            _app_env(td, "race-liquid", **on)
            node = _BootNode(None)
            app = SV.App(node=node)
            t.eq(app.fee_address, None, "boot race: collector not resolved yet")
            pending = app.config()["fee"]
            t.ok(pending is not None, "boot race: /api/config fee is not null while LEVOD_FEE_BPS > 0")
            t.eq((pending or {}).get("bps"), 400, "boot race: /api/config keeps the configured bps")
            t.eq((pending or {}).get("state"), "pending", "boot race: /api/config says pending")
            t.eq((pending or {}).get("address"), None, "boot race: no collector is advertised")
            try:
                app.market.fee_address
                t.ok(False, "boot race: listings must not commit a guessed collector")
            except ValueError as e:
                t.ok("not reported its chain" in str(e), "boot race: listings wait for the chain", str(e))

            #    ... then the node reports a chain StakerFeeDrip has no address on.
            node.chain = "liquidv1"
            try:
                app.fee_address
                t.ok(False, "reported liquidv1 must not be swallowed as None")
            except SV.FeeMisconfigured as e:
                t.ok("liquidv1" in str(e) and "LEVOD_FEE_ADDRESS" in str(e),
                     "reported liquidv1 raises FeeMisconfigured naming chain and setting", str(e))
            _check_fee_http(t, app, 503, "no-store")
            bad = app.config()["fee"]
            t.ok(bad is not None, "reported liquidv1: /api/config fee is not null (not fee-free)")
            t.eq((bad or {}).get("state"), "misconfigured", "reported liquidv1: /api/config says misconfigured")
            t.eq((bad or {}).get("bps"), 400, "reported liquidv1: /api/config keeps the configured bps")
            t.eq((bad or {}).get("address"), None, "reported liquidv1: no collector is advertised")
            t.ok("liquidv1" in (bad or {}).get("error", ""), "reported liquidv1: the error names the chain")
            logged = sys.stderr.getvalue()
            t.ok("<3>" in logged and "liquidv1" in logged, "reported liquidv1 is logged as an error", logged)
            app.config()
            t.eq(sys.stderr.getvalue().count("cannot be resolved"), 1,
                 "the misconfiguration is logged once, not on every request")
            try:
                app.market.fee_address
                t.ok(False, "reported liquidv1: listings must be refused")
            except ValueError as e:
                t.ok("unknown network" in str(e), "reported liquidv1: listings refused", str(e))
            _release(app)

            #    ... or a chain it does: resolved late, exactly as at startup.
            sys.stderr = io.StringIO()
            _app_env(td, "race-ert", **on)
            node = _BootNode(None)
            app = SV.App(node=node)
            t.eq(app.config()["fee"]["state"], "pending", "boot race (ert): pending first")
            node.chain = "elementsregtest"
            _check_fee_http(t, app, 200, "public, max-age=30")
            t.eq(app.fee_address, drip["ert"], "boot race then elementsregtest: resolves to ert")
            t.eq(app.config()["fee"], {"bps": 400, "address": drip["ert"]},
                 "boot race then elementsregtest: /api/config names the ert collector")
            _release(app)

            # 4. LEVOD_HRP wins over the chain, as it does for `hrp`.
            for hrp, chain in (("ert", "test"), ("bc", None), ("tb", "sequentia")):
                sys.stderr = io.StringIO()
                _app_env(td, "hrp-%s" % hrp, LEVOD_HRP=hrp, **on)
                app = SV.App(node=_BootNode(chain))
                t.eq(app.hrp, hrp, "LEVOD_HRP=%s over chain %r: hrp" % (hrp, chain))
                t.eq(app.fee_address, drip[hrp],
                     "LEVOD_HRP=%s over chain %r: staker-fee-drip follows LEVOD_HRP" % (hrp, chain))
                _release(app)

            # 5. A LEVOD_HRP that is not a StakerFeeDrip prefix is refused,
            #    chain names included (every other address would use it).
            for bad_hrp in ("xyz", "test", "sequentia", "TB"):
                sys.stderr = io.StringIO()
                _app_env(td, "hrp-bad-%s" % bad_hrp, LEVOD_HRP=bad_hrp, **on)
                try:
                    SV.App(node=_BootNode("test"))
                    t.ok(False, "LEVOD_HRP=%r must be refused for staker-fee-drip" % bad_hrp)
                except SystemExit as e:
                    t.eq(e.code, ST.BAD_STATE_EXIT, "LEVOD_HRP=%r refused with BAD_STATE_EXIT" % bad_hrp)
                    t.ok("LEVOD_HRP" in sys.stderr.getvalue(),
                         "the refusal of LEVOD_HRP=%r names LEVOD_HRP" % bad_hrp, sys.stderr.getvalue())

            # 6. An explicit collector never asks for the network.
            explicit = ADDR.encode_segwit("tb", 1, bytes.fromhex(FEE_X))
            sys.stderr = io.StringIO()
            _app_env(td, "explicit", LEVOD_FEE_BPS="400", LEVOD_FEE_ADDRESS=explicit, LEVOD_HRP="tb")
            app = SV.App(node=_BootNode("test"))
            asked = []
            app._fee_network = lambda: asked.append(1) or "tb"
            t.eq(app.fee_address, explicit, "explicit LEVOD_FEE_ADDRESS is returned as configured")
            t.eq(asked, [], "explicit LEVOD_FEE_ADDRESS: App does not look up the network")
            _release(app)

            def no_lookup():
                raise AssertionError("network looked up for an explicit address")

            class NoStake:
                policy = T.TierPolicy()
                links = T.StakeLinks()

            plat = M.Platform(ST.Store(Path(td) / "explicit-plat.json"), NoStake(),
                              R.Rails(USDX, "USDX", rate_source=None), rpc=None,
                              hrp="tb", fee_network=no_lookup,
                              payment_asset=USDX, payment_label="USDX",
                              fee_bps=400, fee_address=explicit)
            t.eq(plat.fee_address, explicit,
                 "explicit fee_address: Platform returns it without calling the network source")
    finally:
        sys.stderr = stderr_orig
        os.environ.clear()
        os.environ.update(saved)
