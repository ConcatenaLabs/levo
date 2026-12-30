# The API

levod serves this under `/api/` from the same origin as the app, so a
deployment behind a reverse proxy needs one route for both. Everything is JSON.
Amounts are always **atoms** — the asset's smallest unit. Every field ending
in `_atoms`, plus `min_lot` and `total_atoms`, is a decimal string on the way
out, because an asset with a hundred million units at eight places has more
atoms than a JavaScript number can hold, and an amount rounded on the way into
a browser puts a figure in a funding command that the terms do not name. Either
a string or a number is accepted on the way in.

An error is `{"error": "<a sentence>"}` with a status:

| Status | Means |
|---|---|
| 400 | the request is wrong, and the sentence says how |
| 401 | this route needs a session and there is none |
| 403 | a session that is not allowed to do this |
| 404 | no such sale, or no such route |
| 405 | that path exists and does not take that method; `Allow` lists what it does |
| 409 | the purchase is larger than the caller's remaining cap; carries `allowance_atoms` |
| 429 | too many requests from this address; `Retry-After` says how long to wait |
| 502 | the Sequentia node could not be reached or refused the query |
| 503 | levod is busy, or unhealthy; `Retry-After` where it makes sense |
| 502 with code `unavailable` | not levod but the proxy in front of it: levod itself is not answering, as during a restart. Try again in a minute |

Every path outside `/api/` is the app. A route the app has, and the page of a
sale that exists, answer 200 with the app shell; any other path answers 404
with the same shell, so the app draws its own "nothing here" page while a
crawler or a monitor reads a status it can act on. A file the bundle would
ask for that is not there -- an old hashed asset -- is a 404 in JSON, so a
stale page reloads rather than runs HTML as a script.

Every refusal carries `{"code", "error"}`: `error` is a sentence for a person,
and `code` is a short slug for a program, so a client branches on a value
rather than on prose that may be reworded. The codes are `sign_in_required`,
`not_allowed`, `not_found`, `method_not_allowed`, `refused` (the request was
understood and is not allowed to happen), `cap_exceeded` (with
`allowance_atoms`), `malformed`, `rate_limited`, `node_unavailable`, `busy`
and `internal`. New codes may appear; the ones above will not change meaning.

Levo sends no CORS headers, so the API is same-origin: the app it serves is
the browser client it is for. A client on another origin runs outside a
browser, or behind a proxy of its own.

There is no version in the path. What is documented here is what a client may
rely on; fields are added rather than repurposed, and anything removed would
be announced in the repository's own history rather than by a silent change of
shape. Read what you need and ignore the rest.

## Signing in

An account is a public key. There is no password and no registration.

**`POST /api/auth/challenge`** → `{nonce, message, expires_at}`. The message
names the site, carries a single-use nonce, and says in its own text that it
authorises no payment. Sign it exactly as issued.

**`POST /api/auth/verify`** `{message, signature, address?}` → `{token, account,
…}`. `signature` is a base64 recoverable signature over the message, as
`sequentia-cli signmessage` produces and as a wallet's sign-message does where
it follows that form. `address`
is optional and checked when given: a signature over slightly different bytes
recovers to a key nobody holds, and naming the address turns that into an error
rather than a phantom account.

A token is good for twelve hours from the sign-in, then a new challenge earns
a new one; a route that needs a session answers 401 with "your session has run
out; sign in again" to a token that was good and no longer is, and "sign in
with your wallet first" to none or to junk. The token is stateless: nothing on
the server lists it, so signing out is the client forgetting it, and a token
that leaks is good until it expires or the server's secret changes.

Send the token as `Authorization: Bearer <token>` on every route below that
says it needs a session.

## Stake

**`GET /api/me`** (session) → the caller's standing: `account`, `stake_atoms`,
`tier`, the keys it has proved, `operator` (whether it may flag a listing).

**`POST /api/stake/challenge`** `{staker_pubkey}` (session) → a statement
naming both the account and the staking key, so a signature collected for one
purpose cannot be replayed to attach the same stake elsewhere.

**`POST /api/stake/link`** `{message, signature, staker_pubkey}` (session) →
the new standing. **`POST /api/stake/unlink`** `{staker_pubkey}` (session)
removes it.

