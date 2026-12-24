"""Sale lifecycle: lock, sell, reclaim -- and what Levo is allowed to promise.

A Levo sale has exactly three moments that matter, and the chain decides all
three.

  LOCK      The project sends its whole sale allocation to the covenant address
            Levo derives from the published terms. Until that output exists and
            matches, the sale is a draft and Levo will not show it as live.
            Nobody takes the project's word for the lock: the address IS the
            terms, so a funded output that verifies is proof.

  SELL      A buyer spends the covenant, paying the treasury and taking tokens
            in ONE transaction. There is no moment where the project has been
            paid and the buyer has not been delivered, and no moment where Levo
            holds either side. A partial buy re-rests the unsold remainder at
            the identical address, so the sale continues without the project
            doing anything.

  RECLAIM   After the close locktime the project sweeps whatever did not sell.

What the covenant enforces, and therefore what Levo can promise absolutely:
the price, the treasury that gets paid, the token that a remainder must be, the
minimum lot, and the earliest moment the project can reclaim. None of these can
be changed once the sale is funded, by the project or by Levo. Note what that
does and does not rule out: the treasury is the project's own key, so a project
can always buy its own sale out at the published price, on chain, for the cost
of the fee. It cannot take the tokens by any other route, and it cannot change
the terms a buyer sees.

What the covenant does NOT enforce, and therefore what Levo must not overstate:
a per-buyer maximum -- in an ordinary sale. A capped sale (capped.py) is the
exception: its allocation list and every buyer's running total are in its
address, and the chain refuses a purchase past a cap. The sell leaf has a floor (`min_lot`) but no ceiling, and
it is permissionless by design -- anybody who can build the transaction may buy,
whether or not they came through Levo. Tier caps are a platform allocation
policy, honestly enforced on every purchase Levo plans, and they are not a
consensus rule. `doc/tiers-are-policy.md` says so in the same words, and the API
returns `enforced_by` on every cap so a client cannot accidentally imply more.

Nor does the sell leaf carry the close: it has no locktime. The close opens the
reclaim path; it does not shut the sell path. Levo stops planning purchases at
the close, and a project should reclaim promptly, because until it does a buyer
who builds the transaction can still fill the sale.
"""

import re
import time

import covenant as C
import units as U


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


DRAFT = "draft"          # terms fixed, address derived, tokens not yet locked
LIVE = "live"            # funded and verified, selling
PARTIAL = "partial"      # some sold, remainder re-rested at the same address
SOLD_OUT = "sold_out"    # covenant spent with no remainder, before the close
CLOSED = "closed"        # past the close locktime; reclaimable by the project
GHOST = "ghost"          # funding undone by a Bitcoin-driven reorg
RECLAIMED = "reclaimed"  # closed, and the project's reclaim has swept the rest

FINAL = (SOLD_OUT, RECLAIMED)


# The chain aims at a block a minute, which is what turns a height close into
# an approximate moment. Only ever used for ordering and for wording a
# countdown, never to decide whether something has closed.
BLOCK_SECONDS = 60


class SaleError(ValueError):
    pass


MAX_BUILDS = 32

# Takes from leaves a sale keeps: the ones still on their way and the ones a
# round in the chain has filled. A void one is kept a while, so its buyer is
# told why, then dropped.
MAX_TAKES = 512
MAX_VOID_TAKES = 64

# Where a take from leaves stands, as Levo follows it. `pending`: the operator
# holds it and no round of it is in the chain. `in_round`: its round is in the
# node's mempool. `confirmed`: its round is in a block of the chain, and the
# take counts against its buyer's allocation. `undone`: its round's block left
# the chain (an anchor rollback), so it counts no longer, until the round is
# mined again. `void`: the operator will never run it.
TAKE_PENDING = "pending"
TAKE_IN_ROUND = "in_round"
TAKE_CONFIRMED = "confirmed"
TAKE_UNDONE = "undone"
TAKE_VOID = "void"
# The states that still hold their buyer's headroom: a take on its way may yet
# fill, so planning another purchase as though it had not would let one buyer
# commit past its cap.
TAKE_HOLDS = (TAKE_PENDING, TAKE_IN_ROUND, TAKE_UNDONE)

# Lightning orders a sale tracks: active paid orders are never evicted, unpaid
# pending invoices are bounded per buyer and per sale so nobody can flood the
# list or evict active buyers, and finished orders prune expired/refunded/returned
# entries before delivered ones.
MAX_LOTS = 512
MAX_UNPAID_LOTS = 128
MAX_UNPAID_LOTS_PER_ACCOUNT = 4
MAX_DONE_LOTS = 64

LOT_AWAITING = "awaiting_payment"
LOT_PAID = "paid"
LOT_DELIVERED = "delivered"
LOT_RETURNED = "returned"
LOT_EXPIRED = "expired"
LOT_REFUNDED = "refunded"
LOT_HOLDS = (LOT_AWAITING, LOT_PAID)
LOT_VOID = (LOT_EXPIRED, LOT_REFUNDED, LOT_RETURNED)
LOT_TERMINAL = (LOT_DELIVERED, LOT_RETURNED, LOT_EXPIRED, LOT_REFUNDED)


class CapExceeded(SaleError):
    def __init__(self, msg, allowance_atoms):
        super().__init__(msg)
        self.allowance_atoms = allowance_atoms


