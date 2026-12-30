// Independent verification of an unsigned buy transaction before signing.
//
// Everything here decodes the raw transaction bytes and checks the covenant's
// own output map against the published sale terms and the buyer's quote, never
// trusting levod's JSON description of the outputs it built.
//
// Two layouts exist:
//   - Fee-free / capped (fee_bps == 0, stride 2):
//       output 2k:     treasury credit for full payment_atoms
//       output 2k+1:   unsold remainder (if partial), or non-token output
//       output >=2k+2: buyer's tokens, change, network fee
//   - Fee-split (fee_bps > 0, stride 4):
//       output 4k+0:   buyer's tokens (unchecked slot)
//       output 4k+1:   treasury credit for payment_atoms - fee_atoms
//       output 4k+2:   unsold remainder (if partial), or non-token output
//       output 4k+3:   platform fee credit (when the fee is positive)
//       output >=4k+4: buyer's tokens (if not at 4k+0), change, network fee

import { outputsOf } from './eltx.js'
import { scriptForAddress } from './bech32.js'
import { amount, big, feeSpk, isStakerFeeDrip, splitPayment, treasurySpk } from './format.js'

export function buyDisagreements(built, plan, sale, project, funding, hrp) {
  const out = []
  const d = project.decimals ?? 8
  const terms = sale.terms
  const treasury = treasurySpk(terms)
  const feeTarget = feeSpk(terms)
  const hasFee = Number(terms.fee_bps || 0) > 0 && !!feeTarget
  const k = Number((plan && plan.covenant && plan.covenant.input_index) ?? 0)
  const { treasury: wantTreasury, fee: wantFee } = splitPayment(plan.payment_atoms, terms)

  let outputs
  try {
    outputs = outputsOf(built.unsigned_tx_hex).map((o) => ({
      index: o.index, asset: o.asset, atoms: o.atoms,
      script_pubkey: o.script, isFee: o.isFee,
    }))
  } catch (e) {
    return ['this transaction cannot be read: ' + (e.message || e) +
            '. Do not sign it.']
  }

  const treasuryIdx = hasFee ? 4 * k + 1 : 2 * k
  const remainderIdx = hasFee ? 4 * k + 2 : 2 * k + 1
  const feeIdx = hasFee ? 4 * k + 3 : -1

  const pay = outputs[treasuryIdx]
  if (!pay || pay.script_pubkey !== treasury) {
    out.push('output ' + treasuryIdx + ' does not pay the treasury named in the terms')
  } else if (pay.asset !== terms.payment_asset) {
    out.push('the treasury would be paid in an asset that is not the sale\'s')
  } else if (pay.atoms !== wantTreasury) {
    out.push('the treasury would be paid an amount the quote did not say')
  }

  // The remainder, when there is one, has to go back to the same address: that
  // is what keeps the sale a sale rather than a one-time sweep. On a full buy
  // the remainder slot must not carry the sale token.
  const wantRemainder = big(plan.remainder_atoms)
  if (wantRemainder > 0n) {
    const rest = outputs[remainderIdx]
    if (!rest || rest.script_pubkey !== sale.script_pubkey) {
      out.push('the unsold remainder would not go back to the sale address')
    } else if (rest.asset !== terms.token_asset || rest.atoms !== wantRemainder) {
      out.push('the remainder left at the sale address is not what was priced')
    }
  } else {
    const slot = outputs[remainderIdx]
    if (slot && slot.asset === terms.token_asset) {
      out.push('output ' + remainderIdx + ' carries the sale token on a full buy, which the covenant would read as an unsold remainder')
    }
  }

  // Platform commission output at 4k+3 when fee split is active and fee > 0.
  if (hasFee && wantFee > 0n) {
    const feeOut = outputs[feeIdx]
    if (!feeOut || feeOut.script_pubkey !== feeTarget) {
      const collector = isStakerFeeDrip(feeTarget)
        ? 'committed StakerFeeDrip platform fee collector'
        : 'committed platform fee collector'
      out.push('output ' + feeIdx + ' does not pay the ' + collector)
    } else if (feeOut.asset !== terms.payment_asset) {
      out.push('the platform fee would be paid in an asset that is not the sale\'s')
    } else if (feeOut.atoms !== wantFee) {
      out.push('the platform fee amount does not match the sale\'s committed rate')
    }
  }

  const wanted = (funding && funding.token_addr && funding.token_addr.trim())
    ? scriptForAddress(funding.token_addr.trim(), hrp || 'tb')
    : null
  const changeWanted = (funding && funding.change_addr && funding.change_addr.trim())
    ? scriptForAddress(funding.change_addr.trim(), hrp || 'tb')
    : wanted

  const isBuyerTokenSlot = (idx) => (hasFee
    ? (idx === 4 * k || idx >= 4 * k + 4)
    : idx >= 2 * k + 2)

  const mine = outputs
    .filter((x) => x.asset === terms.token_asset && isBuyerTokenSlot(x.index) &&
                   (!wanted || x.script_pubkey === wanted))
    .reduce((n, x) => n + x.atoms, 0n)
  if (mine !== big(plan.token_atoms)) {
    out.push('the tokens it sends you are not the ' + amount(plan.token_atoms, d) + ' ' +
             project.ticker + ' that was priced' +
             (wanted ? ', at the address you gave' : ''))
  }

  if (wanted) {
    const checked = new Set([treasuryIdx])
    if (wantRemainder > 0n) checked.add(remainderIdx)
    if (hasFee && wantFee > 0n) checked.add(feeIdx)
    const allowed = new Set([wanted, sale.script_pubkey, treasury])
    if (changeWanted) allowed.add(changeWanted)
    const stray = outputs.filter((x) => !checked.has(x.index) && !x.isFee &&
                                        !allowed.has(x.script_pubkey))
    if (stray.length) {
      out.push('this transaction pays ' + stray.length + ' output(s) to an address you did not name')
    }
  }

  return out
}