**`GET /api/me/projects`** (session) → the caller's own listings, each with its
lock instructions while it is still a draft. **`GET /api/me/positions`**
(session) → what the caller has bought in each sale, what it has committed
against its cap, and what it may still commit. Both take `limit` and `offset`
and answer with `total`, and a position carries its most recent purchases with
`purchases_total` beside them.

## The board

**`GET /api/projects`** → `{projects, total, offset, limit, status, sort,
query, node_reachable}`.

| Parameter | Values |
|---|---|
| `status` | `open`, `finished`, `draft`, `all` (default `all`) |
| `sort` | `new`, `closing`, `progress` (default `new`) |
| `q` | matches a listing's page name, name, ticker, summary or the token's asset id |
| `status=hidden` | what an operator has taken off the board; only an operator may ask, and only their answers carry `hidden` on a row |
| `limit`, `offset` | a page; a size is always applied, and `total` says how many there are |

**The board is cached** for a few seconds per distinct query, keyed by the
platform's own state version, so a burst of readers costs one rendering rather
than one each; any write moves the version and the next request renders afresh,
so nothing stale is served after a change. `X-Board-Cache` says `hit` or `miss`.

**`GET /api/projects/<slug>`** → the listing, its sale, its address, `issuer`
(the listing account, its tier and what the chain says it has staked), and
`verify`: the leaves, the internal key, and which terms the address is made of,
so a client can rebuild it and compare. That comparison is the only thing that has to be
trusted, and it does not have to be trusted to levod.

