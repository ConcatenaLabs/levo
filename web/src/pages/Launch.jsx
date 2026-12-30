import { useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api } from '../lib/api'
import { useStore } from '../lib/store'
import { amount, atomsArg, bpsPercent, capitalise, isStakerFeeDrip, toAtoms } from '../lib/format'
import { scriptForAddress } from '../lib/bech32'
import { Notice, usePageTitle } from '../components/ui'
import SignIn from '../components/SignIn'
import Beam from '../components/Beam'

// Listing is a two-step commitment, and the split is deliberate. Step one fixes
// the terms and derives an address from them. Step two is the project sending
// its tokens there, which happens on the sale's own page so it survives a
// reload. Between the two nothing is investable, because a sale nobody has
// funded is a promise rather than an offer.

// Fourteen fields, some of them 64-character ids copied from elsewhere. Losing
// them to a reload or a stray click is the difference between listing today and
// listing tomorrow. Nothing here is secret: it is all about to be published.
const DRAFT_KEY = 'levo.launch'

function readDraft() {
  try {
    const raw = sessionStorage.getItem(DRAFT_KEY)
    return raw ? JSON.parse(raw) : null
  } catch { return null }
}

function writeDraft(value) {
  try { sessionStorage.setItem(DRAFT_KEY, JSON.stringify(value)) } catch { /* private mode */ }
}

function clearDraft() {
  try { sessionStorage.removeItem(DRAFT_KEY) } catch { /* private mode */ }
}

