"""Levo sale covenants: the lock that makes a token sale trustless.

A Levo sale is a covenant. The project locks its entire sale allocation in ONE
taproot UTXO whose internal key is NUMS -- a point with no known discrete log,
so there is no key path and no way to spend the output except through one of its
two leaves:

  SELL     permissionless, and needing no signature from anyone. A buyer may
           spend the sale UTXO if and only if the spending transaction pays the
           project's treasury the agreed price in the agreed asset (and, when a
           launchpad fee split is configured with fee_bps > 0, pays the
           committed commission output to the fee collector address and the
           remainder to the treasury). Every sale parameter -- the token, the
           payment asset, the price, the treasury scriptPubKey, the minimum
           lot, and any fee split rate and collector scriptPubKey -- is a
           constant compiled into the leaf and therefore committed inside the
           taproot output key. A buyer can satisfy those terms; nobody can
           alter them. A partial buy must re-pay the unsold remainder to the
           IDENTICAL covenant, so the sale keeps resting until it sells out or
           the project takes it back.

  RECLAIM  from the close locktime on, the project sweeps whatever did not
           sell, under its own signature.

The close opens the reclaim path; it does not shut the sell path. This leaf
carries no locktime of its own, so a buyer who builds the transaction can still
fill a sale after its close, right up until the project reclaims. Levo stops
PLANNING purchases at the close, which is a different thing from the chain
refusing them.

Three consequences carry the whole platform, and all three are consensus rules
rather than Levo's promises:

  * Levo never holds the tokens. They are in the covenant from lock to delivery;
    in a fee-free sale no leaf mentions Levo, and when a fee split is active
    only the collector address and rate are compiled into SELL while RECLAIM
    remains solely under the project's key.
  * Payment and delivery are the same transaction. There is no state where the
    project has been paid and the buyer has not been delivered.
  * The project cannot withdraw, reprice, or redirect a live sale. NUMS is what
    makes that true; a non-NUMS internal key would be a hidden cancel, and
    `derive` refuses to build one.

The script this module emits is checked byte for byte against `vectors.json` on
every import. That check is not ceremony: a covenant differing by ONE byte
derives a different address, and a project that funded it would have locked its
tokens somewhere no one can ever spend.
"""

import re
import json
from pathlib import Path

import address as ADDR
import script as K
import secp256k1 as EC
from script import Op, NUMS

STAKER_FEE_DRIP_ALIAS = ADDR.STAKER_FEE_DRIP_ALIAS
STAKER_FEE_DRIP_WITNESS_VER = ADDR.STAKER_FEE_DRIP_WITNESS_VER
STAKER_FEE_DRIP_PROGRAM_HEX = ADDR.STAKER_FEE_DRIP_PROGRAM_HEX
STAKER_FEE_DRIP_SPK_HEX = ADDR.STAKER_FEE_DRIP_SPK_HEX
STAKER_FEE_DRIP_ADDRESSES = ADDR.STAKER_FEE_DRIP_ADDRESSES
DEFAULT_STAKER_FEE_DRIP_BPS = ADDR.DEFAULT_STAKER_FEE_DRIP_BPS
staker_fee_drip_address = ADDR.staker_fee_drip_address

VECTORS_PATH = Path(__file__).with_name("vectors.json")


# An atom count on the wire.
#
# JavaScript cannot carry a whole number above 2**53, and an asset with a
# hundred million units at eight places has more atoms than that: the number
# arrives in a browser silently rounded, and the page then prints -- and puts
# into a copy-and-run funding command -- an amount that is not the one the
# terms hold. A decimal string carries it exactly, which is the contract the
# web app's own formatter states. Every parser here already reads both.
def atoms_out(n):
    return str(int(n))

# `str.isdigit()` is true of a superscript, of another script's digits,
# and of a string int() then refuses; it is a question about characters,
# not about numbers. The numbers here are amounts, so the gate is the
# shape of a written integer and nothing else.
WHOLE_NUMBER = re.compile(r"^-?[0-9]+$")


class CovenantDrift(RuntimeError):
    """This module no longer produces the bytes Levo was verified against."""


def asset_to_wire(display_hex):
    """Convert an asset id from the form people read to the form chains use.

    Asset ids, like txids, are DISPLAYED in the reverse of their wire byte
    order. `dumpassetlabels`, the explorer, the registry and every wallet quote
    USDX as 2a515539...b9de; the bytes that appear in a transaction output, and
    that OP_INSPECTOUTPUTASSET pushes onto the stack, are that reversed.

    Levo takes and shows the display form everywhere, because that is what a
    user can compare against an explorer, and reverses exactly here. Skipping
    this does not fail loudly: it builds a covenant priced in a DIFFERENT asset
    that nobody holds, and a sale that can never be filled.
    """
    b = bytes.fromhex(display_hex) if isinstance(display_hex, str) else bytes(display_hex)
    if len(b) != 32:
        raise ValueError("asset id must be 32 bytes")
    return b[::-1]


