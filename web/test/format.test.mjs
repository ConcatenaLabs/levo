import { test } from 'node:test'
import assert from 'node:assert/strict'
import { amount, compact, toAtoms, atomsArg, bpsPercent, closeLabel, closeIn, vestLabel, vestsAhead, isHeightClose, pricePerToken, treasurySpk, feeSpk, isStakerFeeDrip, splitPayment, plain,
         capitalise, big, prose, priceLabel, tierSays, STAKER_FEE_DRIP_PROGRAM_HEX, STAKER_FEE_DRIP_SPK_HEX, DEFAULT_STAKER_FEE_DRIP_BPS } from '../src/lib/format.js'
import { xFor, yFor } from '../src/lib/beam.js'
import { addressOf, encodeSegwit, scriptForAddress } from '../src/lib/bech32.js'

test('amount formats atoms exactly, above 2**53 too', () => {
  assert.equal(amount(123450000000n), '1,234.5')
  assert.equal(amount('99999999999999999'), '999,999,999.99999999')
  assert.equal(amount(100000000n, 8), '1')
  assert.equal(amount(5n, 0), '5')
  assert.equal(amount(1234n, 2), '12.34')
  assert.equal(amount(-250000000n), '-2.5')
  assert.equal(amount(123456789n, 8, 2), '1.23')
})

test('toAtoms reads what a person types', () => {
  assert.equal(toAtoms('12.5'), 1250000000n)
  assert.equal(toAtoms('1,000'), 100000000000n)
  assert.equal(toAtoms('1,000,000.25'), 100000025000000n)
  // A comma that is not grouping thousands is not read as anything: in half
  // the world '10,5' is ten and a half, and 105 would be ten times the buy.
  assert.equal(toAtoms('10,5'), null)
  assert.equal(toAtoms('1,00'), null)
  assert.equal(toAtoms('1,0000'), null)
  assert.equal(toAtoms('.5'), 50000000n)
  assert.equal(toAtoms('1.'), 100000000n)
  assert.equal(toAtoms('1.123456789'), null)
  assert.equal(toAtoms('-1'), null)
  assert.equal(toAtoms('1e5'), null)
  assert.equal(toAtoms(''), null)
  assert.equal(toAtoms('3', 0), 3n)
  assert.equal(toAtoms('3.1', 0), null)
  assert.equal(atomsArg(toAtoms('90071992.54740993')), '9007199254740993')
})

test('compact abbreviates', () => {
  assert.equal(compact(4000000000000n), '40k')
  assert.equal(compact(100000000000000n), '1M')
  assert.equal(compact(99995000000000n), '1,000k')
  assert.equal(compact(150000000n), '1.5')
})

test('closes: heights below 500,000,000, times above, shown in UTC', () => {
  assert.equal(isHeightClose(499999999), true)
  assert.equal(isHeightClose(500000000), false)
  assert.equal(closeLabel(120000), 'block 120,000')
  assert.equal(closeLabel(1792307521), 'Oct 18 2026, 07:12 UTC')
  assert.equal(vestLabel(1803859200), '1 March 2027')
  assert.equal(vestLabel(210000), 'block 210,000')
  assert.equal(vestLabel(0), '')
  assert.equal(closeIn(120000, 118600), 'in about 1,400 blocks (23 hours)')
  assert.equal(closeIn(120000, 118560), 'in about 1,440 blocks (1 day)')
  assert.equal(closeIn(120000, 120000), 'closed')
  assert.equal(closeIn(120000, null), '')
  assert.equal(closeIn(1792307521, null, 1792307521 - 2 * 86400), 'in 2 days')
  assert.equal(closeIn(1792307521, null, 1792307521 + 1), 'closed')
})

test('price per token scales by the token decimals', () => {
  assert.equal(pricePerToken({ price_num: 1, price_den: 4 }, 8), 0.25)
  assert.equal(pricePerToken({ price_num: 1, price_den: 4 }, 2), 0.25e-6)
  assert.equal(pricePerToken({ price_num: 25, price_den: 100 }, 8), 0.25)
})

