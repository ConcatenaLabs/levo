// Pre-signing verification of both fee-free (stride-2) and fee-split (stride-4)
// buy transactions built by levod, reading the raw Elements bytes directly.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { buyDisagreements } from '../src/lib/buycheck.js'
import { outputsOf } from '../src/lib/eltx.js'
import { addressOf } from '../src/lib/bech32.js'
import { STAKER_FEE_DRIP_PROGRAM_HEX, STAKER_FEE_DRIP_SPK_HEX } from '../src/lib/format.js'

const plainFix = JSON.parse(readFileSync('test/fixtures/buy.json', 'utf8'))
const splitFix = JSON.parse(readFileSync('test/fixtures/buy_fee_split.json', 'utf8'))

function replaceOnce(hex, needle, replacement) {
  const at = hex.indexOf(needle)
  assert.ok(at >= 0, 'needle present in tx hex: ' + needle)
  return hex.slice(0, at) + replacement + hex.slice(at + needle.length)
}

test('buyDisagreements accepts an honest fee-free buy and catches tampering', () => {
  const sale = {
    script_pubkey: plainFix.sale_script_pubkey,
    terms: {
      token_asset: plainFix.token_asset,
      payment_asset: plainFix.payment_asset,
      treasury_prog: plainFix.treasury_script_pubkey.slice(4),
      treasury_ver: 1,
    },
  }
  const plan = {
    token_atoms: '10000000000',
    payment_atoms: '2500000000',
    remainder_atoms: '90000000000',
  }
  const tokenAddr = addressOf(plainFix.outputs[2].script_pubkey, 'tb')
  const changeAddr = addressOf(plainFix.outputs[3].script_pubkey, 'tb')
  const funding = { token_addr: tokenAddr, change_addr: changeAddr }
  const project = { ticker: 'TKN', decimals: 8 }

  assert.deepEqual(
    buyDisagreements({ unsigned_tx_hex: plainFix.hex }, plan, sale, project, funding, 'tb'),
    [],
  )

  // Tamper treasury recipient in raw tx hex.
  const wrongTreasury = replaceOnce(
    plainFix.hex,
    plainFix.treasury_script_pubkey.slice(4),
    'ee'.repeat(32),
  )
  const errs = buyDisagreements({ unsigned_tx_hex: wrongTreasury }, plan, sale, project, funding, 'tb')
  assert.ok(errs.some((m) => /treasury/.test(m)), 'catches wrong treasury: ' + errs)

  // Tamper change output recipient to an unknown address.
  const wrongChange = replaceOnce(
    plainFix.hex,
    'dd'.repeat(20),
    '99'.repeat(20),
  )
  const strayErrs = buyDisagreements({ unsigned_tx_hex: wrongChange }, plan, sale, project, funding, 'tb')
  assert.ok(strayErrs.some((m) => /did not name/.test(m)), 'catches stray recipient: ' + strayErrs)
})

test('buyDisagreements accepts honest fee-split partial, full, and zero-fee buys', () => {
  const project = { ticker: 'GLD', decimals: 8 }
  for (const key of ['partial', 'full', 'zero_fee']) {
    const c = splitFix[key]
    const outs = outputsOf(c.hex)
    assert.equal(outs.length, c.outputs.length, key + ' output count')
    const sale = { script_pubkey: c.sale_script_pubkey, terms: c.terms }
    const funding = { token_addr: c.token_addr, change_addr: c.change_addr }
    const errs = buyDisagreements({ unsigned_tx_hex: c.hex }, c.plan, sale, project, funding, 'tb')
    assert.deepEqual(errs, [], key + ' honest fee-split buy must pass cleanly')
  }
})