def canonical_price(num, den):
    """Reduce a price to lowest terms.

    ceil(n * num / den) is unchanged by dividing both sides by their common
    factor -- the two fractions are the same rational number -- but the covenant
    computes it with 64-bit arithmetic that ABORTS on overflow, and the
    intermediate it forms is `filled * num`. So a price written 25000000/100000000
    overflows on a sale a quarter the size that 1/4 handles comfortably.

    Reducing is therefore free in meaning and worth a great deal in headroom.
    It has to happen BEFORE the address is derived, because the numerator and
    denominator are baked into the covenant, and 25000000/100000000 and 1/4
    derive different addresses despite quoting the same price.
    """
    from math import gcd
    num, den = _price_part(num, "price_num"), _price_part(den, "price_den")
    if num < 1 or den < 1:
        raise ValueError("the price must be more than zero")
    g = gcd(num, den)
    return num // g, den // g


def _price_part(v, name):
    """One side of the price ratio, whole.

    A price is a ratio of two whole numbers -- 1/4, not 0.25 -- because that is
    what the leaf computes with. Rounding a fraction into place here would
    change the price the covenant charges without anyone being told, so a
    fraction is refused instead.
    """
    if isinstance(v, bool):
        raise ValueError("%s must be a whole number" % name)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if v.is_integer():
            return int(v)
        raise ValueError(
            "%s must be a whole number: a price is a ratio of two whole "
            "numbers, so write 1/4 rather than 0.25/1" % name)
    if isinstance(v, str) and WHOLE_NUMBER.match(v.strip()):
        return int(v.strip())
    raise ValueError(
        "%s must be a whole number written in digits: a price is a ratio of "
        "two whole numbers, so write 1 and 4 rather than 0.25" % name)


def le8(n):
    """A 64-bit little-endian constant, the on-stack form of the OP_*64 operands."""
    if not 0 <= n < (1 << 63):
        raise ValueError("64-bit operand out of range: %d" % n)
    return int(n).to_bytes(8, "little")


FEE_BPS_DENOM = 10_000


# The covenant input at consensus index k credits the treasury at output 2k and
# re-rests its remainder at output 2k+1 (fee-free / capped sales). When a
# platform fee split is active, the covenant uses stride 4 with payment outputs
# strictly at ODD indices and the remainder at an EVEN index:
#   4k+1  treasury credit (ODD  -> disjoint from fee-free/capped treasuries at 2a)
#   4k+2  remainder       (EVEN -> disjoint from fee-free/capped remainders at 2a+1)
#   4k+3  platform fee    (ODD  -> disjoint from fee-free/capped treasuries at 2a)
# Slot 4k+0 is free for buyer/change outputs. Payment slots are strictly odd
# and disjoint across every fee-split and fee-free/capped covenant in the same
# transaction. Although a fee-split remainder at 4k+2 can numerically coincide
# with a fee-free/capped treasury slot 2a (when a = 2k+1), that overlap cannot
# create free value: 4k+2 only counts as a remainder if it holds token_asset at
# this covenant's own scriptPubKey, and reducing filled by `remainder` leaves
# those tokens locked in the covenant rather than delivered to a buyer, so
# transaction-level asset conservation still requires full input value for
# every token taken out of both covenants. Recomputing the indices from
# OP_PUSHCURRENTINPUTINDEX each time keeps the leaf free of per-spend state.
def _four_k():
    return K.ops(K.OP_PUSHCURRENTINPUTINDEX, K.OP_DUP, K.OP_ADD, K.OP_DUP, K.OP_ADD)


def _credit_idx(has_fee=False):
    if has_fee:
        return _four_k() + K.ops(K.OP_1ADD)
    return K.ops(K.OP_PUSHCURRENTINPUTINDEX, K.OP_DUP, K.OP_ADD)


def _rem_idx(has_fee=False):
    if has_fee:
        return _four_k() + [2] + K.ops(K.OP_ADD)
    return K.ops(K.OP_PUSHCURRENTINPUTINDEX, K.OP_DUP, K.OP_ADD, K.OP_1ADD)


def _fee_idx():
    return _four_k() + [3] + K.ops(K.OP_ADD)