test('capitalise and big', () => {
  assert.equal(capitalise('the minimum purchase is 10 HLX'), 'The minimum purchase is 10 HLX')
  assert.equal(big('12'), 12n)
  assert.equal(big(undefined), 0n)
  assert.equal(big(3.7), 4n)
})

test('beam geometry: thresholds, the top tier, and equal stops', () => {
  const stops = [0, 40000, 200000, 1000000]
  assert.equal(xFor(0, stops), 0)
  assert.equal(xFor(40000, stops), 0.25)
  assert.equal(xFor(120000, stops), 0.375)
  assert.equal(xFor(1000000, stops), 0.75)
  assert.ok(xFor(10000000, stops) <= 0.75 + 0.85 / 4 + 1e-9)
  assert.equal(xFor(5, [0, 0, 10]), 0.5)
  assert.equal(yFor(0, 100, 30, 150), 150)
  assert.equal(yFor(100, 100, 30, 150), 30)
  assert.ok(yFor(25, 100, 30, 150) < 150 && yFor(25, 100, 30, 150) > 30)
})

test('bech32m encodes a taproot program and bech32 a v0 one', () => {
  assert.equal(addressOf('512096ec3dd929d60f1bdaca389a5461e2b044dc1c41561bcd92e3897327781c96a1', 'tb'),
               'tb1pjmkrmkff6c83hkk28zd9gc0zkpzdc8zp2cdumyhr39ejw7quj6ssw5ug74')
  assert.equal(encodeSegwit('bc', 0, '751e76e8199196d454941c45d1b3a323f1433bd6'),
               'bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4')
  assert.equal(encodeSegwit('bc', 1, '79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798'),
               'bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj0')
  assert.equal(addressOf('6a04deadbeef'), null)
})

test('a treasury scriptPubKey follows the version in the terms', () => {
  assert.equal(treasurySpk({ treasury_prog: 'aa'.repeat(32) }), '5120' + 'aa'.repeat(32))
  assert.equal(treasurySpk({ treasury_prog: 'bb'.repeat(32), treasury_ver: 1 }), '5120' + 'bb'.repeat(32))
  assert.equal(treasurySpk({ treasury_prog: 'cc'.repeat(20), treasury_ver: 0 }), '0014' + 'cc'.repeat(20))
  assert.equal(treasurySpk(null), '')
})

test('a close says the time of day, not just the date', () => {
  const label = closeLabel(2000000000)
  assert.match(label, /\d\d:\d\d UTC$/)
  assert.equal(closeLabel(900000), 'block 900,000')
})

test('a version-0 treasury script says how long its program is', () => {
  assert.equal(treasurySpk({ treasury_prog: 'bb'.repeat(20), treasury_ver: 0 }), '0014' + 'bb'.repeat(20))
  assert.equal(treasurySpk({ treasury_prog: 'cc'.repeat(32), treasury_ver: 0 }), '0020' + 'cc'.repeat(32))
})

test('feeSpk, splitPayment, and bpsPercent match the covenant split rule', () => {
  const terms = { fee_bps: 400, fee_prog: 'aa'.repeat(32), fee_ver: 1 }
  assert.equal(feeSpk(terms), '5120' + 'aa'.repeat(32))
  assert.equal(feeSpk({ fee_bps: 400, fee_prog: 'bb'.repeat(20), fee_ver: 0 }), '0014' + 'bb'.repeat(20))
  assert.equal(feeSpk({ fee_bps: 0, fee_prog: 'aa'.repeat(32) }), '')
  assert.equal(feeSpk(null), '')

  assert.deepEqual(splitPayment('25000000000', terms), { treasury: 24000000000n, fee: 1000000000n })
  assert.deepEqual(splitPayment('99', terms), { treasury: 96n, fee: 3n })
  assert.deepEqual(splitPayment('24', terms), { treasury: 24n, fee: 0n })
  assert.deepEqual(splitPayment('25000000000', { fee_bps: 0 }), { treasury: 25000000000n, fee: 0n })

  assert.equal(bpsPercent(400), '4%')
  assert.equal(bpsPercent(250), '2.5%')
  assert.equal(bpsPercent(0), '0%')
})

