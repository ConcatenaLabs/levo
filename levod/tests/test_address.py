"""Address checks: the encoder against an address a live node printed, and the
decoder against the encoder, the reference vectors, and the mistakes a user
can make -- a confidential address, another chain's address, a typo."""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import address as A  # noqa: E402

# The Helios Grid sale on the Sequentia testnet: the node printed this address
# for this scriptPubKey.
LIVE_SPK = "512096ec3dd929d60f1bdaca389a5461e2b044dc1c41561bcd92e3897327781c96a1"
LIVE_ADDR = "tb1pjmkrmkff6c83hkk28zd9gc0zkpzdc8zp2cdumyhr39ejw7quj6ssw5ug74"


def test_encoder_matches_the_node(t):
    t.eq(A.from_script_pubkey(LIVE_SPK, "tb"), LIVE_ADDR, "bech32m matches a live node")
    t.eq(A.from_script_pubkey("0014" + "ab" * 20, "tb")[:4], "tb1q", "v0 is bech32")
    t.eq(A.from_script_pubkey("6a04deadbeef", "tb"), None, "an OP_RETURN is not an address")


def test_decoder_inverts_the_encoder(t):
    for spk in (LIVE_SPK, "0014" + "ab" * 20, "0020" + "cd" * 32, "5120" + "ef" * 32):
        for hrp in ("tb", "bc", "ert"):
            addr = A.from_script_pubkey(spk, hrp)
            t.eq(A.to_script_pubkey(addr, hrp).hex(), spk, "round trip %s %s" % (hrp, spk[:6]))
    t.eq(A.to_script_pubkey(LIVE_ADDR.upper(), "tb").hex(), LIVE_SPK, "uppercase is accepted")


def test_reference_vectors(t):
    # BIP173 / BIP350 vectors: a v0 P2WPKH and a v1 P2TR.
    t.eq(A.to_script_pubkey("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4").hex(),
         "0014751e76e8199196d454941c45d1b3a323f1433bd6", "BIP173 v0 vector")
    t.eq(A.to_script_pubkey("bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj0").hex(),
         "512079be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
         "BIP350 v1 vector")


def test_user_mistakes_get_a_reason(t):
    def refuses(addr, needle, what, hrp=None):
        try:
            A.to_script_pubkey(addr, hrp)
            t.ok(False, what + " (accepted)")
        except ValueError as e:
            t.ok(needle in str(e), what, str(e))

    refuses("tsqb1qqfw9w0z4lq8lqm0ma5m0q3e6rnwm6wqhhk9n4l0u3f6yg9d3rxkcpxyzhsrkcqnfcd0",
            "confidential", "a blinded address is refused with the reason")
    refuses(LIVE_ADDR[:-1] + "5", "checksum", "a typo is caught")
    refuses("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", "begin tb1",
            "another chain's address is refused", hrp="tb")
    refuses("hello", "not a bech32", "a non-address is refused")
    refuses("tsqb1qqdnyja20gdafrcnrd4jyp7zuf62ywuggvazutzylqs7fr0xyl2cjy78mrfvke8ffgg8eulg3ate62ntgvm3e6leyy39g7q8c9",
            "confidential", "a full-length confidential address is named as one, not as 'not an address'")
    refuses("mipcBbFg9gMiCh81Kj8tqqdgoZub1ZJRfn", "legacy",
            "a legacy address is named as one, not as mixed case")
    refuses("mipcBbFg9gMiCh81Kj8tqqdgoZub1ZJRfn", "tb1", "and told which witness prefix to ask for")
    refuses("", "no address", "an empty address is refused")
    refuses("tb1Qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx", "mixed", "mixed case is refused")


def test_treasury_must_be_taproot(t):
    t.eq(A.taproot_program(LIVE_ADDR, "tb"), LIVE_SPK[4:], "a v1 program comes back as hex")
    try:
        A.taproot_program(A.from_script_pubkey("0014" + "ab" * 20, "tb"), "tb")
        t.ok(False, "a v0 treasury address is refused")
    except ValueError as e:
        t.ok("taproot" in str(e), "a v0 treasury address is refused with the reason", str(e))


def test_hrp_for_chain(t):
    t.eq(A.hrp_for("test"), "tb", "testnet")
    t.eq(A.hrp_for("sequentia"), "bc", "mainnet")
    t.eq(A.hrp_for("elementsregtest"), "ert", "regtest")
    t.eq(A.hrp_for("some-new-chain"), "tb", "an unknown chain gets the default")
    t.eq(A.hrp_for("some-new-chain", default=None), None,
         "and a caller that would rather know says so")