def build_sell_leaf(token_asset, payment_asset, price_num, price_den,
                    treasury_prog, min_lot, treasury_ver=1,
                    fee_bps=0, fee_prog=None, fee_ver=1):
    """The permissionless SELL leaf.

    It reads the price it must be paid entirely from transaction introspection,
    so a spend supplies no witness data at all beyond the leaf and its control
    block. When `fee_bps` > 0 and `fee_prog` is given, the required payment is
    split using floor rounding: `fee = floor(required * fee_bps / 10000)` goes
    to output 4k+3 (`fee_prog`/`fee_ver`), `required - fee` goes to output 4k+1
    (`treasury_prog`/`treasury_ver`), and any remainder re-rests at 4k+2.
    """
    if len(token_asset) != 32 or len(payment_asset) != 32:
        raise ValueError("asset ids are 32 bytes, in internal byte order")
    if price_num < 1 or price_den < 1 or min_lot < 1:
        raise ValueError("price and minimum lot must all be at least 1")
    if treasury_ver not in (0, 1):
        raise ValueError("the treasury is a version-0 or a taproot (version-1) "
                         "witness output")
    if treasury_ver == 1 and len(treasury_prog) != 32:
        raise ValueError("a taproot treasury witness program is 32 bytes")
    if treasury_ver == 0 and len(treasury_prog) not in (20, 32):
        raise ValueError("a version-0 treasury witness program is 20 or 32 bytes")
    fee_bps = int(fee_bps or 0)
    if not 0 <= fee_bps < FEE_BPS_DENOM:
        raise ValueError("fee_bps must be between 0 and %d" % (FEE_BPS_DENOM - 1))
    has_fee = fee_bps > 0
    if has_fee:
        if fee_prog is None:
            raise ValueError("fee_prog is required when fee_bps is non-zero")
        if fee_ver not in (0, 1):
            raise ValueError("the fee collector is a version-0 or a taproot "
                             "(version-1) witness output")
        if fee_ver == 1 and len(fee_prog) != 32:
            raise ValueError("a taproot fee witness program is 32 bytes")
        if fee_ver == 0 and len(fee_prog) not in (20, 32):
            raise ValueError("a version-0 fee witness program is 20 or 32 bytes")

    O = K.ops
    s = []
    # locked = this covenant input's own value, and it must be explicit: a
    # blinded value the covenant cannot read is refused outright.
    s += O(K.OP_PUSHCURRENTINPUTINDEX, K.OP_INSPECTINPUTVALUE)
    s += O(K.OP_1, K.OP_EQUALVERIFY)

    # remainder = token asset re-paid to output 2k+1 (or 4k+2 with fee split), or zero.
    rem_idx = _rem_idx(has_fee)
    credit_idx = _credit_idx(has_fee)
    s += rem_idx + O(K.OP_INSPECTNUMOUTPUTS, K.OP_LESSTHAN)
    s += O(K.OP_IF)
    #   remainder slot exists: is it the token asset, explicitly?
    s += rem_idx + O(K.OP_INSPECTOUTPUTASSET)
    s += O(K.OP_1, K.OP_EQUALVERIFY)
    s += [token_asset] + O(K.OP_EQUAL)
    s += O(K.OP_IF)
    #     yes: it is the remainder, so it must re-rest at this very covenant
    s += rem_idx + O(K.OP_INSPECTOUTPUTSCRIPTPUBKEY)
    s += O(K.OP_PUSHCURRENTINPUTINDEX, K.OP_INSPECTINPUTSCRIPTPUBKEY)
    s += O(K.OP_ROT, K.OP_EQUALVERIFY, K.OP_EQUALVERIFY)
    s += rem_idx + O(K.OP_INSPECTOUTPUTVALUE, K.OP_1, K.OP_EQUALVERIFY)
    s += O(K.OP_DUP) + [le8(min_lot)] + O(K.OP_GREATERTHANOREQUAL64, K.OP_VERIFY)
    s += O(K.OP_ELSE)
    #     no: buyer change or a receipt, so nothing was left resting
    s += [le8(0)]
    s += O(K.OP_ENDIF)
    s += O(K.OP_ELSE)
    #   remainder slot absent: a full buy, nothing left resting
    s += [le8(0)]
    s += O(K.OP_ENDIF)

    # filled = locked - remainder, and it must clear the minimum lot.
    s += O(K.OP_SUB64, K.OP_VERIFY)
    s += O(K.OP_DUP) + [le8(min_lot)] + O(K.OP_GREATERTHANOREQUAL64, K.OP_VERIFY)

    # required = ceil(filled * num / den), computed as floor((filled*num + den-1)/den)
    # so the rounding falls in the project's favour.
    s += [le8(price_num)] + O(K.OP_MUL64, K.OP_VERIFY)
    s += [le8(price_den - 1)] + O(K.OP_ADD64, K.OP_VERIFY)
    s += [le8(price_den)] + O(K.OP_DIV64, K.OP_VERIFY, K.OP_NIP)

    if not has_fee:
        # The treasury credit at output 2k: right asset, right script, enough value.
        #
        # INSPECTOUTPUTSCRIPTPUBKEY pushes the witness version and the program, so
        # the version is checked as a number and the program as bytes. A treasury
        # may be either kind of witness output: taproot, or the version-0 address
        # an ordinary wallet hands out. Nothing about the guarantee changes with
        # the version -- it is where the money lands -- and refusing version 0
        # would shut out every wallet that does not do taproot yet.
        s += credit_idx + O(K.OP_INSPECTOUTPUTASSET, K.OP_1, K.OP_EQUALVERIFY) \
            + [payment_asset] + O(K.OP_EQUALVERIFY)
        s += credit_idx + O(K.OP_INSPECTOUTPUTSCRIPTPUBKEY,
                            K.OP_1 if treasury_ver == 1 else K.OP_0, K.OP_EQUALVERIFY) \
            + [treasury_prog] + O(K.OP_EQUALVERIFY)
        s += credit_idx + O(K.OP_INSPECTOUTPUTVALUE, K.OP_1, K.OP_EQUALVERIFY)
        s += O(K.OP_SWAP, K.OP_GREATERTHANOREQUAL64)
        return K.script(s)

    # Split required into fee = floor(required * fee_bps / 10000) and
    # treasury = required - fee. Stack starts as [required].
    s += O(K.OP_DUP) + [le8(fee_bps)] + O(K.OP_MUL64, K.OP_VERIFY)
    s += [le8(FEE_BPS_DENOM)] + O(K.OP_DIV64, K.OP_VERIFY, K.OP_NIP)
    # Stack: [required, fee] -> [fee, required - fee] = [fee, treasury]
    s += O(K.OP_SWAP, K.OP_OVER, K.OP_SUB64, K.OP_VERIFY)

    # Treasury credit at output 4k+1: right asset, right script, value >= treasury.
    s += credit_idx + O(K.OP_INSPECTOUTPUTASSET, K.OP_1, K.OP_EQUALVERIFY) \
        + [payment_asset] + O(K.OP_EQUALVERIFY)
    s += credit_idx + O(K.OP_INSPECTOUTPUTSCRIPTPUBKEY,
                        K.OP_1 if treasury_ver == 1 else K.OP_0, K.OP_EQUALVERIFY) \
        + [treasury_prog] + O(K.OP_EQUALVERIFY)
    s += credit_idx + O(K.OP_INSPECTOUTPUTVALUE, K.OP_1, K.OP_EQUALVERIFY)
    s += O(K.OP_SWAP, K.OP_GREATERTHANOREQUAL64, K.OP_VERIFY)

    # Platform fee credit at output 4k+3 when fee > 0 (when floor rounding
    # yields 0 on a tiny purchase, no zero-value fee output is required).
    fee_idx = _fee_idx()
    s += O(K.OP_DUP) + [le8(0)] + O(K.OP_EQUAL, K.OP_IF)
    s += O(K.OP_DROP, K.OP_1)
    s += O(K.OP_ELSE)
    s += fee_idx + O(K.OP_INSPECTOUTPUTASSET, K.OP_1, K.OP_EQUALVERIFY) \
        + [payment_asset] + O(K.OP_EQUALVERIFY)
    s += fee_idx + O(K.OP_INSPECTOUTPUTSCRIPTPUBKEY,
                     K.OP_1 if fee_ver == 1 else K.OP_0, K.OP_EQUALVERIFY) \
        + [fee_prog] + O(K.OP_EQUALVERIFY)
    s += fee_idx + O(K.OP_INSPECTOUTPUTVALUE, K.OP_1, K.OP_EQUALVERIFY)
    s += O(K.OP_SWAP, K.OP_GREATERTHANOREQUAL64)
    s += O(K.OP_ENDIF)
    return K.script(s)