class Sale:
    """One project's token sale."""

    def __init__(self, project_id, terms, issuer_account, created_at=None,
                 token_label="", token_decimals=8, payment_label="", payment_decimals=8):
        self.project_id = project_id
        self.terms = terms
        self.issuer_account = issuer_account
        self.created_at = created_at or int(time.time())
        self.cov = C.derive(terms)
        self.status = DRAFT
        self.funding = None        # {"txid":..., "vout":..., "atoms":..., "height":..., "block":...}
        self.locked_atoms = 0      # what the covenant currently holds
        self.sold_atoms = 0
        self.allocations = {}      # account pubkey -> payment atoms committed
        self.purchases = {}        # account pubkey -> [{txid, token_atoms, payment_atoms, at, verified}]
        # Which account recorded each transaction. A purchase counts once, and
        # finding out whether one is already recorded must not mean walking
        # every entry of every account: that walk runs under the platform lock
        # on the path a busy sale takes most often.
        self.by_txid = {}
        self.candidates = []       # outpoints a recorded purchase said the remainder rests at
        self.builds = []           # purchases Levo built and has not yet seen on chain
        self.takes = []            # takes from leaves, as Levo follows them (leaves.py)
        self.reclaim_txids = []    # reclaims Levo built for this sale, by txid
        self.strays = []           # other assets seen resting at the sale address
        self.lots = []             # Lightning reservations Levo built (lnsale.py)
        # Labels for messages people read. Never used in arithmetic.
        self.token_label = token_label
        self.token_decimals = int(token_decimals)
        self.payment_label = payment_label
        self.payment_decimals = int(payment_decimals)

    # --- amounts for people ---------------------------------------------------

    def tokens(self, atoms):
        return U.fmt(atoms, self.token_decimals, self.token_label or "tokens")

    def payment(self, atoms):
        return U.fmt(atoms, self.payment_decimals, self.payment_label or "of the payment asset")

    # --- addresses and terms ------------------------------------------------

    @property
    def script_pubkey(self):
        return self.cov.spk_hex

    @property
    def capped(self):
        """Whether each buyer's cap is the chain's: a capped sale (capped.py)."""
        return bool(getattr(self.cov, "capped", False))

    def advance(self, bought):
        """A capped sale's coin now holds this state (one `bought` per list
        position). It only ever grows."""
        bought = [int(b) for b in bought]
        if len(bought) != len(self.cov.bought) or any(
                b < a or b > c for a, b, c in zip(self.cov.bought, bought, self.cov.caps)):
            raise SaleError("a capped sale's running totals only grow, and never past a cap")
        self.cov.bought = bought

    def verify_funding_spk(self, onchain_spk):
        return self.cov.verify_funding(onchain_spk)

    # --- lock ---------------------------------------------------------------

    def confirm_lock(self, txid, vout, spk_hex, value_atoms, asset_hex,
                     blinded=False):
        """Accept an on-chain output as this sale's lock, or refuse it.

        Every one of these checks has a way to lose money if skipped, so none of
        them is a formality: a wrong scriptPubKey means the tokens are not in
        the covenant the terms describe, a wrong asset means the sale would sell
        something other than what it advertises, and a short value means the
        sale cannot deliver the allocation it published.
        """
        if self.status not in (DRAFT, GHOST):
            raise SaleError(
                "this sale is already funded at %s:%s, and a sale is locked "
                "once. Anything else you have sent to the sale address is "
                "resting there beside it AND IS BUYABLE: the sell leaf reads "
                "the amount it spends, never which output it is, so a buyer "
                "can take any output at that address at the sale's price. "
                "Move it before the close if it was not meant to be sold"
                % ((self.funding or {}).get("txid"),
                   (self.funding or {}).get("vout")))
        self.verify_funding_spk(spk_hex)
        if blinded or asset_hex is None or value_atoms is None:
            # A confidential output states nothing; it commits. The sell leaf
            # reads the value it is spending and refuses anything it cannot
            # read, so tokens locked into a blinded output can never be sold.
            # (The reclaim leaf reads nothing, so the project could still take
            # them back after the close, with the blinding factors it holds.)
            # Refusing loudly here is the only chance to stop a dead sale.
            raise SaleError(
                "that output is confidential, and a sale covenant can only hold "
                "an explicit one: the sell leaf reads the amount it is spending, "
                "so tokens locked into a blinded output could never be sold, only "
                "taken back by you after the close. Send the tokens to the sale "
                "address as an unblinded output and confirm that instead.")
        if str(asset_hex).lower() != self.terms.token_asset:
            raise SaleError("the locked output holds asset %s, but the sale sells %s"
                            % (asset_hex, self.terms.token_asset))
        value_atoms = int(value_atoms)
        if self.terms.total_atoms is not None and value_atoms != self.terms.total_atoms:
            raise SaleError(
                "the locked output holds %s, but the sale publishes %s; send "
                "exactly the published allocation in one output"
                % (self.tokens(value_atoms), self.tokens(self.terms.total_atoms)))
        if value_atoms < self.terms.min_lot:
            raise SaleError("the locked amount is below the sale's own minimum purchase")
        self.terms.assert_no_overflow(value_atoms)
        self.funding = {"txid": str(txid).lower(), "vout": int(vout), "atoms": value_atoms}
        self.locked_atoms = value_atoms
        self.sold_atoms = 0
        self.candidates = []
        self.status = LIVE
        return True

    # --- sell ---------------------------------------------------------------

    def is_open(self, height=None, now=None):
        if self.status not in (LIVE, PARTIAL):
            return False
        return not self.has_closed(height=height, now=now)

    def has_closed(self, height=None, now=None):
        """The close is an absolute locktime, so it is a HEIGHT below 500000000
        and a unix TIME at or above it -- the same rule the chain applies when
        it evaluates the reclaim leaf's CHECKLOCKTIMEVERIFY.

        For a time close, pass the chain's median time past as `now` when the
        answer has to match what the chain will accept (a reclaim); the wall
        clock is the conservative answer for a buyer.
        """
        lt = self.terms.close_locktime
        if lt < 500_000_000:
            # A transaction with locktime L is final in a block at height L+1,
            # which is the block a node is building when its tip is L. So a
            # tip at the close is closed.
            return height is not None and height >= lt
        # A time locktime is compared against MEDIAN TIME PAST, and strictly:
        # the chain calls a transaction final when its locktime is LESS than
        # that time. At exactly the close the node still refuses it as
        # non-final, so a reclaim built then is rejected after the project has
        # signed it.
        return (now or time.time()) > lt

    def reclaim_possible_at(self, height=None, now=None):
        """Could the project's own reclaim have been mined by then?

        One block later than `has_closed`, and deliberately. A reclaim carries
        nLockTime equal to the close, and the chain calls such a transaction
        final only in a block ABOVE that height, or once median time past is
        strictly beyond it. So at exactly the close a reclaim cannot yet exist,
        and a covenant found empty then was emptied by a BUY.

        That is the whole use of this: telling a sale that sold out from one
        the project swept. Answering False when the clock it needs is missing
        is the safe way round -- it says "a buy", which the ledger can be
        checked against, rather than "swept", which nothing checks.
        """
        lt = self.terms.close_locktime
        if lt < 500_000_000:
            return height is not None and height > lt
        return now is not None and now > lt

    def closes_at(self, height=None, now=None):
        """The close as ONE moment, so that a height close and a time close can
        be compared with each other.

        Two sales closing an hour apart should sit next to each other on the
        board whichever way each of them names its close. Comparing the raw
        locktimes cannot do that: a height is a small number and a time is a
        large one, so every height close would sort ahead of every time close,
        including one that closed last year. A height is converted at the
        chain's target spacing, which makes it an estimate -- fine for an
        order, never for the answer to "has it closed?", which stays with
        `has_closed` and the chain's own rule.
        """
        lt = self.terms.close_locktime
        now = time.time() if now is None else now
        if lt >= 500_000_000:
            return float(lt)
        if height is None:
            return float("inf")
        return now + (lt - height) * BLOCK_SECONDS

    def close_is_height(self):
        return self.terms.close_locktime < 500_000_000

    def allocation_remaining(self, account, tier):
        return self.allowance_for(account, tier)

    def _lot_payment_atoms(self, lot):
        if lot.get("payment_atoms") is not None:
            return int(lot["payment_atoms"])
        return self.terms.cost_for(int(lot["token_atoms"]))

    def _lot_state(self, lot):
        st = lot.get("state")
        if st:
            return st
        if lot.get("claim_txid") or lot.get("distribution_id"):
            return LOT_DELIVERED
        if lot.get("rerest_txid"):
            return LOT_RETURNED
        if lot.get("reserve_txid"):
            return LOT_PAID
        return LOT_AWAITING

    def allowance_for(self, account, tier):
        """Payment atoms this account may still commit to THIS sale: its cap,
        less what it has committed and what its takes and Lightning orders on
        their way hold. Unrecognised order states fail closed and keep holding
        headroom until reaching a known terminal state."""
        if not tier.cap_atoms:
            return 0
        held = sum(int(t["payment_atoms"]) for t in self.takes
                   if t.get("account") == account and t.get("state") in TAKE_HOLDS)
        held_lots = sum(self._lot_payment_atoms(lot) for lot in self.lots
                        if lot.get("account") == account
                        and not lot.get("counted")
                        and self._lot_state(lot) not in LOT_TERMINAL)
        return max(0, tier.cap_atoms - self.allocations.get(account, 0) - held - held_lots)

    def plan_buy(self, account, tier, token_atoms=None, payment_atoms=None,
                 height=None, now=None, buyer_key=None):
        """Work out the exact purchase, or explain precisely why it cannot happen.

        Either ask for a number of tokens or offer an amount of payment; the
        other side is derived at the covenant's own ceiling price, because that
        is the arithmetic the leaf performs and quoting anything else would
        quote a purchase the chain rejects.
        """
        if not self.is_open(height=height, now=now):
            shown = CLOSED if (self.status in (LIVE, PARTIAL)
                               and self.has_closed(height=height, now=now)) else self.status
            raise SaleError("this sale is not open (%s)" % shown.replace("_", " "))
        position = None
        if self.capped:
            # The cap is the chain's: the allocation list in the sale's
            # address and the running total in its state. Levo's tiers chose
            # the list; they do not stand in front of it.
            if not buyer_key:
                raise SaleError("a capped sale sells only to the keys on its allocation list: "
                                "say which key buys (buyer_key)")
            import capped as CAP
            try:
                position = self.cov.position(buyer_key)
            except CAP.CappedError as e:
                raise SaleError(str(e))
        elif tier.cap_atoms <= 0:
            raise SaleError("your tier cannot buy; stake Sequence to reach a tier "
                            "with a cap")

        locked = self.locked_atoms
        if locked <= 0:
            raise SaleError("the sale holds no tokens")

        if token_atoms is None and payment_atoms is None:
            raise SaleError("ask for a token amount or offer a payment amount")
        if token_atoms is None:
            payment_atoms = _atoms(payment_atoms, "payment_atoms")
            # Most tokens obtainable without exceeding the offer, at ceil price.
            token_atoms = (payment_atoms * self.terms.price_den) // self.terms.price_num

        token_atoms = _atoms(token_atoms, "token_atoms")
        if token_atoms < self.terms.min_lot:
            raise SaleError("the minimum purchase is %s" % self.tokens(self.terms.min_lot))
        if token_atoms > locked:
            raise SaleError("only %s remain in this sale" % self.tokens(locked))

        remainder = locked - token_atoms
        if 0 < remainder < self.terms.min_lot:
            # The covenant refuses to leave dust behind, so the only valid buys
            # near the end are ones that clear the sale out.
            raise SaleError(
                "that would leave %s behind, below the sale's minimum purchase of %s; "
                "buy the remaining %s to clear the sale"
                % (self.tokens(remainder), self.tokens(self.terms.min_lot),
                   self.tokens(locked)))

        cost = self.terms.cost_for(token_atoms)

        if position is not None:
            left = self.cov.left_for(position)
            if token_atoms > left:
                raise CapExceeded(
                    "this key may buy %s more from this sale, and the covenant refuses a purchase "
                    "past it: the cap is in the sale's address, not Levo's ledger"
                    % self.tokens(left), self.terms.cost_for(left) if left >= self.terms.min_lot else 0)
            return BuyPlan(sale=self, account=account, token_atoms=token_atoms,
                           payment_atoms=cost, remainder_atoms=remainder,
                           covenant_input_index=0, position=position)

        allowance = self.allowance_for(account, tier)
        if cost > allowance:
            why = ("this purchase costs %s, but your %s tier can still put %s into "
                   "this sale" % (self.payment(cost), tier.name, self.payment(allowance)))
            if account == self.issuer_account:
                # The cap is Levo's allocation policy and it applies to whoever
                # is asking, the project included. Saying only that would be
                # misleading, though: the covenant has no per-buyer maximum,
                # and the project of all people can spend it directly.
                why += (". The cap is Levo's allocation policy, not the "
                        "covenant's: as this sale's project you can still buy "
                        "from it directly at the published price, in a "
                        "transaction Levo has no part in")
            raise CapExceeded(why, allowance)

        # The covenant is input 0 in every transaction Levo builds.
        return BuyPlan(sale=self, account=account, token_atoms=token_atoms,
                       payment_atoms=cost, remainder_atoms=remainder,
                       covenant_input_index=0)

    def record_purchase(self, account, payment_atoms, token_atoms, txid=None,
                        verified=None, at=None):
        """Write a purchase to the allocation ledger.

        The ledger is what the per-buyer cap is measured against. It only ever
        grows: a purchase that happened cannot be un-happened by a later call,
        and a caller cannot lower their own commitment. What the sale holds is
        the watcher's business, read from the chain.
        """
        payment_atoms = _atoms(payment_atoms, "payment_atoms")
        token_atoms = _atoms(token_atoms, "token_atoms")
        if payment_atoms <= 0 or token_atoms <= 0:
            raise SaleError("a purchase has a positive token amount and a positive payment")
        self.allocations[account] = self.allocations.get(account, 0) + payment_atoms
        entry = {"txid": (str(txid).lower() if txid else None),
                 "token_atoms": token_atoms, "payment_atoms": payment_atoms,
                 "at": int(at or time.time()), "verified": verified}
        self.purchases.setdefault(account, []).append(entry)
        if entry["txid"]:
            self.by_txid[entry["txid"]] = account
        return entry

    def rest_on(self, txid, vout, atoms):
        """Take this outpoint as where the covenant is resting, now.

        `confirm_lock` is the LISTING-time check: it refuses anything that is
        not the whole published allocation, because a sale that opens holding
        less than it advertises cannot deliver what it sold. This is the other
        case -- a sale already under way, read back off the chain -- where the
        remainder is smaller than the total by exactly what has sold, and
        insisting on the total would refuse every sale that has had a buyer.
        The recovery path (`levo rescue`) and the watcher both need this one.
        """
        atoms = _atoms(atoms, "atoms")
        if atoms <= 0:
            raise SaleError("a covenant resting on nothing is not resting")
        self.funding = dict(self.funding or {})
        self.funding.update({"txid": str(txid).lower(), "vout": int(vout),
                             "atoms": atoms})
        self.locked_atoms = atoms
        total = self.terms.total_atoms or atoms
        self.sold_atoms = max(0, total - atoms)
        self.status = LIVE if atoms >= total else PARTIAL
        return self.funding

    def recorded_by(self, txid):
        """Which account recorded this transaction against this sale, if any."""
        return self.by_txid.get(str(txid or "").lower())

    # --- takes from leaves (leaves.py) ---------------------------------------

    def take(self, take_id):
        take_id = str(take_id or "").lower()
        return next((t for t in self.takes if t.get("take") == take_id), None)

    def round_of(self, txid):
        """The takes Levo follows in the round `txid`, if it is one."""
        txid = str(txid or "").lower()
        return [t for t in self.takes if t.get("round") == txid]

    def note_take(self, take_id, account, token_atoms, payment_atoms, order, locked):
        """A take from leaves of this sale, named by the account it buys for."""
        take_id = str(take_id).lower()
        entry = {"take": take_id, "account": account, "token_atoms": int(token_atoms),
                 "payment_atoms": int(payment_atoms),
                 "order": {"txid": str(order["txid"]).lower(), "vout": int(order["vout"])},
                 "locked": int(locked), "state": TAKE_PENDING, "round": None, "input": None,
                 "block": None, "height": None, "reason": None, "at": int(time.time())}
        live = [t for t in self.takes if t.get("state") != TAKE_VOID]
        void = [t for t in self.takes if t.get("state") == TAKE_VOID][-MAX_VOID_TAKES:]
        if len(live) >= MAX_TAKES:
            raise SaleError("this sale follows %d takes from leaves already, which is as many as it keeps" % MAX_TAKES)
        self.takes = void + live + [entry]
        return entry

    def take_in_round(self, t, txid, k, filled=None):
        """The take's round is in the mempool, not in a block."""
        if t.get("state") == TAKE_CONFIRMED:
            self._take_uncount(t)
        t.update({"state": TAKE_IN_ROUND, "round": str(txid).lower(), "input": int(k), "block": None, "height": None,
                  "round_filled": filled})

    def take_pending(self, t, reason=None):
        if t.get("state") == TAKE_CONFIRMED:
            self._take_uncount(t)
        t.update({"state": TAKE_UNDONE if t.get("was_confirmed") else TAKE_PENDING, "block": None, "height": None,
                  "reason": reason})

    def take_confirmed(self, t, txid, k, block, height, filled=None):
        """The take's round is in the block `block` at `height` of the chain:
        the purchase counts against its buyer's allocation, recorded as a
        purchase made with the round's transaction."""
        txid = str(txid).lower()
        same = t.get("state") == TAKE_CONFIRMED and t.get("round") == txid and t.get("block") == block
        if same:
            return False
        if t.get("state") == TAKE_CONFIRMED:
            self._take_uncount(t)
        t.update({"state": TAKE_CONFIRMED, "round": txid, "input": int(k), "block": block, "height": int(height),
                  "reason": None, "was_confirmed": True, "round_filled": filled})
        entry = next((e for e in self.purchases.get(t["account"], []) if e.get("take") == t["take"]), None)
        if entry is None:
            self.allocations[t["account"]] = self.allocations.get(t["account"], 0) + int(t["payment_atoms"])
            self.purchases.setdefault(t["account"], []).append({
                "txid": txid, "take": t["take"], "input": int(k), "token_atoms": int(t["token_atoms"]),
                "payment_atoms": int(t["payment_atoms"]), "at": int(time.time()), "verified": True})
        else:
            if entry.get("undone"):
                self.allocations[t["account"]] = self.allocations.get(t["account"], 0) + int(t["payment_atoms"])
            entry.pop("undone", None)
            entry.update({"txid": txid, "input": int(k)})
        return True

    def take_undone(self, t):
        """The block the take's round was in left the chain: it counts no
        longer, and waits for its round to be mined again."""
        if t.get("state") != TAKE_CONFIRMED:
            return False
        self._take_uncount(t)
        t.update({"state": TAKE_UNDONE, "block": None, "height": None,
                  "reason": "its round's block left the chain; it counts again once the round is mined again"})
        return True

    def take_void(self, t, reason):
        if t.get("state") == TAKE_CONFIRMED:
            self._take_uncount(t)
        changed = t.get("state") != TAKE_VOID
        t.update({"state": TAKE_VOID, "reason": reason, "block": None, "height": None})
        return changed

    def _take_uncount(self, t):
        entry = next((e for e in self.purchases.get(t["account"], []) if e.get("take") == t["take"]), None)
        if entry is not None and not entry.get("undone"):
            entry["undone"] = True
            self.allocations[t["account"]] = max(0, self.allocations.get(t["account"], 0) - int(t["payment_atoms"]))

    # --- Lightning orders (lnsale.py) -----------------------------------------

    def check_lot_capacity(self, account):
        """Refuse a new Lightning order when this account or this sale already
        holds its full share of unpaid or active orders."""
        self._prune_lots()
        own_unpaid = sum(1 for x in self.lots
                         if x.get("account") == account and self._lot_state(x) == LOT_AWAITING)
        if own_unpaid >= MAX_UNPAID_LOTS_PER_ACCOUNT:
            raise SaleError("you already have %d unpaid Lightning invoices open on this sale; "
                            "pay one or let it expire before ordering another"
                            % MAX_UNPAID_LOTS_PER_ACCOUNT)
        all_unpaid = sum(1 for x in self.lots if self._lot_state(x) == LOT_AWAITING)
        if all_unpaid >= MAX_UNPAID_LOTS:
            raise SaleError("this sale already has %d unpaid Lightning invoices open; "
                            "try again once one is paid or expires" % MAX_UNPAID_LOTS)
        all_active = sum(1 for x in self.lots if self._lot_state(x) not in LOT_TERMINAL)
        if all_active >= MAX_LOTS:
            raise SaleError("this sale is already following %d active Lightning orders, "
                            "which is as many as it keeps at once" % MAX_LOTS)

    def _prune_lots(self):
        """Keep every non-terminal Lightning order intact, and bound finished
        records by dropping confirmed-void entries first, then stale-unconfirmed
        expired entries, and delivered entries last."""
        active = []
        delivered = []
        stale = []
        void = []
        for lot in self.lots:
            st = self._lot_state(lot)
            if st not in LOT_TERMINAL:
                active.append(lot)
            elif st == LOT_DELIVERED:
                delivered.append(lot)
            elif lot.get("stale_unconfirmed"):
                stale.append(lot)
            else:
                void.append(lot)
        keep_delivered = delivered[-MAX_DONE_LOTS:]
        room = max(0, MAX_DONE_LOTS - len(keep_delivered))
        keep_stale = stale[-room:] if room else []
        room_void = max(0, room - len(keep_stale))
        keep_void = void[-room_void:] if room_void else []
        self.lots = keep_void + keep_stale + keep_delivered + active

    def add_lot(self, lot):
        self._prune_lots()
        self.lots = self.lots + [lot]
        return lot

    def drop_pending_lot(self, pending_id):
        self.lots = [x for x in self.lots if x.get("pending_id") != pending_id]

    def update_lot(self, lot, state, fields=None, confirmed_by_receiver=False):
        """Move `lot` to `state`, recording its allocation and purchase entry
        once it reaches `delivered`."""
        changed = False
        if confirmed_by_receiver and lot.get("stale_unconfirmed"):
            lot.pop("stale_unconfirmed", None)
            changed = True
        for k, v in (fields or {}).items():
            if v is not None and lot.get(k) != v:
                lot[k] = v
                changed = True
        cur = self._lot_state(lot)
        if cur == LOT_DELIVERED:
            state = LOT_DELIVERED
        if state != cur or lot.get("state") != state:
            lot["state"] = state
            changed = True
        if lot.get("reserve_txid"):
            self.expect_remainder_at(lot["reserve_txid"], 1)
        if state == LOT_DELIVERED and not lot.get("counted"):
            self._record_lot_delivery(lot)
            changed = True
        if changed:
            self._prune_lots()
        return changed

    def _record_lot_delivery(self, lot):
        lot["counted"] = True
        acct = lot.get("account")
        if not acct:
            return
        h = lot.get("payment_hash")
        pay_atoms = self._lot_payment_atoms(lot)
        tok_atoms = int(lot["token_atoms"])
        txid = str(lot["claim_txid"]).lower() if lot.get("claim_txid") else None
        existing = next((e for e in self.purchases.get(acct, [])
                         if (h and e.get("payment_hash") == h)
                         or (txid and e.get("txid") == txid)), None)
        if existing is not None:
            if txid and not existing.get("txid"):
                existing["txid"] = txid
                self.by_txid[txid] = acct
            return
        self.allocations[acct] = self.allocations.get(acct, 0) + pay_atoms
        sats = int(lot.get("sats") or 0)
        entry = {
            "txid": txid,
            "payment_hash": h,
            "token_atoms": tok_atoms,
            "payment_atoms": pay_atoms,
            "sats": sats,
            "at": int(time.time()),
            "verified": True,
        }
        if self.terms.has_fee:
            treasury_atoms, fee_atoms = self.terms.split_payment(pay_atoms)
            entry["treasury_atoms"] = treasury_atoms
            entry["fee_atoms"] = fee_atoms
            if sats > 0:
                treasury_sats, fee_sats = self.terms.split_payment(sats)
                entry["treasury_sats"] = treasury_sats
                entry["fee_sats"] = fee_sats
        if lot.get("distribution_id"):
            entry["distribution_id"] = lot["distribution_id"]
        self.purchases.setdefault(acct, []).append(entry)
        if txid:
            self.by_txid[txid] = acct

    def index_purchases(self):
        """Rebuild the transaction index from the ledger, after a load."""
        self.by_txid = {e["txid"]: acct
                        for acct, entries in self.purchases.items()
                        for e in entries if e.get("txid")}

    def expect_remainder_at(self, txid, vout=1):
        """A purchase or Lightning reservation was made with this transaction;
        if it left a remainder, that remainder rests at remainder_vout(k) for
        a direct SELL buy (2k+1 for fee-free sales, 4k+2 for fee-split sales)
        or at 2k+1 for a Lightning RESERVE spend. The watcher checks the
        outpoint with the mempool included, so the sale moves the moment the
        transaction is broadcast."""
        if not txid:
            return
        cand = {"txid": str(txid).lower(), "vout": int(vout)}
        if cand not in self.candidates:
            self.candidates = (self.candidates + [cand])[-8:]

    def note_build(self, txid, account, token_atoms, payment_atoms, spends, capped=None):
        """Levo built this purchase, for this account, against this outpoint.

        The transaction id is known before anything is signed: a segwit id
        excludes the witness, and Levo assembles every input and output, so
        the buyer's signature changes nothing the id is made of. That is what
        lets a purchase be attributed without the buyer saying anything -- the
        watcher sees the treasury paid by a transaction it was told to expect,
        and records it against the account it was built for.

        The cap rests on this. Without it a buyer who built through Levo and
        never confirmed kept a commitment of nothing, and was planned another
        purchase the size of their whole cap as soon as the covenant re-rested.
        """
        txid = str(txid or "").lower()
        if not txid:
            return
        entry = {"txid": txid, "account": account,
                 "token_atoms": int(token_atoms), "payment_atoms": int(payment_atoms),
                 "spends": {"txid": str(spends["txid"]).lower(), "vout": int(spends["vout"])},
                 "at": int(time.time())}
        if capped is not None:
            # A capped sale's rest lands at a new address, the one this
            # purchase's state derives; the watcher follows it from here
            # rather than from an output-1 hint at the old address.
            entry["capped"] = dict(capped)
            kept = [b for b in self.builds if b.get("txid") != txid]
            self.builds = (kept + [entry])[-MAX_BUILDS:]
            return
        kept = [b for b in self.builds if b.get("txid") != txid]
        self.builds = (kept + [entry])[-MAX_BUILDS:]
        # And the watcher looks for its remainder at the covenant's remainder
        # output from now on, exactly as it does for a purchase recorded by hand.
        self.expect_remainder_at(txid, self.terms.remainder_vout(0))

    def forget_build(self, txid):
        txid = str(txid or "").lower()
        self.builds = [b for b in self.builds if b.get("txid") != txid]

    def note_reclaim(self, txid):
        """A reclaim was built with this transaction id. Once its output 0
        shows up holding the sale token, the sale is proven reclaimed."""
        if txid and str(txid).lower() not in self.reclaim_txids:
            self.reclaim_txids = (self.reclaim_txids + [str(txid).lower()])[-8:]

    def mark_ghost(self):
        """The lock was undone by a Bitcoin-driven reorg.

        Sequentia reorgs whenever its Bitcoin anchor does, so a funding output
        can be un-made after Levo has already shown the sale as live. When that
        happens the sale is not 'briefly unconfirmed', it is not funded at all:
        it is shown as not funded and stops being investable until the project
        locks tokens at the same address again. Purchases that spent the
        un-made output went with it, so the ledger they filled is cleared.
        """
        self.status = GHOST
        self.funding = None
        self.locked_atoms = 0
        self.sold_atoms = 0
        self.candidates = []
        self.builds = []           # built against an outpoint that no longer exists
        for t in self.takes:
            if t.get("state") != TAKE_VOID:
                t.update({"state": TAKE_VOID, "reason": "the sale's funding was undone by a reorg"})
        for lot in self.lots:
            lot.pop("counted", None)
            if self._lot_state(lot) not in LOT_VOID:
                lot["state"] = LOT_RETURNED
        self.allocations = {}
        if self.capped:
            # The purchases went with the funding, and so did their totals: a
            # sale locked again starts at its first address, every key at zero.
            self.cov.bought = [0] * len(self.cov.bought)
        for entries in self.purchases.values():
            for e in entries:
                e["voided"] = True

    def mark_sold_out(self):
        """The covenant emptied before the close. Only buys can do that."""
        self.locked_atoms = 0
        if self.terms.total_atoms:
            self.sold_atoms = self.terms.total_atoms
        self.status = SOLD_OUT

    def mark_emptied(self, reclaimed=False):
        """The covenant emptied after the close.

        After the close both leaves can spend it -- a buyer may still fill it,
        and the project may reclaim it -- so absence alone does not say which.
        `reclaimed` is set only on positive evidence that the project's reclaim
        landed; otherwise the sale is closed with nothing left, which is true
        either way, and `sold_atoms` stays at what was last observed.
        """
        self.locked_atoms = 0
        self.status = RECLAIMED if reclaimed else CLOSED

    # --- serialisation ------------------------------------------------------

    def shown_status(self, height=None, now=None):
        if self.status in (LIVE, PARTIAL) and self.has_closed(height=height, now=now):
            return CLOSED
        return self.status

    def to_json(self, height=None, now=None):
        return {
            "project_id": self.project_id,
            "issuer_account": self.issuer_account,
            "status": self.shown_status(height=height, now=now),
            "script_pubkey": self.script_pubkey,
            "terms": self.terms.to_json(),
            # The asset this sale settles in, as people read it. Sales here
            # settle in any priced asset, so the page cannot take one label
            # for all of them.
            "payment": {"asset": self.terms.payment_asset, "label": self.payment_label,
                        "decimals": self.payment_decimals},
            "funding": self.funding,
            "locked_atoms": atoms_out(self.locked_atoms),
            "sold_atoms": atoms_out(self.sold_atoms),
            # Only purchases whose treasury payment this Levo actually checked
            # on chain. An entry it could not check is still recorded -- it may
            # be perfectly real, and refusing it would cost the buyer their own
            # headroom -- but a figure printed on a public page as "buyers"
            # should not be one anybody can raise by recording something
            # nobody verified.
            "buyers": len({a for a, rows in self.purchases.items()
                           if any(e.get("verified") is True and not e.get("undone") and not e.get("voided")
                                  for e in rows)}),
            # Takes from leaves, by where they stand: only `confirmed` ones
            # are purchases counted against a cap.
            "takes": {st: sum(1 for t in self.takes if t.get("state") == st)
                      for st in (TAKE_PENDING, TAKE_IN_ROUND, TAKE_CONFIRMED, TAKE_UNDONE, TAKE_VOID)},
            "reclaim_txids": list(self.reclaim_txids),
            "strays": list(self.strays),
            "created_at": self.created_at,
            **({"capped": self.capped_json()} if self.capped else {}),
        }

    def capped_json(self):
        """A capped sale's allocation list with each key's running total, as
        the coin's state holds it, and what binds: the chain."""
        cov = self.cov
        return {"enforced_by": "consensus", "state_root": cov.root(),
                "funding_script_pubkey": cov.first_spk_hex,
                "allocations": [{"key": k, "cap_atoms": atoms_out(c), "bought_atoms": atoms_out(b)}
                                for k, c, b in zip(cov.keys, cov.caps, cov.bought)]}