`sale`: `status`, `terms`, `funding` (the output the tokens rest at, null
before the lock), `locked_atoms` and `sold_atoms` as decimal strings, `buyers`
(how many accounts Levo has recorded a purchase for), `reclaim_txids`, `strays`
(payments in other assets that landed at the sale address) and `created_at`.
`status` is one of `draft` (terms fixed and the address derived, tokens not yet
locked), `live` (funded, verified, selling), `partial` (some sold, the
remainder re-rested at the same address), `sold_out` (spent with no remainder
before the close), `closed` (past the close: reclaimable by the project, and
still buyable until it does), `ghost` (its funding undone by a Bitcoin-driven
reorg) and `reclaimed` (closed, and the project's reclaim has swept the rest).
The board and the CLI say these in fewer words: `live` and `partial` are
"open", `draft` and `ghost` are "not funded", `closed` is "reclaimable".

**`GET /api/projects/<slug>/fee`** `?kind=buy|reclaim&inputs=<n>&asset=<id>` →
what a fee should be for a transaction of that shape, from the node's own relay
floor: `{asset, vsize_estimate, min_atoms, suggested_atoms, rate_atoms_per_kvb}`.

## Listing a sale

**`POST /api/projects`** `{project, terms}` (session, a tier that may list) →
`{project, lock}`. `lock` says where to send the tokens and how many.

`project`: `slug`, `name`, `ticker`, `decimals`, `summary`, `description`,
`links`, and optionally `issuance_txid` -- the transaction that created the
token, published as a link so a reader can look up whether the supply can grow.
Levo does not check it, and says so on the page. A name is text a person can
search for and say: it needs at least two letters or digits, every character
in it has to draw something, and a word that mixes Latin letters with Cyrillic
or Greek ones is refused, naming the letter, because that is how one listing
is dressed up as another. A name in one alphabet, any alphabet, is fine.

Where the deployment reads an asset registry (`LEVOD_REGISTRY_URL`, published in
`/api/config`), the token is looked up there when the listing is made. A listing
whose ticker or decimals contradict a registered contract is refused, because a
wallet reading the registry would show something else; an asset with no entry is
listed as it is, and the sale page says which of the two it is.

`terms`: `token_asset`, `price_num`, `price_den`, `min_lot`, `total_atoms`,
`close_locktime`, `reclaim_xonly`, and the treasury as either `treasury_address`
or `treasury_prog` (+ `treasury_ver`). The price is stored in lowest terms, so
the response is what the address was derived from. `allocations`, a list of
`{key, cap_atoms}` (an x-only public key in hex and the most that key may buy,
in token atoms), makes the sale a capped sale: its address commits to the list
and the chain enforces every cap ([capped-sales.md](capped-sales.md)). A key
may appear once, and every cap is at least the minimum purchase.

A listing whose terms derive an address another listing already has is refused:
two sales sharing one covenant could not be told apart on chain, and a buy from
either would be a buy from both. `total_atoms` is **not** part of the address,
so a second round of the same token at the same price, minimum purchase, close
and treasury needs something else to differ -- a fresh reclaim key is the
ordinary answer, and it is the one a project should want anyway.

**`PATCH /api/projects/<slug>`** (session, the issuer) edits the copy: the
name, the summary, the description and the links, and nothing the address is
made of. The listing then carries `updated_at`, when it was last edited, which
is null until it has been. **`DELETE /api/projects/<slug>`**, or **`POST
/api/projects/<slug>/withdraw`** for a client that cannot send DELETE,
withdraws a listing that was never funded. Withdrawing deletes the terms, and
the sale address is derived from them, so anything already sent to that address
can only be recovered with the reclaim key after the close.

**`POST /api/projects/<slug>/lock`** `{txid?, vout?}` (session, the issuer) →
the sale page's own shape. Without an outpoint levod scans the confirmed set
for the sale's address; with one it can confirm a lock still in the mempool. A
transaction levod's node has not seen is refused with a sentence saying so
(`has not seen`), which for a few seconds after a broadcast includes a real
one, since Levo's node is not the node it was sent to: ask again shortly. The
tokens are at the address either way, and a lock nobody confirms is found by
the watcher itself: on its scanning rounds it walks the address of every sale
still waiting, and a confirmed output holding exactly the published amount
opens the sale.

**`POST /api/projects/<slug>/reclaim`** `{destination_address, fee_inputs,
fee_atoms, fee_asset?, change_address?}` (session, the issuer, after the close)
→ the unsigned transaction, the `sighash` to sign with the reclaim key, the
leaf and the control block. levod never sees a key. Whatever the fee inputs
bring above the fee is change and needs `change_address`: it does not follow
the tokens to the destination, which is often a cold wallet or a custodian
that credits only the token. A request with change and no change address is
refused rather than guessing.

**`GET /api/projects/<slug>/purchases`** (session, the issuer or an operator) →
Levo's own ledger for that sale, newest first, with `limit`, `offset` and
`total`, and what each account has committed.

## Buying

**`POST /api/projects/<slug>/buy`** `{token_atoms | payment_atoms, rail?,
buyer_key?}` (session) → the plan: what it costs at the covenant's own ceiling
price, what is left after it, the caller's cap, fee advice, and a quote when
the rail is BTC. A capped sale needs `buyer_key`, the key on its allocation
list that will sign; its plan's `cap` is that key's, with `enforced_by:
"consensus"`, and a purchase past it is refused here as the chain would refuse
it.

**`POST /api/outputs/check`** `{outputs: [{txid, vout}]}` (session) → for each,
whether a covenant purchase can spend it, with the asset and amount. A
confidential output commits to its value instead of stating one, and the sell
leaf reads the value it spends, so it cannot fund a purchase.

A sale is a single resting output, and every buyer builds against that same
outpoint. A transaction is therefore valid only until somebody spends it: the
buyer who broadcasts second is told `bad-txns-inputs-missingorspent` by the
node, or `txn-mempool-conflict` while the first is still in the mempool,
having paid nothing either way. A client should treat that as ordinary, price the
purchase again, and build against where the sale rests then.

**`POST /api/projects/<slug>/transaction`** `{token_atoms, buyer}` (session) →
the unsigned transaction as hex and as a PSET, with every output described.
`buyer` carries `token_address` (or `token_script_pubkey`), optional
`change_address`, `inputs`, `fee_atoms` and optional `fee_asset`. levod signs
nothing: the covenant input needs no signature and the buyer's inputs can only
be signed by the buyer.

For a capped sale the body also carries `buyer_key`, there is no PSET, and the
response carries `covenant`: the `sighash` the buyer's key signs (BIP340, over
the program's `sig_all_hash`, which commits to the whole transaction) and the
`next_state_root` the purchase leaves. Output 1 re-rests the remainder at the
address of that next state, not at the current one. A client recomputes the
sighash itself before signing, from the transaction and the outputs it spends
(`seqc run`, as `levo buy` does), and never signs the one it was sent.

**`POST /api/projects/<slug>/finalize`** `{txid, signature}` (session, the
account the purchase was built for) → `{txid, tx_hex}`: a capped purchase levod
built, with its covenant input's witness in place. levod checks the signature
against the buyer's key, runs the program against the transaction with it, and
refuses a purchase the program refuses, with the program's reason. The
transaction id is unchanged; the buyer's wallet then signs its own inputs and
broadcasts.

**`POST /api/projects/<slug>/wallet-purchase`** `{buyer_key, token_atoms,
token_address, fee_asset?}` (no session) → what a browser wallet's contract
engine needs to build, show and sign a capped purchase itself: `templateHash`
(`sequentia/capped-sale`), the sale's `instance` in its current state, and a
`request` for `signContractSpend`: the sale's coin, the buyer's leaf (`CAP`,
`BOUGHT`, `AMOUNT`, `PROOF`) and key, the next state's root, and the outputs the
covenant requires (the treasury at output 0, the rest at the next state's
address at output 1, the tokens to `token_address`, the fee). The wallet adds
its own coins for the payment and the fee (`fund: true`), checks the cap,
recomputes the sale's address, runs the program, shows the purchase and signs
only with its contract key, which must be `buyer_key`. No account is needed:
the buyer is a key on the sale's list and the cap is the chain's. The fee is
in the asset the sale is paid in when the node accepts it; when it does not,
and `fee_asset` is not given, the answer is `{needs_fee_asset: true,
fee_rates}`, every accepted asset's rate in its own atoms per 1,000 vB, and the
wallet picks the accepted asset whose largest coin covers the most fees.
levod signs nothing. The watcher follows the coin to its next state like any
purchase it did not build.

The `outputs` array is levod's description of what it built, and a client
should not settle for it: decode `unsigned_tx_hex` and check the transaction
itself. Output 0 must pay the treasury the terms name, in the payment asset,
the amount the plan quoted; output 1 must re-rest any remainder at the sale
address those same terms derive; and the tokens must reach the address the
buyer gave. The web app does exactly that before it offers anything for
signing, and refuses to offer a signature for a transaction it cannot read.

A purchase built here is recorded by levod itself as soon as its node sees the
treasury credit, in the mempool or in a block, against the account it was built
for: the transaction id is known before anything is signed, since a segwit id
excludes the witness and levod assembles every input and output, and the
watcher looks for that id. The response carries it as `txid`. A buyer who
broadcasts and says nothing more is therefore recorded all the same, which is
what makes the cap a cap for purchases levod plans. `confirm` remains for
purchases built elsewhere, and is harmless for one already recorded, answering
`already_recorded`.

**`POST /api/projects/<slug>/confirm`** `{txid, token_atoms, payment_atoms}`
(session) records the purchase against the caller's cap. This writes Levo's
ledger and nothing else: the sale itself moves because the chain moved, whether
or not anything is recorded here. levod refuses a transaction its own node has
not seen -- which for a few seconds after a broadcast includes a real one, since
Levo's node is not the node it was broadcast to -- so a client that has just
broadcast should try again shortly. It takes the amount from the treasury credit
on chain when it can still read it.

Recording the same transaction twice is safe: the second call answers as the
first did, with `already_recorded: true`, and the ledger is not doubled. A
client whose request timed out can simply send it again. A transaction another
account has already recorded is refused, because a purchase counts once.

## Buying in BTC over Lightning

A sale whose terms carry `lightning` also sells for native BTC
([lightning-sales.md](lightning-sales.md)). The buyer needs only BTC: the
project's receiver issues the invoice, holds the payment, locks the lot and
delivers it. Levo holds no key and broadcasts nothing.

**`POST /api/projects/<slug>/lightning`** `{token_atoms, token_address |
token_script_pubkey, buyer_key?}` (session) → `{lot}`. The tier cap is checked
as for any purchase: an open or paid Lightning order holds that much of the
caller's cap headroom until it expires or is refunded, and a delivered order
is recorded permanently in the sale's allocation ledger. Unpaid open invoices
are bounded per account and per sale, and active orders are never evicted by
new ones. A listing's `receiver_url` must use `https://` and resolve to a
public unicast address unless allowlisted by the operator in
`LEVOD_LOCAL_RECEIVERS`, and levod follows no redirects from it. When the sale vests, the lot is paid into the buyer's
wallet as a holding that cannot move before the vesting date, named by
`buyer_key` (a compressed public key, 66 hex), or by the session's account key
when it is left out; the address is then optional (it defaults to that key's
own, where a lot goes if the date has passed by the time the payment is held).
Levo refuses an invoice that is not for the published BTC price. `lot` carries
the `payment_hash`, the `bolt11` invoice, its `sats`, `invoice_expires_at`, the
lock's `lock_timeout_seconds`, `vest_locktime`, and for a vesting lot its
`buyer_key` and, once paid, its `distribution_id`.

**`GET /api/projects/<slug>/lightning/<slug>`** (the second `<slug>` is the lot's payment hash) → the lot and its
`state`: `awaiting_payment`, `paid` (held, being locked and delivered;
`reserve_txid` once locked; for a vesting lot, being paid into the wallet),
`delivered` (`claim_txid`; for a vesting lot, in the buyer's wallet,
`distribution_id`), `refunded` (the
payment went back before anything was locked), `returned` (the payment went
away after the lock and the lot went back to the sale; `rerest_txid`), or
`expired` (nobody paid).

**`POST /api/projects/<slug>/lightning/<slug>/claim`** (the payment hash again) `{preimage}` →
`{tx_hex, txid}`: the delivery, complete and needing no signature, for anyone
holding the secret to broadcast when the receiver has not. It pays the lot to
the buyer's destination and the pot, less the fee allowance, to the buyer;
nothing else can be built from the secret.

## Buying from leaves

A buyer whose wallet holds leaves of an operator's batches -- coins inside a
round's tree rather than outputs on the chain -- can buy from a sale without
an on-chain coin. The wallet asks the operator to take the sale (a *take*):
it gives up leaves worth the purchase's price and the operator's fee, and
wants a leaf of the tokens it buys. The operator's next round spends the sale
once for every take of it together: the covenant at input `k` credits the
treasury at output `2k` the sale's price for the round's whole fill, rests
the remainder at the sale's address at `2k+1`, and each buyer gets a leaf of
its own share in the round's batch. The covenant judges the round as it
judges any purchase; it reads only that sum, so the operator holds each
buyer's share to the sale's minimum purchase. A sale whose treasury is a
version-0 address, and a capped sale, cannot be bought this way, because the
covenant an operator's round fills credits a taproot treasury only.

What the chain cannot say is which buyer took which share: the shares are
leaves inside one batch output. levod reads that from the operator named by
`LEVOD_LEAF_OPERATOR` (`/api/config` says `leaves: true` when there is one),
and checks the rest on its own node: the round spends this sale at the input
the operator names, pays its treasury at `2k` at least the price of the
round's fill, rests what is left at `2k+1`, and fills at least the shares
recorded in it together. A take counts against its buyer's allocation once
its round is in a block of the chain, and holds that much of the buyer's
headroom until then. When the block leaves the chain -- Sequentia follows
its Bitcoin anchor -- the take counts for nothing again until the round is
mined again.

**`GET /api/projects/<slug>/order`** → `{fillable, order, min_lot,
locked_atoms}`: the sale as an order a wallet takes from leaves, its
`order.covenant` the order book's `CovenantTerms` in its JSON form at the
outpoint the sale rests at (asset ids in the wire order the covenant pushes,
the reverse of how they are shown elsewhere). A wallet rebuilds the sale's
address from them and finds it on its own node before it takes anything.
When the sale cannot be bought from leaves, `{fillable: false, why}`.

**`POST /api/projects/<slug>/takes`** `{take}` (session) → `{recorded, take,
allowance_remaining_atoms}`: records the take with that id, as the operator
serves it, against the caller. levod refuses a take that is not of this
sale's address, that prices its fill other than the covenant does, or that
the operator will not run; a take counts once, for whoever names it first,
and naming it again answers `already_recorded`. A take's `state` is
`pending` (no round of it in the chain), `in_round` (its round is in the
node's mempool), `confirmed` (its round is in a block, and it counts),
`undone` (that block left the chain; it counts again once the round is mined
again) or `void` (the operator will not run it, with its `reason`).

**`GET /api/projects/<slug>/takes`** (session) → the caller's takes of this
sale, newest first. A confirmed take is also one of the account's purchases
(`/api/me/positions`, and the issuer's `/purchases`), named by its round's
transaction and its `take`; while undone it is marked `undone` there. A
position lists the account's takes beside its purchases, and a sale counts
them under `sale.takes` by state.

**`POST /api/projects/<slug>/confirm`** also takes `input`, the index at
which a purchase built elsewhere spends the sale: its treasury credit is read
at output `2·input` and its remainder at `2·input+1`. A round's transaction
is refused there: each of its buyers is recorded by its take.

## Operating

**`GET /api/health`** → `{ok, node, fee, watcher, state_file, app}`. `ok` is false
when the node is unreachable, the watcher has stalled or is failing every poll,
the state file cannot be written, the built app has gone missing, or a
configured platform fee cannot be resolved (`fee.state` is `misconfigured`). This is the
endpoint to point an uptime check at, so its answer is a fixed size whatever
the platform holds: `watcher.unverified_sales` names at most twenty sales with
`watcher.unverified_total` beside it, and the errors it quotes are cut. The
whole list is on `GET /api/watcher`.

`app` says which build is being served: `commit` is the checkout's commit,
which is what names a levod in a report since Levo has no version number
(null outside a checkout); `bundle` is the hashed entry script,
`built_at` when it was written, and `source_newer_than_bundle` whether the
checkout beside it has moved on. That last one is for a deploy to check rather
than an uptime monitor -- a site serving an old bundle is still serving -- and
it is how a build that failed after a successful pull is told apart from one
that ran. It is absent where there is no source tree to compare against, which
is any packaged copy of the app.

**Limits a client can meet.** A purchase spends at most 32 of the buyer's
inputs; consolidate first if a wallet holds more. The ledger keeps at most 64
purchases per account per sale, and refuses to record a 65th, which is
bookkeeping only: the purchase itself is on chain. A listing carries at most 8
links, each label up to 24 characters and each address up to 200. A request
body is at most 262144 bytes. Each is refused with a sentence that says so,
and a body that could not be read at all -- too large, not JSON, not an object
-- carries the code `malformed` rather than `refused`. A body the server
refuses without reading -- chunked, oversize, or with a Content-Length that is
not a number -- closes the connection with the refusal, and a body a route has
no use for is read and discarded, so a connection shared through a proxy never
carries one request's leftover bytes into the next.

**`GET /api/watcher`** → what the watcher is doing, and any sale whose funding
it cannot place in the chain.

**`GET /api/rates`** → `{rates: {asset id: rate}, btc_rate, btc_asset,
reference: "USD"}` from the node's fee exchange-rate table. A rate is
reference units (a hundred-millionth of a US dollar) per 10^8 atoms at any
precision, so `atoms × rate / 10^16` is an amount in dollars and
`atoms × rate / btc_rate` the same amount in satoshis. `btc_rate` is the
table's price for a bitcoin. Every amount the app shows is converted with it.

**`GET /api/config`**, **`GET /api/tiers`**, **`GET /api/rails`** → the labels,
prefixes, links, tier table and payment rails this deployment runs with,
including how many decimal places the payment asset divides into. They
change rarely and may be held for half a minute. `/api/config`'s `fee` is null
only when no platform fee is configured; otherwise it is `{bps, address}`, or,
while `LEVOD_FEE_ADDRESS=staker-fee-drip` is unresolved, `{bps, address: null,
state, error}` with `state` `pending` (the node has not reported its chain) or
`misconfigured` (it reported a chain with no StakerFeeDrip address, and new
listings are refused). When `fee.state` is `misconfigured`, `GET /api/config`
returns HTTP 503 with `Cache-Control: no-store` and the full configuration,
including the fee diagnostics. Otherwise it returns HTTP 200 with
`Cache-Control: public, max-age=30`.

**`POST /api/projects/<slug>/flag`** `{hidden?, notice?}` (session, an account
in `LEVOD_OPERATORS`) takes a listing off the board or puts a notice on its
page. It reaches the page and nothing else: the sale is a covenant on a public
chain, and anyone holding its terms can still buy from it. The listing records
which operator last changed it and when, as `flagged_by` and `flagged_at`, and
the page shows both beside the notice: an action taken on somebody else's
listing should say who took it. `GET /api/projects?status=hidden`, as an
operator, lists what has been taken off.