test('StakerFeeDrip constants and Bech32m round-trip across networks', () => {
  assert.equal(STAKER_FEE_DRIP_PROGRAM_HEX, '583c3a46f329e53f91c25e80802b3c5a6a6754599c24e52ba1c989039c9c8c4c')
  assert.equal(STAKER_FEE_DRIP_SPK_HEX, '5120583c3a46f329e53f91c25e80802b3c5a6a6754599c24e52ba1c989039c9c8c4c')
  assert.equal(DEFAULT_STAKER_FEE_DRIP_BPS, 400)

  const cases = [
    ['tb', 'tb1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xqc7ashq'],
    ['ert', 'ert1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xqy5lgt7'],
    ['bc', 'bc1ptq7r53hn98jnlywzt6qgq2eutf4xw4zensjw22apexys88yu33xq0ktld0'],
  ]
  for (const [hrp, addr] of cases) {
    assert.equal(scriptForAddress(addr, hrp), STAKER_FEE_DRIP_SPK_HEX, hrp + ' decodes to STAKER_FEE_DRIP_SPK_HEX')
    assert.equal(addressOf(STAKER_FEE_DRIP_SPK_HEX, hrp), addr, hrp + ' encodes to pinned address')
  }

  assert.equal(isStakerFeeDrip(STAKER_FEE_DRIP_SPK_HEX), true)
  assert.equal(isStakerFeeDrip({ fee_bps: 400, fee_prog: STAKER_FEE_DRIP_PROGRAM_HEX, fee_ver: 1 }), true)
  assert.equal(isStakerFeeDrip({ fee_bps: 0, fee_prog: STAKER_FEE_DRIP_PROGRAM_HEX, fee_ver: 1 }), false)
  assert.equal(isStakerFeeDrip({ fee_bps: 400, fee_prog: 'aa'.repeat(32), fee_ver: 1 }), false)
  assert.equal(isStakerFeeDrip(null), false)
})

test('plain drops the separators a command cannot take', () => {
  assert.equal(plain(20000000000000n, 8), '200000')
  assert.equal(plain(1n, 8), '0.00000001')
  assert.equal(plain(123456789012345678n, 8), '1234567890.12345678')
})

test('one of something is never "1 minutes"', () => {
  assert.equal(closeIn(120000, 119999), 'in about 1 block (1 minute)')
  assert.equal(closeIn(120000, 119998), 'in about 2 blocks (2 minutes)')
  assert.equal(closeIn(1792307521, null, 1792307521 - 60), 'in 1 minute')
  assert.equal(closeIn(1792307521, null, 1792307521 - 3600), 'in 1 hour')
  assert.equal(closeIn(1792307521, null, 1792307521 - 86400), 'in 1 day')
})

test('server prose gets the site dash', () => {
  assert.equal(prose('gone -- and not coming back'), 'gone — and not coming back')
  assert.equal(capitalise('no output at ab:1 -- it is spent'),
    'No output at ab:1 — it is spent')
  assert.equal(prose('levo rescue --terms sale.json'), 'levo rescue --terms sale.json')
})

test('a price is scaled by the payment asset, not by eight places', () => {
  // 1 token atom costs 1 payment atom. On an eight-place token and a two-place
  // payment asset that is 1e8 token atoms for 1e8 payment atoms of price...
  const terms = { price_num: 1, price_den: 1 }
  assert.equal(pricePerToken(terms, 8, 8), 1)
  assert.equal(pricePerToken(terms, 8, 2), 1000000)
  assert.equal(priceLabel(terms, 8, 2), '1,000,000')
  // and the default stays what it was for an eight-place payment asset.
  assert.equal(priceLabel({ price_num: 25, price_den: 100 }, 8), '0.25')
})

