// Atoms are the only amount the chain understands, so they are what Levo sends
// and receives. These helpers exist to display them, never to compute with
// them: every arithmetic decision belongs to the backend and the covenant.
//
// Amounts are carried as BigInt or as decimal strings. A JavaScript number
// cannot hold an atom count above 2**53, and a sale can be larger than that.

export function big(v) {
  if (typeof v === 'bigint') return v
  if (v === null || v === undefined || v === '') return 0n
  if (typeof v === 'number') return BigInt(Math.round(v))
  const s = String(v).trim()
  return /^-?\d+$/.test(s) ? BigInt(s) : 0n
}

// Is this atom count more than nothing?
//
// The reason this is a function rather than `x > 0` at each site: an atom count
// arrives as a decimal STRING, and the string "0" is truthy in JavaScript. A
// plain `atoms ? a : b` therefore takes the wrong branch on exactly the value
// it was written to catch, which is how a tier that cannot buy came to be
// described as buying "up to 0". Every decision about an amount goes through
// here, so the string never gets a vote.
export function positive(v) {
  return big(v) > 0n
}

// Exact formatting of an atom count in the asset's own units, thousands
// grouped, trailing zeros dropped, at most `maxFrac` decimals shown.
export function amount(atoms, decimals = 8, maxFrac = 8) {
  const n = big(atoms)
  const neg = n < 0n
  const abs = neg ? -n : n
  const base = 10n ** BigInt(decimals)
  const whole = abs / base
  let frac = (abs % base).toString().padStart(decimals, '0')
  frac = frac.slice(0, Math.min(decimals, maxFrac)).replace(/0+$/, '')
  const wholeText = whole.toLocaleString('en-US')
  return (neg ? '-' : '') + wholeText + (frac ? '.' + frac : '')
}

// Large stake figures read better abbreviated, but never on a page where the
// exact number is the point -- pass exact there.
export function compact(atoms, decimals = 8) {
  const n = Number(big(atoms)) / Math.pow(10, decimals)
  if (n >= 1000000) return (n / 1000000).toLocaleString('en-US', { maximumFractionDigits: 2 }) + 'M'
  if (n >= 1000) return (n / 1000).toLocaleString('en-US', { maximumFractionDigits: 1 }) + 'k'
  return n.toLocaleString('en-US', { maximumFractionDigits: 2 })
}

// The same amount with no thousands separators: what goes into a command, a
// form field or anything else that will be read by a machine. `amount` groups
// digits for a human eye, and a grouped number in a shell command is a command
// that does not run.
export function plain(atoms, decimals = 8) {
  return amount(atoms, decimals, decimals).replace(/,/g, '')
}

// A decimal string typed by a person, to atoms. null when it is not a number
// or carries more decimals than the asset has.
export function toAtoms(text, decimals = 8) {
  let s = String(text ?? '').trim()
  // A comma groups thousands and means nothing else: '1,000.5' reads, '10,5'
  // does not, since in half the world that is ten and a half, and reading it
  // as a hundred and five would buy ten times what was meant.
  if (s.includes(',')) {
    if (!/^[0-9]{1,3}(,[0-9]{3})+(\.[0-9]*)?$/.test(s)) return null
    s = s.replace(/,/g, '')
  }
  if (!s) return null
  if (!/^\d*\.?\d*$/.test(s) || s === '.') return null
  const [whole, frac = ''] = s.split('.')
  if (frac.length > decimals) return null
  return BigInt(whole || '0') * (10n ** BigInt(decimals)) +
         BigInt((frac + '0'.repeat(decimals)).slice(0, decimals) || '0')
}

// What goes over the wire: a decimal string, which levod reads exactly.
export function atomsArg(v) {
  return big(v).toString()
}

export function shortHex(h, head = 8, tail = 6) {
  if (!h) return ''
  const s = String(h)
  return s.length <= head + tail + 1 ? s : s.slice(0, head) + '…' + s.slice(-tail)
}

// Payment-asset units per whole token. The covenant prices in atoms per atom;
// this scales by the token's decimals for display only.
export function pricePerToken(terms, tokenDecimals = 8, paymentDecimals = 8) {
  if (!terms) return 0
  return (Number(terms.price_num) / Number(terms.price_den)) *
         Math.pow(10, tokenDecimals) / Math.pow(10, paymentDecimals)
}

// A price is an amount OF THE PAYMENT ASSET, so it is scaled by that asset's
// precision. Leaving it at eight put every price on the board out by a factor
// of a million on a two-place asset.
export function priceLabel(terms, tokenDecimals = 8, paymentDecimals = 8) {
  const p = pricePerToken(terms, tokenDecimals, paymentDecimals)
  return p.toLocaleString('en-US', { maximumFractionDigits: Math.max(2, paymentDecimals) })
}

// A close is a block height below 500,000,000 and a unix time above it, the
// same rule the chain applies. Times are shown in UTC, which is the zone the
// issuer chose it in.
export function isHeightClose(locktime) {
  return Number(locktime) < 500000000
}

export function closeLabel(locktime) {
  if (!locktime) return 'not set'
  if (isHeightClose(locktime)) return 'block ' + Number(locktime).toLocaleString('en-US')
  // A close is a moment, not a day: a sale closing at 00:30 and one closing at
  // 23:30 are a day apart and would otherwise read the same.
  return new Date(Number(locktime) * 1000).toLocaleString('en-US', {
    year: 'numeric', month: 'short', day: 'numeric',
    hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'UTC',
  }).replace(',', '') + ' UTC'
}