def build_reclaim_leaf(close_locktime, reclaim_xonly):
    """RECLAIM: an absolute-locktime sweep by the project after the close."""
    if len(reclaim_xonly) != 32:
        raise ValueError("reclaim key must be a 32-byte x-only public key")
    return K.script([close_locktime] + K.ops(K.OP_CHECKLOCKTIMEVERIFY, K.OP_DROP)
                    + [reclaim_xonly] + K.ops(K.OP_CHECKSIG))


# --- Levo's view of a sale --------------------------------------------------

def _witness_program(v, version):
    """A witness program in hex, of a length the version allows."""
    text = str(v or "").lower()
    lengths = (32,) if version == 1 else (20, 32)
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        raise ValueError("the treasury must be given as an address, or as its witness program in hex")
    if len(raw) not in lengths:
        raise ValueError(
            "a version-%d treasury witness program is %s bytes, not %d"
            % (version, " or ".join(str(n) for n in lengths), len(raw)))
    return raw.hex()


def _int(v, name):
    """A whole number, given as an int or a decimal string. Strings are
    accepted because JavaScript cannot carry an atom count above 2**53 as a
    number, and a sale's size can be larger than that."""
    if isinstance(v, bool):
        raise ValueError("%s must be a whole number" % name)
    if isinstance(v, int):
        return v
    if isinstance(v, str) and WHOLE_NUMBER.match(v.strip()):
        return int(v.strip())
    if isinstance(v, float) and v.is_integer():
        return int(v)
    raise ValueError("%s must be a whole number of atoms" % name)