test('buyDisagreements rejects tampered fee-split buys', () => {
  const c = splitFix.partial
  const sale = { script_pubkey: c.sale_script_pubkey, terms: c.terms }
  const funding = { token_addr: c.token_addr, change_addr: c.change_addr }
  const project = { ticker: 'GLD', decimals: 8 }

  // 1. Wrong fee collector script at output 3.
  const badFeeAddr = replaceOnce(c.hex, c.terms.fee_prog, 'fe'.repeat(32))
  const e1 = buyDisagreements({ unsigned_tx_hex: badFeeAddr }, c.plan, sale, project, funding, 'tb')
  assert.ok(e1.some((m) => /platform fee collector/.test(m)), 'rejects wrong fee collector: ' + e1)

  // 2. Wrong treasury amount (e.g. quote says different total payment so both treasury and fee disagree).
  const badPlan = { ...c.plan, payment_atoms: String(BigInt(c.plan.payment_atoms) + 10000n) }
  const e2 = buyDisagreements({ unsigned_tx_hex: c.hex }, badPlan, sale, project, funding, 'tb')
  assert.ok(e2.some((m) => /treasury/.test(m)), 'rejects wrong treasury amount: ' + e2)
  assert.ok(e2.some((m) => /platform fee amount/.test(m)), 'rejects wrong fee amount: ' + e2)

  // 3. Buyer's tokens diverted at output 0.
  const badTokens = replaceOnce(c.hex, 'cc'.repeat(20), '88'.repeat(20))
  const e3 = buyDisagreements({ unsigned_tx_hex: badTokens }, c.plan, sale, project, funding, 'tb')
  assert.ok(e3.some((m) => /tokens it sends you/.test(m)), 'rejects diverted tokens: ' + e3)

  // 4. Remainder diverted at output 2.
  const badRem = replaceOnce(c.hex, c.sale_script_pubkey.slice(4), '77'.repeat(32))
  const e4 = buyDisagreements({ unsigned_tx_hex: badRem }, c.plan, sale, project, funding, 'tb')
  assert.ok(e4.some((m) => /unsold remainder/.test(m)), 'rejects diverted remainder: ' + e4)

  // 5. Stray change recipient at output 4.
  const badChange = replaceOnce(c.hex, 'dd'.repeat(20), '66'.repeat(20))
  const e5 = buyDisagreements({ unsigned_tx_hex: badChange }, c.plan, sale, project, funding, 'tb')
  assert.ok(e5.some((m) => /did not name/.test(m)), 'rejects stray change recipient: ' + e5)

  // 6. Full buy rejected if fee collector script is swapped.
  const f = splitFix.full
  const fSale = { script_pubkey: f.sale_script_pubkey, terms: f.terms }
  const fFunding = { token_addr: f.token_addr, change_addr: f.change_addr }
  const badFullFee = replaceOnce(f.hex, f.terms.fee_prog, 'ef'.repeat(32))
  const e6 = buyDisagreements({ unsigned_tx_hex: badFullFee }, f.plan, fSale, project, fFunding, 'tb')
  assert.ok(e6.some((m) => /platform fee collector/.test(m)), 'rejects wrong fee collector on full buy: ' + e6)
})

test('buyDisagreements validates StakerFeeDrip destination and rejects 1-atom underpayment or wrong script', () => {
  const c = splitFix.partial
  const dripTerms = { ...c.terms, fee_bps: 400, fee_prog: STAKER_FEE_DRIP_PROGRAM_HEX, fee_ver: 1 }
  const dripHex = replaceOnce(c.hex, c.terms.fee_prog, STAKER_FEE_DRIP_PROGRAM_HEX)
  const outs = outputsOf(dripHex)
  assert.equal(outs[3].script, STAKER_FEE_DRIP_SPK_HEX)

  const sale = { script_pubkey: c.sale_script_pubkey, terms: dripTerms }
  const funding = { token_addr: c.token_addr, change_addr: c.change_addr }
  const project = { ticker: 'GLD', decimals: 8 }

  // Honest 400 bps StakerFeeDrip buy passes cleanly.
  assert.deepEqual(buyDisagreements({ unsigned_tx_hex: dripHex }, c.plan, sale, project, funding, 'tb'), [])

  // Wrong fee script on a StakerFeeDrip sale is refused and names StakerFeeDrip.
  const wrongFeeScript = replaceOnce(dripHex, STAKER_FEE_DRIP_PROGRAM_HEX, 'fe'.repeat(32))
  const eScript = buyDisagreements({ unsigned_tx_hex: wrongFeeScript }, c.plan, sale, project, funding, 'tb')
  assert.ok(eScript.some((m) => /StakerFeeDrip/.test(m) && /platform fee collector/.test(m)),
            'names StakerFeeDrip on fee script mismatch: ' + eScript)

  // 1-atom fee underpayment in raw Elements explicit value (0x01 + 8-byte big-endian feeAtoms -> feeAtoms - 1n).
  const feeAtoms = outs[3].atoms
  const wantFeeHex = '01' + feeAtoms.toString(16).padStart(16, '0')
  const shortFeeHex = '01' + (feeAtoms - 1n).toString(16).padStart(16, '0')
  const underpaidHex = replaceOnce(dripHex, wantFeeHex, shortFeeHex)
  const eUnder = buyDisagreements({ unsigned_tx_hex: underpaidHex }, c.plan, sale, project, funding, 'tb')
  assert.ok(eUnder.some((m) => /platform fee amount/.test(m)),
            'rejects 1-atom StakerFeeDrip underpayment: ' + eUnder)
})