def test_staker_fee_drip_addresses_and_network_resolution(t):
    want_prog = "583c3a46f329e53f91c25e80802b3c5a6a6754599c24e52ba1c989039c9c8c4c"
    want_spk = "5120" + want_prog
    want_tb = "tb1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xqc7ashq"
    want_ert = "ert1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xqy5lgt7"
    want_bc = "bc1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xq0ktld0"

    t.eq(A.STAKER_FEE_DRIP_PROGRAM_HEX, want_prog, "canonical StakerFeeDrip 32-byte program")
    t.eq(A.STAKER_FEE_DRIP_SPK_HEX, want_spk, "canonical StakerFeeDrip 34-byte scriptPubKey")
    t.eq(len(bytes.fromhex(A.STAKER_FEE_DRIP_SPK_HEX)), 34, "StakerFeeDrip SPK is 34 bytes")
    t.eq(A.DEFAULT_STAKER_FEE_DRIP_BPS, 400, "recommended StakerFeeDrip launchpad fee rate is 400 bps")
    t.eq(A.STAKER_FEE_DRIP_ADDRESSES["tb"], want_tb, "pinned sequentia-testnet StakerFeeDrip address")
    t.eq(A.STAKER_FEE_DRIP_ADDRESSES["ert"], want_ert, "pinned elementsregtest StakerFeeDrip address")
    t.eq(A.STAKER_FEE_DRIP_ADDRESSES["bc"], want_bc, "pinned mainnet StakerFeeDrip address")

    # Exact round-trip Bech32m decode and encode on testnet, regtest, and mainnet.
    for hrp, addr in (("tb", want_tb), ("ert", want_ert), ("bc", want_bc)):
        t.eq(A.to_script_pubkey(addr, hrp).hex(), want_spk,
             "Bech32m decode of %s StakerFeeDrip address matches STAKER_FEE_DRIP_SPK_HEX" % hrp)
        t.eq(A.from_script_pubkey(want_spk, hrp), addr,
             "Bech32m encode of STAKER_FEE_DRIP_SPK_HEX for %s matches pinned address" % hrp)
        t.eq(A.witness_program(addr, hrp), (1, want_prog),
             "witness_program(%s) returns witness v1 + 32-byte program" % hrp)
        t.ok(A.is_staker_fee_drip_address(addr), "recognises %s StakerFeeDrip address" % hrp)

    t.ok(A.is_staker_fee_drip_spk(want_spk), "recognises StakerFeeDrip SPK hex")
    t.ok(A.is_staker_fee_drip_spk(bytes.fromhex(want_spk)), "recognises StakerFeeDrip SPK bytes")
    t.ok(not A.is_staker_fee_drip_spk(LIVE_SPK), "non-drip taproot SPK is not StakerFeeDrip")
    t.ok(not A.is_staker_fee_drip_address(LIVE_ADDR), "non-drip taproot address is not StakerFeeDrip")

    # Symbolic network resolution for both chain names and HRPs.
    for net, want in (
        ("test", want_tb),
        ("testnet", want_tb),
        ("tb", want_tb),
        ("elementsregtest", want_ert),
        ("regtest", want_ert),
        ("ert", want_ert),
        ("sequentia", want_bc),
        ("main", want_bc),
        ("bc", want_bc),
    ):
        t.eq(A.staker_fee_drip_address(net), want, "staker_fee_drip_address(%r)" % net)
        t.eq(A.resolve_fee_address("staker-fee-drip", net), want,
             "resolve_fee_address('staker-fee-drip', %r)" % net)
        t.eq(A.resolve_fee_address("  STAKER-FEE-DRIP  ", net), want,
             "case-insensitive staker-fee-drip alias for %r" % net)

    # Explicit non-preset addresses pass through unchanged.
    t.eq(A.resolve_fee_address(LIVE_ADDR, "tb"), LIVE_ADDR, "explicit address passes through unchanged")
    t.eq(A.resolve_fee_address("", "tb"), None, "empty address resolves to None")
    t.eq(A.resolve_fee_address(None, "tb"), None, "None resolves to None")

    # Unknown or missing networks must be rejected loudly (never guessing 'tb').
    # Names no Sequentia node reports are unknown too: the shared chain table
    # holds real chain IDs only, so the fee prefix always matches `hrp`.
    for bad in ("unknown", "signet", "liquidv1", "seq", "ex", "custom-chain", "", "   ", None, 42,
                "mainnet", "sequentia-mainnet", "sequentia-testnet"):
        for fn in (lambda b=bad: A.staker_fee_drip_address(b),
                   lambda b=bad: A.resolve_fee_address("staker-fee-drip", b)):
            try:
                fn()
                t.ok(False, "unknown network %r must be refused" % (bad,))
            except ValueError as e:
                t.ok("unknown network" in str(e), "refuses unknown network %r loudly" % (bad,), str(e))


def test_chain_table_holds_real_chain_ids_only(t):
    for name in ("mainnet", "sequentia-mainnet", "sequentia-testnet"):
        t.ok(name not in A.CHAIN_HRP, "%r is not a chain ID and stays out of CHAIN_HRP" % name)
        t.eq(A.hrp_for(name, default=None), None, "hrp_for(%r) does not invent a prefix" % name)
    # Every chain the table knows resolves the preset with that same prefix.
    for chain, hrp in A.CHAIN_HRP.items():
        t.eq(A.staker_fee_drip_address(chain), A.STAKER_FEE_DRIP_ADDRESSES[hrp],
             "StakerFeeDrip prefix for %r is hrp_for's %r" % (chain, hrp))