# What each field is called in a sentence a person reads. A refusal that says
# "token_asset" names a key in a JSON body; the person at the form typed into a
# box labelled "Token asset id", and that is the words they will look for.
SAID = {
    "token_asset": "the token asset id",
    "payment_asset": "the payment asset id",
    "reclaim_xonly": "the reclaim key",
    "treasury_prog": "the treasury address",
    "price_num": "the price", "price_den": "the price",
    "min_lot": "the minimum purchase", "close_locktime": "the close",
    "total_atoms": "the amount for sale",
}


def _said(name):
    return SAID.get(name, name.replace("_", " "))


def _hex32(v, name):
    if isinstance(v, (bytes, bytearray)):
        v = bytes(v).hex()
    v = str(v).strip().lower()
    if len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
        # Say what was wrong with it rather than echoing all of it back: a
        # 64-character value repeated in a refusal is the one part nobody reads.
        if len(v) != 64:
            why = "%d characters were given" % len(v)
        else:
            why = "it has a character that is not hex"
        raise ValueError("%s must be 64 hex characters (32 bytes); %s" % (_said(name), why))
    return v


# What the sale address is made of, and what it is not. The leaves compile the
# first list; the rest is Levo's record of the sale, checked when the lock is
# accepted and not by the chain afterwards. Saying "change any term and the
# address changes" would be wrong about exactly two of them, and a buyer who
# believed it would think the amount for sale was enforced by the covenant.
COMMITTED_TERMS = ("token_asset", "payment_asset", "price_num", "price_den",
                   "treasury_prog", "treasury_ver", "min_lot", "close_locktime",
                   "reclaim_xonly")
FEE_COMMITTED_TERMS = ("fee_bps", "fee_prog", "fee_ver")
PUBLISHED_TERMS = ("total_atoms",)


def committed_terms(terms):
    """The term names compiled into this sale's covenant address."""
    names = list(COMMITTED_TERMS)
    if getattr(terms, "allocations", None) is not None:
        names.append("allocations")
    elif getattr(terms, "has_fee", False) and not (
            getattr(terms, "lightning", None) is not None and terms.lightning.vest_locktime):
        names.extend(FEE_COMMITTED_TERMS)
    return tuple(names)