// How far away the close is: "in 46 days", "in about 1,400 blocks (a day)".
export function closeIn(locktime, height, now = Date.now() / 1000) {
  if (!locktime) return ''
  if (isHeightClose(locktime)) {
    if (height === null || height === undefined) return ''
    const blocks = Number(locktime) - Number(height)
    if (blocks <= 0) return 'closed'
    return 'in about ' + blocks.toLocaleString('en-US') +
      (blocks === 1 ? ' block (' : ' blocks (') + duration(blocks * 60) + ')'
  }
  const secs = Number(locktime) - now
  if (secs <= 0) return 'closed'
  return 'in ' + duration(secs)
}

// One of something is never "1 minutes". The countdown on a sale page is read
// most often in its last hour, which is exactly when the numbers are small.
function plural(n, word) {
  return n + ' ' + word + (n === 1 ? '' : 's')
}

export function duration(seconds) {
  const s = Math.max(0, Math.floor(seconds))
  if (s < 3600) return plural(Math.max(1, Math.round(s / 60)), 'minute')
  if (s < 86400) return plural(Math.round(s / 3600), 'hour')
  return plural(Math.round(s / 86400), 'day')
}

export function capitalise(s) {
  const t = prose(s)
  return t.charAt(0).toUpperCase() + t.slice(1)
}

// levod writes its sentences in ASCII, so its dashes arrive as two hyphens.
// The site sets an em dash, and a sentence from the server sits next to one
// the page wrote. This is the one place the two meet.
export function prose(s) {
  return String(s || '').replace(/ -- /g, ' \u2014 ')
}

// When a vesting sale's tokens vest, in words: "1 March 2027", or "block
// 210,000" for a height. A vest is a day a buyer plans around, so it reads as
// a date, in UTC like every time on the site.
export function vestLabel(locktime) {
  if (!locktime) return ''
  if (isHeightClose(locktime)) return 'block ' + Number(locktime).toLocaleString('en-US')
  return new Date(Number(locktime) * 1000).toLocaleDateString('en-GB', {
    year: 'numeric', month: 'long', day: 'numeric', timeZone: 'UTC',
  })
}

export function timeLabel(unix) {
  return new Date(Number(unix) * 1000).toLocaleString('en-US', {
    year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC',
  }) + ' UTC'
}

// The scriptPubKey a sale's treasury credit pays: taproot, or the version-0
// output most wallets hand out. The version is part of the terms, because it
// is part of what the covenant was compiled from.
export function treasurySpk(terms) {
  if (!terms || !terms.treasury_prog) return ''
  const prog = terms.treasury_prog
  if (Number(terms.treasury_ver ?? 1) === 1) return '5120' + prog
  // A version-0 program is 20 bytes for a key hash and 32 for a script hash,
  // and the push length in front of it says which.
  return '00' + (prog.length / 2).toString(16).padStart(2, '0') + prog
}

// Canonical keyless StakerFeeDrip witness-v1 output.
export const STAKER_FEE_DRIP_PROGRAM_HEX = '583c3a46f329e53f91c25e80802b3c5a6a6754599c24e52ba1c989039c9c8c4c'
export const STAKER_FEE_DRIP_SPK_HEX = '5120' + STAKER_FEE_DRIP_PROGRAM_HEX
export const DEFAULT_STAKER_FEE_DRIP_BPS = 400

// The scriptPubKey a fee-split sale's platform fee output pays, or '' when
// fee split is disabled.
export function feeSpk(terms) {
  if (!terms || !(Number(terms.fee_bps) > 0) || !terms.fee_prog) return ''
  const prog = terms.fee_prog
  if (Number(terms.fee_ver ?? 1) === 1) return '5120' + prog
  return '00' + (prog.length / 2).toString(16).padStart(2, '0') + prog
}

// Whether a sale's committed fee output (or a raw scriptPubKey) targets the
// canonical keyless StakerFeeDrip witness-v1 covenant.
export function isStakerFeeDrip(termsOrSpk) {
  if (!termsOrSpk) return false
  if (typeof termsOrSpk === 'string') {
    return termsOrSpk.toLowerCase() === STAKER_FEE_DRIP_SPK_HEX
  }
  return feeSpk(termsOrSpk).toLowerCase() === STAKER_FEE_DRIP_SPK_HEX
}

// Split a payment amount into treasury and platform fee shares using the same
// floor rounding the covenant script enforces: fee = floor(total * bps / 10000).
export function splitPayment(paymentAtoms, terms) {
  const total = big(paymentAtoms)
  const bps = BigInt(Number((terms && terms.fee_bps) || 0))
  if (bps <= 0n || !(terms && terms.fee_prog)) return { treasury: total, fee: 0n }
  const fee = (total * bps) / 10000n
  return { treasury: total - fee, fee }
}

export function bpsPercent(bps) {
  const n = Number(bps || 0)
  if (!n) return '0%'
  return (n / 100).toLocaleString('en-US', { maximumFractionDigits: 2 }) + '%'
}

// What a tier lets you do, from the tier itself. An operator's blurb is
// flavour on top; the figures and the units come from the deployment, so a
// card can never quote a ticker the chain does not use.
export function tierSays(tier, paymentLabel, paymentDecimals = 8) {
  if (!tier) return ''
  const cap = big(tier.cap_atoms)
  const lines = cap > 0n
    ? ['Up to ' + amount(cap, paymentDecimals) + ' ' + paymentLabel + ' in any one sale.']
    : ['This tier cannot buy.']
  if (tier.may_list) lines.push('May list a project.')
  return lines.join(' ')
}

// Whether a Lightning sale's vesting date is still ahead by more than the
// receiver's margin (three hours): its lots are then paid into the wallet the
// buyer signed in with, where they cannot move before that date, rather than
// to an address.
export function vestsAhead(terms, now = Date.now()) {
  const v = Number(((terms && terms.lightning) || {}).vest_locktime || 0)
  return v > 0 && v * 1000 > now + 3 * 3600 * 1000
}
