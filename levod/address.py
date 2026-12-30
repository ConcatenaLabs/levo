"""Addresses: turning a scriptPubKey into something a person can check.

A sale's identity is its scriptPubKey, but nobody funds a scriptPubKey by hand.
This encodes the same bytes as the bech32m address a wallet will accept, so the
project can copy one string and the buyer can compare one string.

Sequentia's default addresses are unblinded and use the same bech32/bech32m
format as Bitcoin -- that is the point of being transparent by default, and it
is why a Sequentia address looks like a Bitcoin one. Confidential addresses are
a separate, opt-in format (blech32) and never appear here: a sale covenant's
outputs must be explicit, because the covenant reads them with introspection and
refuses anything it cannot read.
"""

import hashlib

CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
BECH32M_CONST = 0x2bc830a3


def _polymod(values):
    gen = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3]
    chk = 1
    for v in values:
        top = chk >> 25
        chk = (chk & 0x1ffffff) << 5 ^ v
        for i in range(5):
            chk ^= gen[i] if ((top >> i) & 1) else 0
    return chk


def _hrp_expand(hrp):
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _convertbits(data, frombits, tobits, pad=True):
    acc = 0
    bits = 0
    ret = []
    maxv = (1 << tobits) - 1
    max_acc = (1 << (frombits + tobits - 1)) - 1
    for value in data:
        if value < 0 or (value >> frombits):
            return None
        acc = ((acc << frombits) | value) & max_acc
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad:
        if bits:
            ret.append((acc << (tobits - bits)) & maxv)
    elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
        return None
    return ret


def encode_segwit(hrp, witver, witprog):
    """The bech32 (v0) or bech32m (v1+) address for a witness program."""
    if witver < 0 or witver > 16:
        raise ValueError("witness version out of range")
    if len(witprog) not in (20, 32):
        raise ValueError("witness program must be 20 or 32 bytes")
    data = [witver] + _convertbits(list(witprog), 8, 5)
    const = 1 if witver == 0 else BECH32M_CONST
    values = _hrp_expand(hrp) + data
    polymod = _polymod(values + [0, 0, 0, 0, 0, 0]) ^ const
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(CHARSET[d] for d in data + checksum)


def _bech32_verify(hrp, data):
    """Which checksum a bech32 string carries: 'bech32', 'bech32m' or None."""
    const = _polymod(_hrp_expand(hrp) + data)
    if const == 1:
        return "bech32"
    if const == BECH32M_CONST:
        return "bech32m"
    return None


# The confidential (blech32) prefixes on the chains Levo runs on. A covenant
# reads the outputs it checks, so nothing it builds can be addressed to one.
CONFIDENTIAL_HRPS = ("tsqb", "sqb", "el", "lq", "tlq")

# The unblinded prefix a wallet uses on the same chain as each confidential
# one. Sequentia's unblinded addresses are Bitcoin's own format, which is why
# `tsqb` sits beside `tb` rather than beside a prefix of its own.
UNBLINDED_FOR = {"tsqb": "tb", "sqb": "bc", "el": "ert", "lq": "ex", "tlq": "tex"}


_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _is_base58check(a):
    """Whether this is a base58check payload with a good checksum: the legacy
    address form. Only the shape is judged here, never the chain."""
    if not 25 <= len(a) <= 40 or any(c not in _B58 for c in a):
        return False
    n = 0
    for c in a:
        n = n * 58 + _B58.index(c)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    raw = b"\x00" * (len(a) - len(a.lstrip("1"))) + raw
    if len(raw) < 25:
        return False
    body, check = raw[:-4], raw[-4:]
    return hashlib.sha256(hashlib.sha256(body).digest()).digest()[:4] == check


def _plain_hint(a):
    """The unblinded witness prefix a legacy address's wallet also has, by
    the legacy version byte where it tells the chains apart: Bitcoin-style
    testnet and regtest bytes say tb/ert, the mainnet ones bc."""
    first = a[0]
    if first in "mn2":
        return "tb"
    if first in "13":
        return "bc"
    return "tb"