class SaleTerms:
    """Everything a sale commits to on chain.

    Amounts are ATOMS throughout. `price_num`/`price_den` are payment-asset
    atoms per token atom: taking `n` token atoms costs
    ceil(n * price_num / price_den). The ceiling is the leaf's own arithmetic,
    so quoting anything else would quote a purchase the chain rejects.
    """

    def __init__(self, token_asset, payment_asset, price_num, price_den,
                 treasury_prog, min_lot, close_locktime, reclaim_xonly,
                 total_atoms=None, treasury_ver=1, allocations=None, lightning=None,
                 fee_bps=0, fee_prog=None, fee_ver=1):
        self.token_asset = _hex32(token_asset, "token_asset")
        self.payment_asset = _hex32(payment_asset, "payment_asset")
        self.price_num = _int(price_num, "price_num")
        self.price_den = _int(price_den, "price_den")
        self.treasury_ver = _int(treasury_ver, "treasury_ver")
        if self.treasury_ver not in (0, 1):
            # Versions above 1 are anyone-can-spend on this chain, so a
            # treasury there would pay whoever swept it first rather than the
            # project.
            raise ValueError("the treasury is a version-0 or a taproot "
                             "(version-1) witness output")
        self.treasury_prog = _witness_program(treasury_prog, self.treasury_ver)
        self.fee_bps = _int(fee_bps if fee_bps is not None else 0, "fee_bps")
        if not 0 <= self.fee_bps < FEE_BPS_DENOM:
            raise ValueError("fee_bps must be between 0 and %d" % (FEE_BPS_DENOM - 1))
        self.fee_ver = _int(fee_ver if fee_ver is not None else 1, "fee_ver")
        if self.fee_bps > 0:
            if self.fee_ver not in (0, 1):
                raise ValueError("the fee collector is a version-0 or a taproot "
                                 "(version-1) witness output")
            if not fee_prog:
                raise ValueError("fee_prog is required when fee_bps is non-zero")
            self.fee_prog = _witness_program(fee_prog, self.fee_ver)
        else:
            self.fee_prog = None
        self.min_lot = _int(min_lot, "min_lot")
        self.close_locktime = _int(close_locktime, "close_locktime")
        self.reclaim_xonly = _hex32(reclaim_xonly, "reclaim_xonly")
        self.total_atoms = _int(total_atoms, "total_atoms") if total_atoms is not None else None
        # A capped sale: each buyer's x-only key and the most that key may buy,
        # in token atoms. The list is committed in the address, through the
        # capped-sale covenant's state (capped.py); without it the sale is the
        # ordinary permissionless one, whose caps are Levo's policy.
        self.allocations = None
        if allocations is not None:
            import capped as CAP
            try:
                self.allocations = CAP.check_allocations(allocations)
            except CAP.CappedError as e:
                raise ValueError(str(e))
        # A Lightning sale (lnsale.py): buyers also pay in BTC over Lightning,
        # and the address gains the RESERVE leaf under the receiver's key.
        self.lightning = None
        if lightning is not None:
            if self.allocations is not None:
                raise ValueError("a sale is capped or paid over Lightning, not both")
            import lnsale as LN
            self.lightning = LN.LightningTerms.from_json(lightning)
        self._validate()

    @property
    def has_fee(self):
        return bool(self.fee_bps > 0 and self.fee_prog)

    @property
    def is_staker_fee_drip(self):
        return bool(self.has_fee
                    and self.fee_ver == STAKER_FEE_DRIP_WITNESS_VER
                    and self.fee_prog == STAKER_FEE_DRIP_PROGRAM_HEX)

    @property
    def slot_stride(self):
        return 4 if self.has_fee else 2

    def treasury_vout(self, k=0):
        k = int(k)
        return 4 * k + 1 if self.has_fee else 2 * k

    def remainder_vout(self, k=0):
        k = int(k)
        return 4 * k + 2 if self.has_fee else 2 * k + 1

    def fee_vout(self, k=0):
        return 4 * int(k) + 3 if self.has_fee else None

    @property
    def capped(self):
        return self.allocations is not None

    @property
    def treasury_spk(self):
        """The scriptPubKey the treasury credit must pay, as bytes."""
        prog = bytes.fromhex(self.treasury_prog)
        head = 0x51 if self.treasury_ver == 1 else 0x00
        return bytes([head, len(prog)]) + prog

    @property
    def fee_spk(self):
        """The scriptPubKey the platform fee output must pay, as bytes, or None."""
        if not self.has_fee:
            return None
        prog = bytes.fromhex(self.fee_prog)
        head = 0x51 if self.fee_ver == 1 else 0x00
        return bytes([head, len(prog)]) + prog

    def split_payment(self, payment_atoms):
        """Split a payment amount into (treasury_atoms, fee_atoms) using floor
        rounding for the platform fee so treasury + fee == payment_atoms."""
        total = int(payment_atoms)
        if not self.has_fee:
            return total, 0
        fee = (total * self.fee_bps) // FEE_BPS_DENOM
        return total - fee, fee

    def _validate(self):
        if self.price_num < 1 or self.price_den < 1:
            raise ValueError("the price must be more than zero")
        if self.min_lot < 1:
            raise ValueError("the minimum purchase must be at least one atom")
        if self.token_asset == self.payment_asset:
            raise ValueError("a sale cannot price a token in itself")
        if self.close_locktime < 1:
            raise ValueError("the close must be set; a sale with no close could "
                             "never be reclaimed")
        if EC.lift_x(int(self.reclaim_xonly, 16)) is None:
            # An x-only public key is the x coordinate of a curve point, and
            # not every 32-byte number is one. A reclaim leaf built on a value
            # that is not a point can never be satisfied by any signature: the
            # tokens could be sold, and whatever did not sell would stay in the
            # covenant for good. Nothing later in the sale's life can catch
            # this, so it is caught before the address exists.
            raise ValueError(
                "the reclaim key is not an x-only public key: no point on the "
                "curve has that x coordinate, so the reclaim path could never "
                "be signed and unsold tokens would stay locked for ever. Use "
                "the key `levo keygen` prints")
        if self.close_locktime > 0xffffffff:
            # nLockTime is 32 bits. A larger operand compiles into the reclaim
            # leaf and can never be satisfied: the tokens could be sold but
            # never taken back.
            raise ValueError("the close must be a block height or a unix time, no "
                             "larger than 4294967295")
        if self.total_atoms is not None:
            if self.total_atoms < self.min_lot:
                raise ValueError("the amount for sale must be at least the minimum purchase, "
                                 "or the sale could never be bought")
            self.assert_no_overflow(self.total_atoms)
        if self.allocations is not None:
            if self.has_fee:
                raise ValueError("a capped sale does not support a platform fee split")
            short = [c for _, c in self.allocations if c < self.min_lot]
            if short:
                raise ValueError("%d of the allocation list's caps are below the minimum purchase, "
                                 "so those buyers could never buy" % len(short))

    def assert_no_overflow(self, locked_atoms):
        """The leaf prices with OP_MUL64/OP_ADD64, which ABORT on signed 64-bit
        overflow. A sale that can overflow is one whose last buyers cannot buy,
        leaving tokens reclaimable but unsellable. Refuse it at listing time,
        while it is still free to fix. A capped sale prices at 128 bits and
        cannot overflow.
        """
        if self.allocations is not None:
            return
        bound = self.price_num * int(locked_atoms) + self.price_den - 1
        if bound >= (1 << 63):
            raise ValueError(
                "sale size times price overflows the covenant's 64-bit "
                "arithmetic (%d >= 2**63). Reduce the price to lowest terms "
                "(%d/%d reduces to %d/%d), lower the denomination, or split the "
                "sale." % ((bound, self.price_num, self.price_den)
                           + canonical_price(self.price_num, self.price_den)))
        if self.has_fee:
            max_cost = bound // self.price_den
            if max_cost * self.fee_bps >= (1 << 63):
                raise ValueError(
                    "sale payment times fee_bps overflows the covenant's 64-bit "
                    "arithmetic (%d >= 2**63). Split the sale or lower its total."
                    % (max_cost * self.fee_bps))

    def cost_for(self, token_atoms):
        n = int(token_atoms)
        if n < self.min_lot:
            raise ValueError("below the sale's minimum lot of %d atoms" % self.min_lot)
        return (n * self.price_num + self.price_den - 1) // self.price_den

    def to_json(self):
        out = {
            "token_asset": self.token_asset,
            "payment_asset": self.payment_asset,
            "price_num": self.price_num,
            "price_den": self.price_den,
            "treasury_prog": self.treasury_prog,
            "treasury_ver": self.treasury_ver,
            "min_lot": atoms_out(self.min_lot),
            "close_locktime": self.close_locktime,
            "reclaim_xonly": self.reclaim_xonly,
            "total_atoms": atoms_out(self.total_atoms),
        }
        if self.allocations is not None:
            out["allocations"] = [{"key": k, "cap_atoms": atoms_out(c)} for k, c in self.allocations]
        if self.lightning is not None:
            out["lightning"] = self.lightning.to_json()
        if self.has_fee:
            out["fee_bps"] = self.fee_bps
            out["fee_prog"] = self.fee_prog
            out["fee_ver"] = self.fee_ver
        return out

    @classmethod
    def from_json(cls, d):
        if not isinstance(d, dict):
            raise ValueError("terms must be an object")
        for k in ("token_asset", "payment_asset", "price_num", "price_den",
                  "treasury_prog", "min_lot", "close_locktime", "reclaim_xonly"):
            if d.get(k) is None:
                raise ValueError("the terms are missing %s" % k)
        return cls(d["token_asset"], d["payment_asset"], d["price_num"],
                   d["price_den"], d["treasury_prog"], d["min_lot"],
                   d["close_locktime"], d["reclaim_xonly"], d.get("total_atoms"),
                   treasury_ver=d.get("treasury_ver", 1), allocations=d.get("allocations"),
                   lightning=d.get("lightning"), fee_bps=d.get("fee_bps", 0),
                   fee_prog=d.get("fee_prog"), fee_ver=d.get("fee_ver", 1))


