# How a sale settles

This page is about the ordinary sale. A capped sale settles in the same one
transaction with the same output map, through a different covenant: its
purchase is signed by a key on its allocation list and its address moves with
every purchase ([capped-sales.md](capped-sales.md)).

One transaction. That is the whole design, and everything else here is a
consequence of it.

## The transaction

A buy spends the sale covenant and, in the same transaction, pays the project
and hands the buyer their tokens. Its shape is not a convention Levo chose --
the sell leaf reads specific output positions, so the layout IS the contract.

For a fee-free (or capped) sale (`fee_bps == 0`, stride 2):

| Output | What | Checked by the covenant |
|---|---|---|
| `2k` | the treasury credit | asset, scriptPubKey (witness version and program), and at least `ceil(n × num / den)` |
| `2k+1` | the unsold remainder | must be the token asset at the IDENTICAL sale address, and at least `min_lot` |
| anywhere else | the buyer's tokens, change, the fee | no |

When a deployment configures a launchpad fee split (`fee_bps > 0`, stride 4),
`required = ceil(n × num / den)` is split with floor rounding into
`fee = floor(required × fee_bps / 10000)` and `treasury = required - fee`:

| Output | What | Checked by the covenant |
|---|---|---|
| `4k+0` | unchecked (Levo puts buyer's tokens here) | no |
| `4k+1` | the treasury credit | asset, treasury scriptPubKey, and at least `required - fee` |
| `4k+2` | the unsold remainder | must be the token asset at the IDENTICAL sale address, and at least `min_lot` |
| `4k+3` | the platform fee (when `fee > 0`) | asset, fee collector scriptPubKey, and at least `fee` |
| `4k+4` and later | buyer's tokens (if not at `4k+0`), change, network fee | no |

`k` is the covenant's own input index, taken from `OP_PUSHCURRENTINPUTINDEX`.
Deriving it per input rather than fixing it is what stops two covenants in one
transaction from pointing at a single shared payment: fee-free/capped sales
check even payment slots (`2a`) while fee-split sales check strictly odd
payment slots (`4k+1`, `4k+3`), so two covenants (fee-free or fee-split) can
never share a payment output in the same transaction.

Levo puts the covenant at input 0 in every purchase it builds, so `k` is 0
there. Anyone else may put it elsewhere, and the watcher reads a purchase at
whatever `k` it spends the sale: a purchase recorded by hand names its input
(`confirm`'s `input`), and the treasury credit, remainder, and optional fee
output are read at the indices for that `k`.

## Many buyers in one spend: a round that buys from leaves

A sale whose treasury is a taproot (version-1) output is, opcode for opcode,
the fill covenant an operator's round reads, so buyers who hold leaves of the
operator's batches can buy from it without an on-chain coin
([api.md](api.md), Buying from leaves). The operator's round spends the sale
once, at its input `k`, for every buyer in it together: it fills the sale by
the sum of their shares, pays the treasury at `2k` the sale's price for that
sum (rounded up once, so never more than the shares' own prices together),
rests the remainder at the sale address at `2k+1`, and pays each buyer a leaf
of its own share in the round's batch, an output after every covenant's two.
The covenant judges that spend as it judges any purchase; it reads the sum
and nothing of the shares, so the minimum purchase of each buyer is the
operator's to hold, and the operator refuses a share below it.

The shares are leaves inside one batch output, which the chain does not show
per buyer. levod reads each buyer's share from the operator's status of its
take, and believes it only as far as the chain agrees: the round spends this
sale at the input the operator names, pays its treasury at `2k` at least the
price of the round's whole fill, rests what is left at `2k+1`, and fills at
least the shares levod records in it together. A take counts against its
buyer's allocation once its round is in a block, and stops counting when
that block leaves the chain, as an anchor rollback takes it; it counts again
when the round is mined again.

## Two forms of the same transaction

A node signs raw hex: `signrawtransactionwithwallet` looks every input up for
itself and leaves the covenant input's witness alone. A browser wallet gets no
such look-up, so Levo also returns the transaction as a PSET, with the output
each input spends attached and the covenant's witness already final. The wallet
signs the buyer's inputs, finalises, and broadcasts; it cannot alter the
covenant's half, and the transaction id is the same either way.

A PSET Levo built carries no key origins, and it cannot: Levo knows no
extended public key, and the buyer's wallet is the only thing that can say
which inputs are its own. A signer that decides what to sign from key origins
alone therefore signs nothing at all. The wallet has to fill them in from its
own descriptor before signing and strip them afterwards, so that what comes
back is a signed transaction rather than a map of the buyer's key tree. Wallets
that do this announce it, and Levo offers the node path to the ones that do
not.

## The trap in a full buy

On a full buy there is no remainder, and the covenant decides whether one exists
by asking whether its remainder slot (`2k+1` on a fee-free sale, or `4k+2` on a
fee-split sale) carries the token asset. If the buyer's own tokens sat there,
the leaf would read them as an unsold remainder and demand they be sitting at
the sale address instead.

So on a full buy, the remainder slot (output 1 on a fee-free sale, output 2 on
a fee-split sale at `k = 0`) must either be absent -- which is only possible
when no later outputs exist -- or be an explicit output that is not the sale
token: payment-asset change, or a network fee in another asset. On a full buy
with a non-zero platform fee at output `4k+3`, output `4k+2` must exist and be
an explicit non-token output. A fee paid in the sale token cannot take that slot
either. `build_buy` enforces all of it, and refuses a full buy that has nothing
valid to put there rather than producing a transaction the chain will reject.

## What has to be explicit

Everything the leaf looks at. A confidential output commits to its value
instead of stating it, and the sell leaf refuses any value it cannot read.

That has three consequences worth stating plainly, because each costs money:

- **A buyer's funding inputs must be unblinded.** A blinded input cannot balance
  against explicit outputs without blinding factors that levod does not hold.
  The transaction builds, signs, and is rejected at relay with
  `bad-txns-in-ne-out`, which explains nothing. levod looks each input up on the
  node and refuses a confidential one with a reason.
- **The remainder slot must be explicit.** The leaf inspects output `2k+1` (or
  `4k+2` on a fee-split sale) when present, and a confidential asset aborts the
  script. Unchecked outputs are ignored. Every output Levo builds is explicit.
- **A project must lock into an unblinded output.** Tokens locked into a
  confidential output can never be sold: the sell leaf cannot read them. The
  reclaim leaf reads nothing, so the project could still take them back after
  the close with the blinding factors it holds, but the sale would be dead.
  `confirm_lock` refuses a confidential lock outright.

## What the leaf does not check

The sell leaf reads the value of the input it spends -- not its asset, and not
which outpoint it is. Both omissions matter.

Anything that lands at a sale address can be spent through the sell leaf by
anyone who pays the sale's price for it, so a payment sent there by mistake is
buyable at the token's price. And a SECOND lot of the sale's own token sent to
the address is not parked beside the sale: it is a second thing to buy, at the
same price, out of a supply the board does not count. Whichever it is, the
watcher reports every output at the address that is not the sale's own funding,
and says of each whether the leaf would sell it -- an amount below the minimum
lot is the one thing it will not, because it refuses to leave less than a lot
resting.

Move anything not meant to be sold before the close. After the close the
project's key takes back whatever is left, one output at a time: the reclaim
leaf checks a locktime and a signature and nothing else, so it sweeps a
misdirected payment of another asset exactly as it sweeps unsold tokens.
`levo rescue --terms sale.json` takes the largest output of the sale's own
token, and `--outpoint <txid>:<vout>` takes a named one, whatever it holds.
The reclaim Levo itself builds spends the sale's own funding and nothing else,
one covenant input at a time. A leaf that pinned the input's asset and outpoint
would move every sale address, which is a vectors migration rather than a
patch.

The sell leaf also carries no locktime. The close opens the reclaim path; it
does not shut the sell path, so until the project reclaims, a buyer who builds
the transaction can still fill the sale. Levo stops planning purchases at the
close and tells the project to reclaim promptly.

## Signatures

The sell leaf carries none. It is introspection-driven, so the witness is just
the leaf script and its control block, and the sale settles with nobody online:
not the project, not Levo, not a market maker.

The reclaim leaf carries one, from the project's own key, over the Elements
taproot sighash. That sighash commits the genesis block hash twice, so a
signature cannot be replayed onto another chain, and it commits each spent
output's asset *and* value commitments rather than a bare amount. levod returns
the sighash and never signs it; the project signs on its own machine, and
`bin/levo reclaim` does so with the key it is handed.

## Byte order

Asset ids are displayed in the reverse of their wire order, like txids. Levo
carries and shows the display form, because that is what a user can compare
against an explorer, and reverses at exactly two boundaries: the constants
compiled into a covenant leaf, and the asset commitment in a transaction output.

Getting this wrong does not fail loudly. It builds a sale denominated in an
asset nobody holds, which no buyer can ever fill and whose tokens are locked
behind it. `levod/tests/test_tx.py` pins the byte order against a transaction
a live node decoded.

## Locktimes

A close is an absolute locktime: a block height below 500,000,000, a unix time
at or above it, and never larger than the transaction's 32-bit locktime field,
because a reclaim leaf that can never be satisfied would leave unsold tokens
locked forever. A reclaim's own locktime must be of the same kind as the close,
since `CHECKLOCKTIMEVERIFY` compares heights with heights and times with times.
For a time close, the chain judges against median time past, which trails the
wall clock by a few blocks, and it judges strictly: a transaction is final only
once that clock is *past* the close, not merely level with it. levod builds a
reclaim only then, so a reclaim it hands the project is one the node will
accept. A height close is the same rule one block along -- a reclaim carrying
height H can first be mined in block H+1 -- which is also how a sale that
emptied in the block of its own close is known to have been emptied by a buyer
rather than swept by the project.

Everything a buyer is shown uses the wall clock instead. Median time past is
the chain's own clock and stops moving when blocks do, so a board that read it
and a sale page that read the wall clock disagreed about whether the same sale
was open. The chain's clock is kept for the one answer the chain has to
accept.

## If Levo goes away

A sale is a covenant on a public chain; Levo is a place that shows it. In a
fee-free sale neither leaf mentions Levo, and even when a platform fee split is
configured (for example routing `400` bps to the keyless `StakerFeeDrip`
witness-v1 covenant via `LEVOD_FEE_ADDRESS=staker-fee-drip`, or to an explicit
collector address) the collector scriptPubKey and rate are fixed constants
compiled into `SELL` while `RECLAIM` remains solely under the project's key. A
platform that is gone -- its state file lost, its server retired -- takes
nothing with it except its own record.

What the project needs is the terms the address was made of: the leaves are
compiled from them, and the control block that proves the reclaim leaf belongs
to that address is derived from them too. `levo terms <sale>` writes them out
and the sale page offers the same file, so a project can keep it beside the
reclaim key. With that file, that key and any Sequentia node, `levo rescue
--terms sale.json` finds what is resting at the address and sweeps it after the
close, with no Levo in the path at all.

A buyer needs nothing kept: their tokens are in their own wallet the moment the
purchase confirms.

## Who knows what a sale is

The chain. A watcher reconciles every sale against the UTXO set and the
mempool, because the sell leaf is permissionless and purchases happen that Levo
never planned. A partial buy re-rests the remainder at the identical address,
so the watcher finds a smaller output at a new outpoint and carries on.

It looks in four places, cheapest and most certain first: the outpoint it
already knows, which `gettxout` answers with the mempool included; any outpoint
a purchase recorded through Levo said the remainder would rest at, so a buy
moves the sale the moment it is broadcast; the mempool itself, for a
transaction spending the known outpoint; and the confirmed UTXO set. That order
matters at the last two. `gettxout` sees the mempool and `scantxoutset` does
not, so the instant a buy is broadcast the scan still lists the outpoint it
spent -- believing the scan would park the sale on an outpoint that is already
gone. It ends a sale only after two silent polls with a new block between them,
because a remainder in the mempool is invisible to the confirmed-set scan until
a block carries it. The one exception is positive evidence of the same thing: a
purchase recorded through Levo whose transaction the node has, which spends the
outpoint the sale rests at and whose remainder slot (`2k+1`, or `4k+2` on a
fee-split sale; and `2k+1` for a Lightning reservation) was never a remainder,
is a full buy, and the sale is sold out the moment it is seen rather than a
block later.

In the steady state none of that costs a scan: every sale is where it was, its
own outpoint answers, and the UTXO set is walked only for a sale whose outpoint
has moved -- and, every tenth poll, to notice assets resting at a sale address
that the covenant does not sell. On those same rounds, and on the first poll
after a start, the watcher also looks at the address of every sale still
waiting for its lock. A confirmed output there holding exactly the published
amount of the token is the lock, and the sale opens as it would have had the
project confirmed the send itself: an issuer whose confirmation gave up, or
whose wallet broadcast and closed, does not leave a draft for ever with its
allocation already at the address.

The watcher also carries the allocation ledger's one dependency on it. Levo
knows the id of every purchase it builds before the buyer signs -- a segwit id
excludes the witness, and Levo assembles every input and output -- so each
build is remembered against the account it was built for, and when its
treasury credit appears the purchase is recorded whether or not that buyer
ever confirms. Without this the cap was a cap only for buyers who came back:
one who built, broadcast and said nothing kept a commitment of nothing, and
was planned the whole cap again as soon as the covenant re-rested. A build
whose outpoint the sale has moved on from, with its transaction still unseen,
lost the race to another spend and is dropped.

Three states look identical from the address alone and mean different things.
A sold-out sale, a sale whose funding was undone by a Bitcoin-driven reorg, and
a sale the project reclaimed after the close all leave nothing at the address.
They are told apart by evidence the watcher keeps as it goes: the block each
resting output was mined into, the block an earlier outpoint was mined into
when the sale has since moved, the height at which a still-unconfirmed funding
was first seen, and the transaction id of any reclaim Levo built.

Every one of those is POSITIVE evidence, and only positive evidence ends a
sale. If the chain no longer has the funding's block at that height, the
funding went with it, and the sale is a `GHOST` -- not funded, not investable,
and recoverable by locking again. A funding that was never mined is a ghost
too, but only once the chain has been asked: it counts as one when its
transaction is in no block since it was first seen and in no mempool. If the
block is intact and the sale had not closed, only buys could have emptied it:
`SOLD_OUT`. If it had closed, the sale is `CLOSED` and empty, and becomes
`RECLAIMED` when the reclaim's own output is seen.

A sale that has moved keeps the block of the outpoint it came from, so a chain
of spends that began in a block still on the chain proves the sale was real
however fast those spends came. A sale whose record carries no date at all --
state restored from a backup taken before levod dated its locks -- is looked
for in the recent chain, and if it is not there the sale is left exactly as it
was and reported as unverified. It is never called a ghost on the platform's
own forgetfulness, because ghosting a sale that really sold wipes the
allocation ledger behind it. Absence of the transaction is NOT evidence: a
node without `-txindex` cannot find a fully spent transaction either, and
treating that as a reorg would report a sold-out sale as one that never
existed. Neither is a node that has not caught up: while it is still building
its chain, the watcher concludes nothing at all.