export default function Launch() {
  usePageTitle('Launch a project')
  const navigate = useNavigate()
  const { signedIn, standing, tiers, mayList, loading, payment, stake, config } = useStore()
  const [form, setForm] = useState(() => ({
    slug: '', name: '', ticker: '', summary: '', description: '', website: '',
    token_asset: '', decimals: '8', issuance_txid: '', treasury_address: '', reclaim_xonly: '',
    total: '', price: '', min_lot: '', close: '', settles_in: '',
    ...(readDraft() || {}),
  }))
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)
  const [invalid, setInvalid] = useState({})
  useEffect(() => { writeDraft(form) }, [form])

  const set = (k) => (e) => setForm({ ...form, [k]: e.target.value })

  async function submit(e) {
    e.preventDefault()
    if (busy) return
    setError(null); setInvalid({}); setBusy(true)
    try {
      // An empty field is not zero decimals. Reading it as one would list the
      // token at 1 atom per unit and quote every amount 100,000,000 times off.
      const typed = String(form.decimals ?? '').trim()
      const decimals = Number(typed)
      if (!/^\d+$/.test(typed) || !Number.isInteger(decimals) || decimals < 0 || decimals > 8) {
        throw bad('decimals', 'Decimals is a whole number from 0 to 8. It is how many places the token divides into, and it is fixed the moment this listing is made: every amount below is read through it.')
      }
      const total = toAtoms(form.total, decimals)
      const minLot = toAtoms(form.min_lot, decimals)
      // The sale settles in the asset the project chooses; the deployment's
      // own is the suggestion. Another asset is read at eight places, every
      // asset's precision unless its issuer registered another.
      const settles = (form.settles_in || '').trim().toLowerCase() || payment.asset
      const own = settles === payment.asset
      const payDecimals = own ? payment.decimals : 8
      const payLabel = own ? payment.label : 'the asset it settles in'
      const priceAtoms = toAtoms(form.price, payDecimals)
      // Two different mistakes, two different sentences: a value that could not
      // be read (1e5, a stray letter) and one that read as nothing.
      const amountOr = (field, what, places, atoms, raw) => {
        if (atoms === null || atoms === undefined) {
          const typed = String(raw ?? '').trim()
          if (!typed) throw bad(field, what + ' is needed.')
          throw bad(field, what + ' must be a plain number with at most ' + places + ' decimals; ' +
                    JSON.stringify(typed) + ' could not be read as one.')
        }
        if (atoms <= 0n) throw bad(field, what + ' must be more than zero.')
      }
      amountOr('total', 'The amount for sale', decimals, total, form.total)
      amountOr('min', 'The minimum purchase', decimals, minLot, form.min_lot)
      amountOr('price', 'The price per token, in ' + payLabel + ',', payDecimals, priceAtoms, form.price)
      if (!form.close) throw bad('close', 'Pick a close date.')
      const close = Math.floor(new Date(form.close + 'T23:59:59Z').getTime() / 1000)
      if (!close || Number.isNaN(close)) throw bad('close', 'Pick a close date.')

      // The covenant prices in payment atoms per token ATOM. A price typed per
      // whole token is that divided by 10^decimals, kept as an exact fraction
      // so the covenant's ceiling arithmetic matches what is shown here.
      const terms = {
        token_asset: form.token_asset.trim().toLowerCase(),
        payment_asset: settles,
        price_num: atomsArg(priceAtoms),
        price_den: atomsArg(10n ** BigInt(decimals)),
        treasury_address: form.treasury_address.trim(),
        min_lot: atomsArg(minLot),
        close_locktime: close,
        reclaim_xonly: form.reclaim_xonly.trim().toLowerCase(),
        total_atoms: atomsArg(total),
      }
      const links = {}
      if (form.website.trim()) links.Website = form.website.trim()
      const project = {
        slug: form.slug.trim().toLowerCase(), name: form.name.trim(),
        ticker: form.ticker.trim().toUpperCase(), summary: form.summary.trim(),
        description: form.description.trim(), links, decimals,
        issuance_txid: form.issuance_txid.trim() || undefined,
      }
      const r = await api.createProject(project, terms)
      clearDraft()
      navigate('/p/' + r.project.slug)
    } catch (err) {
      setError(capitalise(err.message))
      // Twelve fields: an error that does not say which one leaves the reader
      // tabbing backwards through the form to find it.
      const field = err.field || fieldOf(err.message)
      if (field) {
        setInvalid({ [field]: true })
        const el = document.getElementById(FIELD_INPUT[field] || field)
        if (el) { el.focus(); el.scrollIntoView({ block: 'center' }) }
      }
    } finally { setBusy(false) }
  }

  if (loading) return <div className="wrap section"><h1 className="h2">Launch a project</h1><p className="dim">Loading your account…</p></div>

  if (!signedIn) {
    return (
      <div className="wrap section" style={{ maxWidth: 640 }}>
        <div className="section-head">
          <h1 className="h2">Launch a project</h1>
          <p>
            Listing a sale needs staked Sequence: the more you have committed to
            the chain, the more Levo lets you do here. Sign in with your wallet
            and the next screen says exactly where you stand and what is missing.
          </p>
        </div>
        <div className="card"><SignIn /></div>
      </div>
    )
  }

  if (!mayList) {
    const listing = tiers && tiers.tiers.find((t) => t.may_list)
    return (
      <div className="wrap section">
        <div className="section-head">
          <h1 className="h2">Listing needs the {listing ? listing.name : 'top'} tier</h1>
          <p>
            Running a sale asks other people to commit money to you, so Levo
            asks you to commit stake first. You are in the {standing.tier.name} tier
            {listing ? '; listing opens at ' + amount(listing.min_stake_atoms, stake.decimals) + ' ' + stake.label + ' staked.' : '.'}
          </p>
        </div>
        {tiers && <Beam tiers={tiers.tiers} stakeAtoms={standing.stake_atoms}
                        paymentLabel={payment.label} stakeLabel={stake.label}
                        paymentDecimals={payment.decimals} stakeDecimals={stake.decimals} />}
        <Link className="btn" style={{ marginTop: '2rem' }} to="/account">Link more stake</Link>
      </div>
    )
  }

  return (
    <div className="wrap section" style={{ maxWidth: 760 }}>
      <p className="eyebrow">Step 1 of 2</p>
      <h1 className="h2">Set the terms</h1>
      <p style={{ maxWidth: '62ch' }}>
        Every field under "The sale" is compiled into the sale covenant and
        committed in its address. Once you lock the tokens none of it can change,
        so read it twice. The next step, locking the tokens, happens on the sale's
        own page.
      </p>
      <Notice style={{ marginTop: '1.5rem' }}>
        <strong>Before you start you need:</strong> an issued asset, registered if
        you want wallets to show its name; the whole allocation in a wallet you can send from; an
        address for the treasury, which is where buyers' payments land; and a
        reclaim key you can sign with outside a browser wallet.{' '}
        <span className="mono">levo keygen</span> makes one; keep its secret offline.
      </Notice>

      <form onSubmit={submit} style={{ marginTop: '2rem' }} noValidate>
        <h2 className="section-h" style={{ marginTop: 0 }}>The project</h2>
        <div className="grid-2">
          <div className="field">
            <label htmlFor="name">Name</label>
            <input id="name" value={form.name} onChange={set('name')} required maxLength={80} />
          </div>
          <div className="field">
            <label htmlFor="ticker">Ticker</label>
            <input id="ticker" value={form.ticker} onChange={set('ticker')} placeholder="HLX" required maxLength={12} />
          </div>
        </div>
        <div className="field">
          <label htmlFor="slug">Page name</label>
          <input id="slug" className="mono" value={form.slug} onChange={set('slug')}
                 placeholder="helios-grid" required aria-invalid={invalid.slug || undefined} />
          <div className="hint">Lowercase letters, digits and hyphens. The sale lives at /p/&lt;page name&gt;.</div>
        </div>
        <div className="field">
          <label htmlFor="summary">One line</label>
          <input id="summary" value={form.summary} onChange={set('summary')} maxLength={200} />
        </div>
        <div className="field">
          <label htmlFor="desc">What you are building</label>
          <textarea id="desc" value={form.description} onChange={set('description')} maxLength={8000} />
        </div>
        <div className="field">
          <label htmlFor="website">Website <span className="dim">(optional)</span></label>
          <input id="website" value={form.website} onChange={set('website')} placeholder="https://…" />
          <div className="hint">More links can be added on the sale&rsquo;s page after listing.</div>
        </div>

        <h2 className="section-h">The sale</h2>
        <div className="grid-2">
          <div className="field">
            <label htmlFor="asset">Token asset id</label>
            <input id="asset" className="mono" value={form.token_asset} onChange={set('token_asset')}
                   placeholder="64 hex characters" required aria-describedby="asset-hint"
                   aria-invalid={invalid.token_asset || undefined} />
            <div className="hint" id="asset-hint">
              Issue it with a contract naming the token and its ticker, and
              register that contract in the Sequentia registry, so wallets show
              a name instead of a hex id. The contract is committed at issuance
              and cannot be added later.
            </div>
          </div>
          <div className="field">
            <label htmlFor="issuance">Issuance transaction <span className="dim">(optional)</span></label>
            <input id="issuance" className="mono" value={form.issuance_txid}
                   onChange={set('issuance_txid')} aria-describedby="issuance-hint"
                   placeholder="64 hex characters" />
            <div className="hint" id="issuance-hint">
              Where the token was created. Levo publishes it as a link and does
              not check it, but a buyer wondering whether the supply can grow
              has nowhere else on the page to start. Leaving it out is saying
              nothing, which is what the page will show.
            </div>
          </div>
          <div className="field">
            <label htmlFor="decimals">Decimal places</label>
            <input id="decimals" className="mono" inputMode="numeric" value={form.decimals} onChange={set('decimals')}
                   required aria-invalid={invalid.decimals || undefined} />
            <div className="hint">How the token is shown, 0 to 8. Match the precision in its registry contract.</div>
          </div>
        </div>
        <div className="field">
          <label htmlFor="settles">Settles in</label>
          <input id="settles" className="mono" value={form.settles_in} onChange={set('settles_in')}
                 placeholder={payment.asset} spellCheck={false} />
          <div className="hint">
            The asset buyers pay in, by its id: any asset the network's fee table prices,
            {' '}{payment.label} unless you name another. Every amount on Levo reads in BTC
            whatever the sale settles in.
          </div>
        </div>
        <div className="grid-2">
          <div className="field">
            <label htmlFor="total">Tokens for sale</label>
            <input id="total" className="mono" inputMode="decimal" value={form.total} onChange={set('total')}
                   required aria-invalid={invalid.total || undefined} />
          </div>
          <div className="field">
            <label htmlFor="price">Price per token, in the asset it settles in</label>
            <input id="price" className="mono" inputMode="decimal" value={form.price} onChange={set('price')}
                   placeholder="0.25" required aria-invalid={invalid.price || undefined} />
          </div>
        </div>
        <div className="grid-2">
          <div className="field">
            <label htmlFor="min">Minimum purchase</label>
            <input id="min" className="mono" inputMode="decimal" value={form.min_lot} onChange={set('min_lot')}
                   required aria-invalid={invalid.min || undefined} />
            <div className="hint">
              The covenant refuses buys below this and refuses to leave less than
              this resting, which is what keeps the sale from being ground into dust.
            </div>
          </div>
          <div className="field">
            <label htmlFor="close">Reclaim opens</label>
            <input id="close" type="date" value={form.close} onChange={set('close')}
                   min={new Date(Date.now() + 86400000).toISOString().slice(0, 10)}
                   required aria-invalid={invalid.close || undefined} />
            <div className="hint">
              At the end of this day, UTC. From then on you can take back whatever did
              not sell. It does not stop selling: until you reclaim, the sale can still
              be filled.
            </div>
          </div>
        </div>
        <div className="field">
          <label htmlFor="treasury">Treasury address</label>
          <input id="treasury" className="mono" value={form.treasury_address} onChange={set('treasury_address')}
                 placeholder={config.hrp + '1p…'} required aria-invalid={invalid.treasury || undefined} />
          <div className="hint">
            Where buyers' {payment.label} is paid: any address your wallet gives you,
            <span className="mono"> {config.hrp}1q…</span> or <span className="mono">{config.hrp}1p…</span>.
            It is compiled into the covenant, so it is fixed from the moment you list.
            The covenant checks every payment lands here. Because this is your own key,
            you can always buy your own sale out at the published price.
          </div>
        </div>
        <div className="field">
          <label htmlFor="reclaim">Reclaim key</label>
          <input id="reclaim" className="mono" value={form.reclaim_xonly} onChange={set('reclaim_xonly')}
                 placeholder="32-byte x-only public key, hex" required aria-invalid={invalid.reclaim || undefined} />
          <div className="hint">
            The only key that can sweep unsold tokens after the close. Reclaiming
            signs a raw sighash, which browser wallets do not do, so use a key
            whose 32-byte secret you hold: <span className="mono">bin/levo keygen</span> prints
            a pair, and <span className="mono">bin/levo reclaim</span> signs with it on your machine.
          </div>
        </div>

        {config.fee && config.fee.bps > 0 && (() => {
          if (!config.fee.address) {
            // A configured commission whose collector levod has not resolved:
            // not a fee-free platform, and new listings are refused until it is.
            return (
              <Notice kind="bad" style={{ marginBottom: '1rem' }}>
                <strong>Platform commission: {bpsPercent(config.fee.bps)} ({config.fee.bps} bps), collector not resolved.</strong>{' '}
                {config.fee.error || 'This Levo cannot say where its commission goes yet.'}
              </Notice>
            )
          }
          const drip = isStakerFeeDrip(scriptForAddress(config.fee.address, config.hrp) || '')
          return (
            <Notice style={{ marginBottom: '1rem' }}>
              <strong>Platform commission: {bpsPercent(config.fee.bps)} ({config.fee.bps} bps){drip ? ' · StakerFeeDrip' : ''}.</strong>{' '}
              Every new direct sale on this Levo commits a {bpsPercent(config.fee.bps)} commission into
              its covenant, routing floor(payment × {config.fee.bps} / 10000) to{drip ? ' keyless StakerFeeDrip (' : ' '}
              <span className="mono">{config.fee.address}</span>{drip ? ')' : ''} and the rest to your treasury at consensus.
            </Notice>
          )
        })()}
        {error && <Notice kind="bad" style={{ marginBottom: '1rem' }}>{error}</Notice>}
        <button className="btn btn-primary" aria-disabled={busy}>
          {busy ? 'Deriving the sale address…' : 'Derive the sale address'}
        </button>
      </form>
    </div>
  )
}

// levod answers in sentences, not codes, and the sentences name their subject.
// This is the one place that reads them, and it fails quietly: a message it
// does not recognise simply leaves the error where it is.
const FIELD_WORDS = [
  ['slug', /page name/i],
  ['ticker', /ticker/i],
  ['token_asset', /token_asset|asset id/i],
  ['treasury', /treasury/i],
  ['reclaim', /reclaim key|reclaim_xonly/i],
  ['price', /price/i],
  ['min', /minimum purchase|minimum lot|min_lot/i],
  ['total', /total_atoms|for sale/i],
  ['close', /close/i],
  ['decimals', /decimals/i],
]

// Which input each of those names is, on this page.
const FIELD_INPUT = {
  slug: 'slug', ticker: 'ticker', token_asset: 'asset', treasury: 'treasury',
  reclaim: 'reclaim', price: 'price', min: 'min', total: 'total',
  close: 'close', decimals: 'decimals',
}

function fieldOf(message) {
  const text = String(message || '')
  for (const [field, pattern] of FIELD_WORDS) {
    if (pattern.test(text)) return field
  }
  return null
}

function bad(field, message) {
  const e = new Error(message)
  e.field = field
  return e
}