test('an address decodes to the script it pays, and a wrong one to nothing', () => {
  const spk = '5120' + 'ab'.repeat(32)
  const addr = addressOf(spk, 'tb')
  assert.equal(scriptForAddress(addr, 'tb'), spk)
  assert.equal(scriptForAddress(addr, 'bc'), null, 'the wrong chain is not an address')
  assert.equal(scriptForAddress(addr.slice(0, -1) + 'q', 'tb'), null, 'a bad checksum is not')
  const v0 = '0014' + 'cd'.repeat(20)
  assert.equal(scriptForAddress(addressOf(v0, 'tb'), 'tb'), v0)
  assert.equal(scriptForAddress('not an address', 'tb'), null)
  assert.equal(scriptForAddress('', 'tb'), null)
})

test('an amount above 2**53 survives the wire as a string', () => {
  // levod sends atom counts as decimal strings for exactly this reason: a
  // supply of a hundred million units at eight places is more atoms than a
  // JavaScript number can hold, and the lock command printed from it would
  // ask an issuer to send a different amount than the terms name.
  const wire = JSON.parse('{"total_atoms": "9007199254740993"}')
  assert.equal(big(wire.total_atoms), 9007199254740993n)
  assert.equal(plain(wire.total_atoms, 8), '90071992.54740993')
  // ...and the same number sent as a JSON number does not.
  const asNumber = JSON.parse('{"total_atoms": 9007199254740993}')
  assert.notEqual(big(asNumber.total_atoms), 9007199254740993n)
})

test('a tier card quotes the cap in the deployment’s own units', () => {
  const tier = { cap_atoms: '1000000', may_list: false }   // 10,000 units at 2 places
  assert.match(tierSays(tier, 'USDX', 2), /10,000 USDX/)
  assert.match(tierSays(tier, 'USDX', 8), /0.01 USDX/)
})

// A close is the same moment everywhere.
//
// Every label the site prints for a time passes timeZone: 'UTC' and says so in
// the text. The reason is not tidiness: a sale closes at one moment for
// everyone, the covenant's locktime is that moment, and a reader in Lugano
// comparing what the page says with what `levo verify` prints has to see the
// same thing. Dropping the option would still read correctly on a machine set
// to UTC, which is every machine this is developed and tested on -- so the
// check has to be made somewhere else.
test('the labels do not move with the reader\'s timezone', async () => {
  const { execFileSync } = await import('node:child_process')
  const script = `
    import { closeLabel, closeIn, timeLabel } from './src/lib/format.js'
    process.stdout.write(JSON.stringify([
      closeLabel(1792307521),
      timeLabel(1792307521),
      closeIn(1792307521, null, 1792307521 - 86400),
    ]))`
  const under = (tz) => execFileSync(process.execPath, ['--input-type=module', '-e', script],
    { env: { ...process.env, TZ: tz }, encoding: 'utf8' })

  const utc = under('UTC')
  assert.equal(JSON.parse(utc)[0], 'Oct 18 2026, 07:12 UTC', 'the label reads as it always has')
  for (const tz of ['America/Los_Angeles', 'Asia/Kathmandu', 'Pacific/Chatham',
                    'Australia/Lord_Howe', 'Europe/Zurich']) {
    // Kathmandu and Chatham are offset by three quarters of an hour, so a label
    // built in local time would differ in its minutes as well as its hour.
    assert.equal(under(tz), utc, 'the same in ' + tz)
  }
})

test('a vesting sale pays into the wallet only while its date is more than three hours ahead', () => {
  const now = 1_800_000_000_000
  const terms = (v) => ({ lightning: { vest_locktime: v } })
  assert.equal(vestsAhead(terms(0), now), false)
  assert.equal(vestsAhead({}, now), false)
  assert.equal(vestsAhead(terms(now / 1000 + 4 * 3600), now), true)
  assert.equal(vestsAhead(terms(now / 1000 + 2 * 3600), now), false)
})