def decode(addr):
    """(hrp, witness version, program bytes) for a bech32 or bech32m address.

    Raises ValueError with a reason a user can act on: a confidential
    address, a checksum that does not match, a program of the wrong length,
    or something that is not an address at all.
    """
    a = str(addr or "").strip()
    if not a:
        raise ValueError("no address given")
    if _is_base58check(a):
        # A legacy address decodes, so it is an address; it is just not one
        # a witness program can be read out of, and saying "mixed case" about
        # it sends the person looking for a typo that is not there.
        raise ValueError(
            "%s is a legacy address. A sale pays witness addresses only, so ask "
            "your wallet for one beginning %s1" % (addr, _plain_hint(a)))
    if a != a.lower() and a != a.upper():
        raise ValueError("an address is all lowercase or all uppercase, not mixed")
    a = a.lower()
    pos = a.rfind("1")
    # A confidential address is longer than bech32 allows, so it is named
    # before the length is judged; otherwise it would be called "not an
    # address", which sends nobody to the unblinded one their wallet has.
    if pos >= 1 and a[:pos] in CONFIDENTIAL_HRPS:
        hrp = a[:pos]
        plain = UNBLINDED_FOR.get(hrp)
        raise ValueError(
            "%s is a confidential address. Everything a sale covenant touches "
            "has to be explicit, so use an unblinded address%s" %
            (addr, (" -- the same wallet has one, beginning %s1" % plain)
             if plain else ", which the same wallet also has"))
    if pos < 1 or pos + 7 > len(a) or len(a) > 90:
        raise ValueError("%r is not a bech32 address" % addr)
    hrp, body = a[:pos], a[pos + 1:]
    if hrp in CONFIDENTIAL_HRPS:
        # The unblinded twin of a confidential address on the same chain: the
        # wallet has one, and naming its prefix is the difference between an
        # instruction and a riddle. UNBLINDED_FOR maps each confidential prefix
        # to it, rather than naming one chain's.
        plain = UNBLINDED_FOR.get(hrp)
        raise ValueError(
            "%s is a confidential address. Everything a sale covenant touches "
            "has to be explicit, so use an unblinded address%s" %
            (addr, (" -- the same wallet has one, beginning %s1" % plain)
             if plain else ", which the same wallet also has"))
    if any(c not in CHARSET for c in body):
        raise ValueError("%r is not a bech32 address" % addr)
    data = [CHARSET.index(c) for c in body]
    kind = _bech32_verify(hrp, data)
    if kind is None:
        raise ValueError("%s has a bad checksum; check it for a typo" % addr)
    witver = data[0]
    prog = _convertbits(data[1:-6], 5, 8, False)
    if prog is None or witver > 16:
        raise ValueError("%s is not a valid witness address" % addr)
    if witver == 0 and kind != "bech32":
        raise ValueError("%s is a version-0 program with a bech32m checksum" % addr)
    if witver != 0 and kind != "bech32m":
        raise ValueError("%s is a version-%d program with a bech32 checksum" % (addr, witver))
    if witver == 0 and len(prog) not in (20, 32):
        raise ValueError("%s carries a witness program of the wrong length" % addr)
    if witver == 1 and len(prog) != 32:
        # A version-1 program of any other length is not taproot; the chain
        # treats it as anyone-can-spend, so paying one is giving the money to
        # whoever spends it first.
        raise ValueError(
            "%s is a version-1 address whose program is %d bytes rather than 32, "
            "which this chain treats as anyone-can-spend" % (addr, len(prog)))
    if witver > 1 and not 2 <= len(prog) <= 40:
        raise ValueError("%s carries a witness program of the wrong length" % addr)
    return hrp, witver, bytes(prog)


def to_script_pubkey(addr, hrp=None):
    """The scriptPubKey bytes an address stands for.

    `hrp`, when given, is the chain's unblinded prefix, and an address from a
    different chain is refused: sending a purchase's tokens to a Bitcoin
    address that happens to share the format would burn them.

    Witness versions above 1 are refused as well. The chain accepts them as
    anyone-can-spend until a future rule gives them meaning, so tokens paid to
    one are not the buyer's, they are the first taker's.
    """
    got_hrp, witver, prog = decode(addr)
    if hrp and got_hrp != hrp:
        raise ValueError(
            "%s is a %s address, but this chain's addresses begin %s1"
            % (addr, got_hrp, hrp))
    if witver > 1:
        raise ValueError(
            "%s is a version-%d witness address, which this chain treats as "
            "anyone-can-spend: whatever is paid to it belongs to whoever "
            "spends it first. Use a %s1q or %s1p address"
            % (addr, witver, got_hrp, got_hrp))
    ver_byte = 0 if witver == 0 else 0x50 + witver
    return bytes([ver_byte, len(prog)]) + prog