def _atoms(v, name):
    """An atom count from JSON: an int, or a decimal string for counts that
    JavaScript cannot carry as a number."""
    if isinstance(v, bool):
        raise SaleError("%s must be a whole number of atoms" % name)
    if isinstance(v, int):
        return v
    if isinstance(v, str) and WHOLE_NUMBER.match(v.strip()):
        return int(v.strip())
    if isinstance(v, float) and v.is_integer():
        return int(v)
    raise SaleError("%s must be a whole number of atoms" % name)


class BuyPlan:
    """Exactly what the buyer's transaction must contain.

    Levo signs nothing. A plan is the set of constraints the covenant will
    check; `tx.build_buy` turns it into an unsigned transaction the buyer's
    wallet completes, and the plan itself is returned so a buyer can verify,
    before signing, that the outputs are the ones the published terms imply.
    """

    def __init__(self, sale, account, token_atoms, payment_atoms,
                 remainder_atoms, covenant_input_index=0, position=None):
        self.position = position
        self.sale = sale
        self.account = account
        self.token_atoms = token_atoms
        self.payment_atoms = payment_atoms
        self.treasury_atoms, self.fee_atoms = sale.terms.split_payment(payment_atoms)
        self.remainder_atoms = remainder_atoms
        self.k = covenant_input_index

    def to_json(self):
        t = self.sale.terms
        outputs = [{
            "index": t.treasury_vout(self.k),
            "role": "treasury payment",
            "asset": t.payment_asset,
            "min_atoms": atoms_out(self.treasury_atoms),
            "script_pubkey": t.treasury_spk.hex(),
            "why": "the sell leaf checks this output pays the project at least "
                   "its share of the ceiling price for what you take"
                   if t.has_fee else
                   "the sell leaf checks this output pays the project at least "
                   "the ceiling price for what you take",
        }]
        if self.position is not None:
            return self._capped_json(outputs)
        if self.remainder_atoms:
            outputs.append({
                "index": t.remainder_vout(self.k),
                "role": "unsold remainder, re-rested",
                "asset": t.token_asset,
                "exact_atoms": atoms_out(self.remainder_atoms),
                "script_pubkey": self.sale.script_pubkey,
                "why": "the leaf requires the remainder to return to the "
                       "identical covenant, so the sale keeps resting",
            })
        if self.fee_atoms > 0:
            outputs.append({
                "index": t.fee_vout(self.k),
                "role": "platform fee",
                "asset": t.payment_asset,
                "min_atoms": atoms_out(self.fee_atoms),
                "script_pubkey": t.fee_spk.hex(),
                "why": "the sell leaf checks this output pays the platform fee "
                       "collector its share of the purchase price",
            })
        if t.has_fee:
            token_slot_note = (
                "the tokens you bought; put them at any output the covenant does not "
                "check (index %d, or index %d or later)"
                % (4 * self.k, 4 * self.k + 4)
            )
            if not self.remainder_atoms and self.fee_atoms > 0:
                token_slot_note += (
                    "; on a full buy with a platform fee, output %d must be an explicit "
                    "non-token output before the fee at output %d"
                    % (t.remainder_vout(self.k), t.fee_vout(self.k))
                )
        else:
            token_slot_note = (
                "the tokens you bought; put them at any output the covenant does not "
                "check (index %d or later)"
                % (2 * self.k + 2)
            )
        out = {
            "sale": self.sale.project_id,
            "buyer": self.account,
            "token_atoms": atoms_out(self.token_atoms),
            "payment_atoms": atoms_out(self.payment_atoms),
            "remainder_atoms": atoms_out(self.remainder_atoms),
            "covenant": {
                "input_index": self.k,
                "outpoint": self.sale.funding,
                "script_pubkey": self.sale.script_pubkey,
                "witness": [w.hex() if isinstance(w, (bytes, bytearray)) else w
                            for w in self.sale.cov.sell_witness()],
                "note": "the sell leaf needs no signature and no witness data "
                        "beyond the leaf and its control block",
            },
            "required_outputs": outputs,
            "your_tokens": {
                "asset": t.token_asset,
                "atoms": self.token_atoms,
                "why": token_slot_note,
            },
        }
        if t.has_fee:
            out["treasury_atoms"] = atoms_out(self.treasury_atoms)
            out["fee_atoms"] = atoms_out(self.fee_atoms)
            out["fee_bps"] = t.fee_bps
        return out

    def _capped_json(self, outputs):
        t = self.sale.terms
        cov = self.sale.cov
        if self.remainder_atoms:
            nxt = cov.after(self.position, self.token_atoms)
            outputs.append({
                "index": 2 * self.k + 1,
                "role": "unsold remainder, re-rested in the next state",
                "asset": t.token_asset,
                "exact_atoms": atoms_out(self.remainder_atoms),
                "script_pubkey": cov.spk(nxt).hex(),
                "why": "the program requires the rest at the sale's address for the state in "
                       "which only your running total has grown by this purchase",
            })
        return {
            "sale": self.sale.project_id,
            "buyer": self.account,
            "token_atoms": atoms_out(self.token_atoms),
            "payment_atoms": atoms_out(self.payment_atoms),
            "remainder_atoms": atoms_out(self.remainder_atoms),
            "covenant": {
                "kind": "capped",
                "input_index": self.k,
                "outpoint": self.sale.funding,
                "script_pubkey": self.sale.script_pubkey,
                "buyer_key": cov.keys[self.position],
                "position": self.position,
                "cap_atoms": atoms_out(cov.caps[self.position]),
                "bought_atoms": atoms_out(cov.bought[self.position]),
                "note": "the buyer's key signs the whole purchase; the program checks the key is "
                        "on the allocation list and its running total stays within its cap",
            },
            "required_outputs": outputs,
            "your_tokens": {
                "asset": t.token_asset,
                "atoms": self.token_atoms,
                "why": "the tokens you bought; put them at any output the covenant does not "
                       "check (index 2 or later)",
            },
        }