class SaleCovenant:
    """A derived sale: its leaves, its address, and the check a client must run."""

    def __init__(self, terms, internal_key=NUMS):
        if internal_key != NUMS:
            raise ValueError(
                "a Levo sale must use the NUMS internal key. Any other internal "
                "key gives the project a key path, and therefore a way to spend "
                "the sale out from under its buyers.")
        self.terms = terms
        self.sell_leaf = build_sell_leaf(
            asset_to_wire(terms.token_asset), asset_to_wire(terms.payment_asset),
            terms.price_num, terms.price_den,
            bytes.fromhex(terms.treasury_prog), terms.min_lot,
            treasury_ver=terms.treasury_ver,
            fee_bps=terms.fee_bps,
            fee_prog=bytes.fromhex(terms.fee_prog) if terms.has_fee else None,
            fee_ver=terms.fee_ver)
        self.reclaim_leaf = build_reclaim_leaf(
            terms.close_locktime, bytes.fromhex(terms.reclaim_xonly))
        self.tap = K.Taptree(internal_key,
                             [("sell", self.sell_leaf), ("reclaim", self.reclaim_leaf)])
        self.script_pubkey = self.tap.script_pubkey

    @property
    def spk_hex(self):
        return self.script_pubkey.hex()

    def sell_witness(self):
        """A buy needs no witness data: the leaf reads the price it must be paid
        straight out of the transaction."""
        return self.tap.witness("sell")

    def reclaim_witness(self, project_sig):
        return self.tap.witness("reclaim", project_sig)

    def verify_funding(self, onchain_spk):
        """THE check. Rebuild the sale address from the published terms and
        compare it to the scriptPubKey actually funded on chain.

        Terms and address are the same fact stated twice, so this catches a
        price altered by one atom, a swapped treasury, a moved close date, or a
        different token -- each of which would otherwise be a sale that looks
        like the published one and pays somebody else. A client that skips it
        has put Levo back in a position of trust.
        """
        if isinstance(onchain_spk, str):
            onchain_spk = bytes.fromhex(onchain_spk)
        if bytes(onchain_spk) != self.script_pubkey:
            raise ValueError(
                "funded scriptPubKey %s does not match the sale terms, which "
                "derive %s" % (bytes(onchain_spk).hex(), self.spk_hex))
        if self.tap.internal_key != NUMS:
            raise ValueError("internal key is not NUMS")
        return True