def check_script_pubkey(spk_hex, what="that output"):
    """Refuse a raw scriptPubKey Levo should not pay to.

    A caller may give a scriptPubKey instead of an address, which skips every
    check the address form carries. Only the two witness versions the chain
    enforces today are accepted: a version-2 or later program is
    anyone-can-spend, and a bare or non-standard script would not relay.
    """
    text = str(spk_hex or "").lower()
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        raise ValueError("%s: scriptPubKey must be hex" % what)
    if len(raw) == 22 and raw[0] == 0x00 and raw[1] == 0x14:
        return text
    if len(raw) == 34 and raw[0] == 0x00 and raw[1] == 0x20:
        return text
    if len(raw) == 34 and raw[0] == 0x51 and raw[1] == 0x20:
        return text
    if len(raw) >= 2 and raw[0] in range(0x52, 0x61):
        raise ValueError(
            "%s: that is a version-%d witness program, which this chain treats "
            "as anyone-can-spend -- whatever is paid to it belongs to whoever "
            "spends it first" % (what, raw[0] - 0x50))
    raise ValueError(
        "%s: Levo pays to witness outputs -- a version-0 key or script hash, or "
        "a taproot output. Give the address your wallet shows instead" % what)


def witness_program(addr, hrp=None):
    """(witness version, program hex) for an address Levo can pay to.

    A sale's treasury may be either kind of witness output, so what matters is
    which one it is -- the version goes into the leaf beside the program.
    """
    got_hrp, witver, prog = decode(addr)
    if hrp and got_hrp != hrp:
        raise ValueError(
            "%s is a %s address, but this chain's addresses begin %s1"
            % (addr, got_hrp, hrp))
    if witver > 1:
        raise ValueError(
            "%s is a version-%d witness address, which this chain treats as "
            "anyone-can-spend: whatever is paid to it belongs to whoever spends "
            "it first" % (addr, witver))
    if witver == 0 and len(prog) not in (20, 32):
        raise ValueError("%s carries a witness program of the wrong length" % addr)
    if witver == 1 and len(prog) != 32:
        raise ValueError("%s is not a taproot output" % addr)
    return witver, prog.hex()


def taproot_program(addr, hrp=None):
    """The 32-byte program of a taproot (witness v1) address, as hex."""
    got_hrp, witver, prog = decode(addr)
    if hrp and got_hrp != hrp:
        raise ValueError(
            "%s is a %s address, but this chain's addresses begin %s1"
            % (addr, got_hrp, hrp))
    if witver != 1 or len(prog) != 32:
        raise ValueError(
            "%s is not a taproot address. The treasury has to be one, because "
            "the covenant checks a 32-byte version-1 program; ask your wallet "
            "for a taproot (bech32m, %s1p...) address" % (addr, got_hrp))
    return prog.hex()


def from_script_pubkey(spk, hrp="tb"):
    """The address for a witness scriptPubKey, or None if it is not one.

    `hrp` is the chain's unblinded prefix: `tb` on the Sequentia testnet, `bc`
    on mainnet, `ert` on the regtest the functional tests use.
    """
    b = bytes.fromhex(spk) if isinstance(spk, str) else bytes(spk)
    if len(b) < 4 or len(b) > 42:
        return None
    ver_byte = b[0]
    if ver_byte == 0:
        witver = 0
    elif 0x51 <= ver_byte <= 0x60:
        witver = ver_byte - 0x50
    else:
        return None
    if b[1] != len(b) - 2:
        return None
    prog = b[2:]
    if len(prog) not in (20, 32):
        return None
    return encode_segwit(hrp, witver, prog)


# The address prefix each chain Levo knows uses. Sequentia's unblinded
# addresses are Bitcoin's own format, so its prefixes are Bitcoin's.
CHAIN_HRP = {"sequentia": "bc", "main": "bc", "test": "tb", "testnet": "tb",
             "regtest": "ert", "elementsregtest": "ert"}