def derive(terms, internal_key=NUMS):
    if getattr(terms, "allocations", None) is not None:
        if internal_key != NUMS:
            raise ValueError("a Levo sale must use the NUMS internal key")
        import capped as CAP
        return CAP.CappedCovenant(terms)
    if getattr(terms, "lightning", None) is not None:
        if internal_key != NUMS:
            raise ValueError("a Levo sale must use the NUMS internal key")
        import lnsale as LN
        return LN.LightningCovenant(terms)
    return SaleCovenant(terms, internal_key)


def _check_vectors():
    if not VECTORS_PATH.is_file():
        return
    vectors = json.loads(VECTORS_PATH.read_text())
    for v in vectors["cases"]:
        # Deliberately the raw builders, not SaleTerms: these vectors pin the
        # BYTES the leaves are made of, given wire-order inputs. The display-to-
        # wire convention is a separate layer with its own tests.
        fee_bps = int(v.get("fee_bps") or 0)
        fee_prog = bytes.fromhex(v["fee_prog"]) if v.get("fee_prog") else None
        fee_ver = int(v.get("fee_ver", 1))
        treasury_ver = int(v.get("treasury_ver", 1))
        sell = build_sell_leaf(bytes.fromhex(v["token"]), bytes.fromhex(v["payment"]),
                               v["rate_num"], v["rate_den"],
                               bytes.fromhex(v["treasury_prog"]), v["min_lot"],
                               treasury_ver=treasury_ver,
                               fee_bps=fee_bps, fee_prog=fee_prog, fee_ver=fee_ver)
        reclaim = build_reclaim_leaf(v["close_locktime"],
                                     bytes.fromhex(v["reclaim_x"]))
        tap = K.Taptree(NUMS, [("sell", sell), ("reclaim", reclaim)])
        got = {"sell_leaf": sell.hex(),
               "reclaim_leaf": reclaim.hex(),
               "spk": tap.script_pubkey.hex()}
        for k, want in v["expect"].items():
            if got[k] != want:
                raise CovenantDrift(
                    "covenant drift in case %r: %s is %s, golden vector says %s. "
                    "Levo will not derive sale addresses from an unverified "
                    "builder." % (v["name"], k, got[k], want))


_check_vectors()