def hrp_for(chain, default="tb"):
    """The address prefix for a chain by name.

    A chain nobody named here gets `default`, and the caller decides what that
    is: guessing "tb" for an unknown mainnet-like chain would encode every
    address on it with a testnet prefix, and a wallet would refuse them all.
    """
    return CHAIN_HRP.get(str(chain).lower(), default)


# Canonical keyless StakerFeeDrip witness-v1 covenant.
STAKER_FEE_DRIP_ALIAS = "staker-fee-drip"
STAKER_FEE_DRIP_WITNESS_VER = 1
STAKER_FEE_DRIP_PROGRAM_HEX = "583c3a46f329e53f91c25e80802b3c5a6a6754599c24e52ba1c989039c9c8c4c"
STAKER_FEE_DRIP_SPK_HEX = "5120" + STAKER_FEE_DRIP_PROGRAM_HEX
DEFAULT_STAKER_FEE_DRIP_BPS = 400

STAKER_FEE_DRIP_ADDRESSES = {
    "bc": "bc1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xq0ktld0",
    "tb": "tb1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xqc7ashq",
    "ert": "ert1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xqy5lgt7",
}


def staker_fee_drip_address(network):
    """The canonical Bech32m StakerFeeDrip address for `network` (a chain name
    in CHAIN_HRP or a supported unblinded HRP in {'bc', 'tb', 'ert'}).

    Only the chain names CHAIN_HRP knows are accepted, so the prefix chosen
    here is always the one the server encodes every other address with.

    Unknown or missing networks raise ValueError loudly rather than falling
    back to a testnet prefix.
    """
    if not isinstance(network, str) or not network.strip():
        raise ValueError(
            "unknown network %r for StakerFeeDrip; expected a supported "
            "Sequentia chain name or HRP (bc, tb, ert)" % (network,))
    key = network.strip().lower()
    hrp = key if key in STAKER_FEE_DRIP_ADDRESSES else CHAIN_HRP.get(key)
    if hrp not in STAKER_FEE_DRIP_ADDRESSES:
        raise ValueError(
            "unknown network %r for StakerFeeDrip; expected a supported "
            "Sequentia chain name or HRP (bc, tb, ert)" % network)
    return STAKER_FEE_DRIP_ADDRESSES[hrp]


def resolve_fee_address(fee_address, network=None):
    """Resolve `fee_address`, expanding the symbolic preset 'staker-fee-drip'
    to the active network's canonical StakerFeeDrip Bech32m address."""
    if fee_address is None:
        return None
    raw = str(fee_address).strip()
    if not raw:
        return None
    if raw.lower() == STAKER_FEE_DRIP_ALIAS:
        return staker_fee_drip_address(network)
    return raw


def is_staker_fee_drip_spk(spk):
    """Whether `spk` (bytes or hex string) is the canonical StakerFeeDrip scriptPubKey."""
    if spk is None:
        return False
    if isinstance(spk, (bytes, bytearray)):
        hexed = bytes(spk).hex()
    elif isinstance(spk, str):
        hexed = spk.strip().lower()
    else:
        return False
    return hexed == STAKER_FEE_DRIP_SPK_HEX


def is_staker_fee_drip_address(addr):
    """Whether `addr` decodes to the canonical StakerFeeDrip witness-v1 output."""
    try:
        got_hrp, witver, prog = decode(addr)
    except ValueError:
        return False
    return (got_hrp in STAKER_FEE_DRIP_ADDRESSES
            and witver == STAKER_FEE_DRIP_WITNESS_VER
            and prog.hex() == STAKER_FEE_DRIP_PROGRAM_HEX)


def _check_staker_fee_drip():
    for hrp, addr in STAKER_FEE_DRIP_ADDRESSES.items():
        if to_script_pubkey(addr, hrp).hex() != STAKER_FEE_DRIP_SPK_HEX:
            raise RuntimeError("StakerFeeDrip address drift for %s" % hrp)
        if from_script_pubkey(STAKER_FEE_DRIP_SPK_HEX, hrp) != addr:
            raise RuntimeError("StakerFeeDrip encoder drift for %s" % hrp)


_check_staker_fee_drip()
