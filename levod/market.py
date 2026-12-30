"""The Levo marketplace: projects, listings, and the rules around a sale.

This is the layer that decides who may do what. The rules it enforces are:

  * Only a tier that may list can create a project. Listing is the one action
    Levo gates on tier rather than merely sizing by it.
  * A project is a draft until its tokens are locked and the lock verifies
    against the terms. Levo will not display an unlocked sale as investable.
  * Every purchase is planned against the buyer's remaining allowance for that
    sale, and the ledger of what each account has committed is kept here.

Everything below this layer is chain truth; everything at this layer is Levo
policy. Keeping that boundary sharp is what lets the documentation say exactly
which promises survive Levo going away.
"""

import http.client
import ipaddress
import json
import os
import secrets
import socket
import ssl
import unicodedata
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse, urlsplit

import address as ADDR
import auth as AUTH
import capped as CAP
import covenant as C
import leaves as LV
import lnsale as LN
import registry as REG
import rpc as RPCMOD
import sale as S
import tx as TX
import units as U


def _log_error(message):
    """One line per line, with the syslog priority systemd reads."""
    for line in str(message).rstrip().splitlines() or [""]:
        sys.stderr.write("<3>levod %s\n" % line)


def _direct_purchase_allowed(sale):
    """A sale that vests sells only through its receiver: its address has no
    SELL leaf, so a direct purchase would build a spend the chain refuses."""
    if not getattr(sale, "capped", False) and getattr(sale.cov, "sell_leaf", 1) is None:
        raise PlatformError(LN.NO_DIRECT_PURCHASE)


class PlatformError(ValueError):
    pass


class NotAuthorised(PlatformError):
    pass


class NotFound(PlatformError):
    pass


class NotYetSeen(PlatformError):
    """The node has not seen the transaction yet: not a refusal, a wait."""


SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]\Z")
TXID_RE = re.compile(r"^[0-9a-f]{64}\Z")
ASSET_RE = re.compile(r"^[0-9a-fA-F]{64}\Z")
MAX_LINKS = 8
MAX_INPUTS = 32                  # more than any wallet needs for one purchase
ADDR_HEX = re.compile(r"^[0-9a-f]{64}\Z")
# How many of a claimed purchase's outputs are looked at when asking whether
# the node has ever heard of it. A buy pays the treasury, re-rests the
# remainder, and delivers the buyer's tokens, so anything real is in the first
# few.
OUTPUTS_LOOKED_AT = 4
# Measured against the builder's own vsize for a buy (one covenant input, the
# treasury credit, the remainder, the buyer's tokens, change and the fee) and
# for a reclaim, rounded up so an advised fee is never under the relay floor.
BUY_BASE_VSIZE = 490
BUY_FEE_SPLIT_BASE_VSIZE = 720
RECLAIM_BASE_VSIZE = 300
PER_INPUT_VSIZE = 70

SALE_FILTERS = ("all", "open", "draft", "finished")
SALE_SORTS = ("new", "closing", "progress")
# A hidden listing is off the board for everyone. An operator has to be able to
# find one again, or hiding something is a decision nobody can revisit.
OPERATOR_STATUSES = ("hidden",)
DEFAULT_PAGE = 50                # listings a request returns when it asks for no size
MAX_PAGE = 200                   # the most one request will return
MAX_STRAYS_KEPT = 20             # foreign outputs kept when a state file is read
PURCHASES_SHOWN = 20             # purchases carried inline with a position
MAX_PURCHASES_PER_ACCOUNT = 64   # ledger entries one account keeps per sale
MAX_DRAFTS = 3                   # unfunded listings one account may hold at once
DEFAULT_PAYMENT_ASSET = "2a515539da5e6a60caa7766ecd65bac0c10d15717ddd2088844ba58f4d04b9de"
# The node's dust rate, in reference units per kvB. It is compiled into the
# node (DUST_RELAY_TX_FEE) rather than reported over RPC, and only a debug
# option changes it, so a deployment that runs against a node built otherwise
# sets this to match.
DUST_RELAY_UNITS_PER_KVB = int(os.environ.get("LEVOD_DUST_RELAY") or 100)

# Bounds on levod's calls to a project's Lightning receiver.
RECEIVER_TIMEOUT = 10
MAX_RECEIVER_ANSWER = 65_536
WATCHER_RECEIVER_TIMEOUT = 2.0
WATCHER_SALE_LOT_BUDGET = 3.0
WATCHER_TOTAL_LOT_BUDGET = 8.0
RECEIVER_BACKOFF_BASE = 5.0
RECEIVER_BACKOFF_MAX = 600.0
UNREACHABLE_UNPAID_GRACE = 1800

# Special-purpose IPv4 and IPv6 blocks a remote receiver address may never
# resolve to unless explicitly allowlisted by the operator in
# LEVOD_LOCAL_RECEIVERS.
_BLOCKED_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.88.99.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "::/128",
    "::1/128",
    "::/96",
    "64:ff9b::/96",
    "64:ff9b:1::/48",
    "100::/64",
    "2001::/32",
    "2001:2::/48",
    "2001:10::/28",
    "2001:20::/28",
    "2001:db8::/32",
    "2002::/16",
    "fc00::/7",
    "fe80::/10",
    "fec0::/10",
    "ff00::/8",
))


def _is_public_ip(raw_ip):
    """Whether `raw_ip` is a global unicast address safe for levod to dial."""
    text = str(raw_ip or "").strip()
    if "%" in text:
        return False
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None) is not None:
        addr = addr.ipv4_mapped
    if (not addr.is_global or addr.is_private or addr.is_loopback
            or addr.is_link_local or addr.is_multicast
            or addr.is_reserved or addr.is_unspecified):
        return False
    return not any(addr in net for net in _BLOCKED_NETWORKS)


def parse_local_receivers(raw):
    """Normalise an operator allowlist of local/co-hosted receiver URLs."""
    if not raw:
        return set()
    if isinstance(raw, str):
        items = [u for u in re.split(r"[,\s]+", raw.strip()) if u]
    else:
        items = [str(u).strip() for u in raw if str(u).strip()]
    return {LN._check_receiver_url_syntax(u) for u in items}


def _connect_pinned(targets, deadline, opened_socks, sock_lock):
    last_err = None
    for af, socktype, proto, sockaddr in targets:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise socket.timeout("timed out")
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            with sock_lock:
                opened_socks.append(sock)
            sock.settimeout(rem)
            sock.connect(sockaddr)
            return sock
        except OSError as e:
            last_err = e
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    raise last_err or OSError("could not connect to the receiver")


def _read_bounded(stream, limit, deadline):
    """Read at most `limit` bytes from `stream` against one wall-clock
    `deadline`, so a peer dripping one byte per read cannot stretch a per-read
    socket timeout across thousands of reads."""
    chunks = []
    total = 0
    while total < limit:
        if time.monotonic() >= deadline:
            raise socket.timeout("timed out")
        want = min(8192, limit - total)
        piece = stream.read(want)
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
    if time.monotonic() >= deadline and total < limit:
        raise socket.timeout("timed out")
    return b"".join(chunks)


def _abort_sockets(opened_socks, sock_lock):
    with sock_lock:
        socks = list(opened_socks)
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            s.close()
        except OSError:
            pass


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, expected_host, expected_port, targets, deadline,
                 opened_socks, sock_lock, **kw):
        super().__init__(host, **kw)
        self._expected = (expected_host, expected_port)
        self._targets = targets
        self._deadline = deadline
        self._opened_socks = opened_socks
        self._sock_lock = sock_lock

    def connect(self):
        if ((self.host or "").lower().strip("[]"), int(self.port)) != self._expected:
            raise PlatformError("the project's receiver redirected to another host, which Levo refuses")
        self.sock = _connect_pinned(self._targets, self._deadline,
                                    self._opened_socks, self._sock_lock)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, expected_host, expected_port, targets, deadline,
                 opened_socks, sock_lock, tls_context=None, **kw):
        ctx = tls_context or ssl.create_default_context()
        kw["context"] = ctx
        super().__init__(host, **kw)
        self._expected = (expected_host, expected_port)
        self._targets = targets
        self._deadline = deadline
        self._opened_socks = opened_socks
        self._sock_lock = sock_lock
        self._tls_context = ctx

    def connect(self):
        if ((self.host or "").lower().strip("[]"), int(self.port)) != self._expected:
            raise PlatformError("the project's receiver redirected to another host, which Levo refuses")
        raw = _connect_pinned(self._targets, self._deadline,
                              self._opened_socks, self._sock_lock)
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            try:
                raw.close()
            except OSError:
                pass
            raise socket.timeout("timed out")
        raw.settimeout(rem)
        server_host = (self.host or "").strip("[]")
        try:
            wrapped = self._tls_context.wrap_socket(raw, server_hostname=server_host)
            with self._sock_lock:
                self._opened_socks.append(wrapped)
            self.sock = wrapped
        except Exception:
            try:
                raw.close()
            except OSError:
                pass
            raise


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, expected_host, expected_port, targets, deadline,
                 opened_socks, sock_lock):
        super().__init__()
        self._expected_host = expected_host
        self._expected_port = expected_port
        self._targets = targets
        self._deadline = deadline
        self._opened_socks = opened_socks
        self._sock_lock = sock_lock

    def http_open(self, req):
        return self.do_open(
            lambda host, **kw: _PinnedHTTPConnection(
                host, self._expected_host, self._expected_port, self._targets,
                self._deadline, self._opened_socks, self._sock_lock, **kw),
            req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, expected_host, expected_port, targets, deadline,
                 opened_socks, sock_lock, context=None):
        ctx = context or ssl.create_default_context()
        super().__init__(context=ctx)
        self._expected_host = expected_host
        self._expected_port = expected_port
        self._targets = targets
        self._deadline = deadline
        self._opened_socks = opened_socks
        self._sock_lock = sock_lock
        self._ctx = ctx

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: _PinnedHTTPSConnection(
                host, self._expected_host, self._expected_port, self._targets,
                self._deadline, self._opened_socks, self._sock_lock,
                tls_context=self._ctx, **kw),
            req)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise PlatformError("the project's receiver redirected the request (HTTP %d), "
                            "which Levo does not follow" % code)


def _funding_or_none(value, slug):
    """A sale's funding as it comes off the disk: an object naming an outpoint,
    or nothing at all.

    Anything else is refused rather than loaded. A damaged value here loads
    cleanly and then breaks every save -- `dict("f0f0:1")` raises -- so the
    ledger stops reaching the disk while the store still reports itself
    writable, which is the one failure an operator has no way to see.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("the sale %r has a funding that is not an object" % slug)
    txid = str(value.get("txid") or "")
    if not TXID_RE.match(txid):
        raise ValueError("the sale %r has a funding with no valid txid" % slug)
    vout = value.get("vout")
    if isinstance(vout, bool) or not isinstance(vout, int) or vout < 0:
        raise ValueError("the sale %r has a funding with no output index" % slug)
    return dict(value)


def _txid_or_none(value):
    """A transaction id, or nothing. Anything else is a refusal: a field that
    silently keeps a typo is a link that goes nowhere."""
    text = str(value or "").strip().lower()
    if not text:
        return None
    if not TXID_RE.match(text):
        raise PlatformError("the issuance transaction must be the 64-hex id of the "
                            "transaction that issued the token, or left empty")
    return text


def validate_links(links):
    """A short map of label to absolute http(s) URL, or a refusal.

    Links are rendered as anchors on a public page, so anything that is not a
    web URL is refused here rather than trusted later.
    """
    if links is None:
        return {}
    if not isinstance(links, dict):
        raise PlatformError("links must be an object of label: URL")
    out = {}
    for k, v in links.items():
        label = _printable(str(k), "link label")
        if "\n" in label or "\t" in label:
            raise PlatformError("a link label is one line")
        label = label.strip()
        if not label or len(label) > 24:
            raise PlatformError("each link label is 1 to 24 characters")
        if not isinstance(v, str):
            raise PlatformError("link %r must be a URL" % label)
        url = v.strip()
        if not url:
            continue
        if len(url) > 200:
            raise PlatformError("link %r is longer than 200 characters" % label)
        # A URL is one token: no spaces, no line breaks, nothing invisible.
        # A link carrying a right-to-left override reads as a different address
        # than it goes to, and one carrying a space is simply broken.
        #
        # `_printable` is called for its refusal, not for its answer: it
        # normalises, and a URL that merely arrived in another normalisation
        # form is a URL, not a fault -- comparing against the normalised copy
        # refused `café` with a decomposed accent for three things it had not
        # done. The submitted bytes are what is kept, because normalising a
        # percent-encoded path can point a link somewhere else.
        _printable(url, "link %r" % label)
        if any(c.isspace() for c in url):
            raise PlatformError(
                "link %r must be a single URL with no spaces or line breaks "
                "in it" % label)
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise PlatformError("link %r must be an http or https URL" % label)
        if label in out:
            # Two labels that differ only in the spaces around them are one
            # label after stripping, and the second silently replaced the
            # first -- a hand-written listing file lost a link with no error.
            raise PlatformError(
                "link %r is given twice; each label appears once" % label)
        if "@" in parsed.netloc:
            # `https://sequentia.example@evil.test/` reads as one site and goes
            # to another. Nothing legitimate on a public page needs it.
            raise PlatformError(
                "link %r puts a name before the @ in its address, which reads "
                "as one site and goes to another" % label)
        out[label] = url
    if len(out) > MAX_LINKS:
        raise PlatformError("a project carries at most %d links" % MAX_LINKS)
    return out


# Characters that are not text, whatever a font does with them.
#
# A listing's words are printed in three places that read them differently: a
# web page, a terminal (`levo sales`), and the journal. A control character is
# a command in the second, a right-to-left override reverses a name against the
# amount beside it in the first, and a string of zero-width characters is a
# listing with no visible name at all. None of them can be part of a project's
# name, so they are refused at the door rather than escaped in three places.
BIDI_AND_INVISIBLE = (
    "\u200b\u200c\u200d\u200e\u200f"     # zero width, LRM/RLM
    "\u202a\u202b\u202c\u202d\u202e"     # the bidi embedding overrides
    "\u2066\u2067\u2068\u2069"            # the isolates
    "\ufeff"                                # a zero-width no-break space
)
# Characters that ARE letters or symbols by category and draw nothing at all.
BLANK_GLYPHS = "\u3164\uffa0\u2800\u115f\u1160\u17b4\u17b5"


def _printable(v, name, strict=True):
    """The same text with nothing in it that is not text, or a refusal.

    A property, not a list. The first version named fifteen code points, and
    Unicode has dozens more that render as nothing -- word joiners, the Arabic
    letter mark, the Mongolian vowel separator, interlinear annotation marks --
    so the test is the character's own CATEGORY: a format, control, surrogate
    or private-use character is not text here whatever its number.
    """
    v = unicodedata.normalize("NFC", v)
    bad = [c for c in v
           if unicodedata.category(c) in ("Cf", "Cc", "Cs", "Co", "Cn")
           and c not in "\n\t"]
    if bad and not strict:
        # Prose is pasted from word processors, and a soft hyphen or a word
        # joiner in a paragraph is a paste rather than a defacement. Dropping
        # them changes nothing a reader sees; refusing would cost a lister
        # their listing over a character they cannot see either.
        return "".join(c for c in v if c not in bad)
    if bad:
        raise PlatformError(
            "the %s carries characters that are not text (%s). A name is read "
            "on a web page, in a terminal and in a log, and these mean "
            "different things in each"
            % (name, ", ".join(sorted({"U+%04X" % ord(c) for c in bad}))))
    return v


def _inks(v):
    """Whether any of this actually marks the page.

    Refusing the format characters is not enough on its own: U+3164 HANGUL
    FILLER and U+2800 BRAILLE PATTERN BLANK are ordinary letters and symbols by
    category and draw nothing at all, so a name made of them is a board row
    with no name on it.
    """
    return any(not c.isspace()
               and unicodedata.category(c) not in ("Cf", "Cc", "Cs", "Co", "Cn", "Zs")
               and c not in BLANK_GLYPHS
               for c in v)


def _text(v, name, limit, required=False, oneline=False, must_ink=False):
    """A field a person typed, as text this platform will print anywhere.

    `oneline` is for the fields that appear in a row: a name with a line break
    in it is a board row that pushes everything below it down, and a terminal
    row that reads as two listings.
    """
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise PlatformError("%s must be text" % name)
    v = _printable(v, name, strict=oneline or must_ink)
    if oneline and ("\n" in v or "\t" in v):
        raise PlatformError("the %s is one line: it cannot contain a line "
                            "break or a tab" % name)
    v = v.strip()
    if required and not v:
        raise PlatformError("a project needs a %s" % name)
    if must_ink and v and not _inks(v):
        raise PlatformError(
            "the %s has nothing visible in it: every character in it draws "
            "nothing, so the listing would show a blank where its %s should be"
            % (name, name))
    if must_ink and v:
        # A name is what a listing is found and told apart by. Two rules
        # follow from that, both aimed at a listing dressed up as another.
        # A word that mixes Latin letters with Cyrillic or Greek ones is the
        # look-alike trick -- "Hеlios" with a Cyrillic е reads as "Helios" and
        # is a different string -- so the word is refused, naming the letter.
        # A name in one script, any script, is fine. And a name needs at
        # least two letters or digits: one character, or a row of emoji, is
        # not a name a person can search for or say.
        clash = _mixed_script_word(v)
        if clash:
            word, ch = clash
            raise PlatformError(
                "the %s mixes alphabets inside one word: %r in %r is %s. A word "
                "in one alphabet reads as itself; one that mixes them reads as "
                "another listing's name"
                % (name, ch, word, unicodedata.name(ch, "an unnamed letter").lower()))
        if sum(1 for ch in v if ch.isalnum()) < 2:
            raise PlatformError("the %s needs at least two letters or digits" % name)
    if len(v) > limit:
        raise PlatformError("the %s is limited to %d characters" % (name, limit))
    return v


def _mixed_script_word(text):
    """The first word that mixes Latin letters with Cyrillic or Greek ones,
    as (word, the first letter from the other alphabet), or None."""
    for word in text.split():
        scripts = {}
        for ch in word:
            if not ch.isalpha():
                continue
            label = unicodedata.name(ch, "")
            for script in ("LATIN", "CYRILLIC", "GREEK"):
                if label.startswith(script):
                    scripts.setdefault(script, ch)
        if "LATIN" in scripts and ("CYRILLIC" in scripts or "GREEK" in scripts):
            other = scripts.get("CYRILLIC") or scripts.get("GREEK")
            return word, other
    return None


def _whole(v):
    """A whole number given as an int or as a string of digits, or None.

    Every count the API takes is accepted either way -- an atom count has to
    be, and an index or a place count is the same shape to a client -- so a
    body that sends "0" where the form sends 0 is not refused for it.
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"[0-9]+", v.strip()):
        return int(v.strip())
    return None


def _decimals(v):
    if v is None:
        return 8
    v = _whole(v)
    if v is None or not 0 <= v <= 8:
        raise PlatformError("decimals is the number of decimal places the token "
                            "is shown with, 0 to 8")
    return v


def last_changed(project):
    """When a project's page last changed, for a crawler: the latest of its
    listing, its last edit, its last flag and its last recorded purchase. A
    sale that sold this morning has a page that says so, whatever day it was
    listed."""
    stamps = [getattr(project, "created_at", None), getattr(project, "updated_at", None),
              getattr(project, "flagged_at", None)]
    sale = getattr(project, "sale", None)
    for entries in (getattr(sale, "purchases", None) or {}).values():
        for e in entries:
            stamps.append(e.get("at"))
    stamps = [int(s) for s in stamps if s]
    return max(stamps) if stamps else None


class Project:
    """A listing: what it is, who runs it, and the sale attached to it."""

    def __init__(self, slug, name, ticker, summary, description, issuer_account,
                 links=None, created_at=None, decimals=8, issuance_txid=None):
        if not isinstance(slug, str) or not SLUG_RE.match(slug or ""):
            raise PlatformError("the page name must be 3 to 40 lowercase letters, "
                                "digits or hyphens, starting and ending with a "
                                "letter or digit")
        if not isinstance(ticker, str) or not re.match(r"^[A-Z0-9]{2,12}$", ticker or ""):
            raise PlatformError("the ticker must be 2 to 12 uppercase letters or digits")
        self.slug = slug
        self.name = _text(name, "name", 80, required=True, oneline=True, must_ink=True)
        self.ticker = ticker
        self.summary = _text(summary, "summary", 200, oneline=True)
        self.description = _text(description, "description", 8000)
        self.issuer_account = issuer_account
        self.links = validate_links(links)
        self.decimals = _decimals(decimals)
        # The transaction that issued the token, if the project names one. It
        # is metadata rather than a term: the covenant never sees it, and it is
        # published so a reader can look the issuance up themselves. Levo does
        # not verify it -- a node without a transaction index cannot fetch a
        # confirmed transaction at all -- and the page says so.
        self.issuance_txid = _txid_or_none(issuance_txid)
        self.created_at = created_at or int(time.time())
        self.updated_at = None
        self.sale = None
        # Set by whoever runs this Levo, never by the project. A listing that
        # turns out to be a fraud has to be able to stop being advertised
        # without anybody editing a state file by hand -- and the sale itself
        # carries on regardless, because it is a covenant on a public chain
        # and Levo has no power over it.
        self.hidden = False
        self.flagged_by = None            # the operator who last hid or noticed it
        self.flagged_at = None
        self.notice = None
        # What a registry said about this project's token when it was listed.
        # An empty answer means nothing was asked, which is not the same as an
        # asset that is not registered.
        self.registry = {}

    def update(self, meta):
        """Change what a project says about itself. The terms and the page
        name are not here: they are the sale, and the sale is the address."""
        if not isinstance(meta, dict):
            raise PlatformError("send the fields to change as an object")
        if "name" in meta:
            self.name = _text(meta.get("name"), "name", 80, required=True,
                              oneline=True, must_ink=True)
        if "summary" in meta:
            self.summary = _text(meta.get("summary"), "summary", 200, oneline=True)
        if "description" in meta:
            self.description = _text(meta.get("description"), "description", 8000)
        if "links" in meta:
            self.links = validate_links(meta.get("links"))
        if "issuance_txid" in meta:
            self.issuance_txid = _txid_or_none(meta.get("issuance_txid"))
        if "decimals" in meta and _decimals(meta.get("decimals")) != self.decimals:
            # Every amount in the terms is in atoms, and the decimals are how
            # they are read: the same 100000000000 is 1,000 tokens at eight
            # decimals and 1,000,000,000 at two. Changing them after a sale
            # exists reprices the whole page without touching a single number
            # the covenant sees, so it is not an edit -- it is a different
            # sale. A draft can be withdrawn and listed again in a moment.
            raise PlatformError(
                "the token's decimals cannot change once a sale exists: every "
                "amount in its terms is in atoms, and the decimals are how those "
                "amounts are read, so changing them would reprice the sale "
                "without changing the covenant. Withdraw this listing and list "
                "it again")
        self.updated_at = int(time.time())

    def to_json(self, height=None, now=None):
        return {
            "slug": self.slug,
            "name": self.name,
            "ticker": self.ticker,
            "summary": self.summary,
            "description": self.description,
            "issuer_account": self.issuer_account,
            "links": dict(self.links),
            "decimals": self.decimals,
            "updated_at": self.updated_at,
            "issuance_txid": self.issuance_txid,
            "registry": dict(self.registry or {}),
            "created_at": self.created_at,
            "hidden": self.hidden,
            "flagged_by": self.flagged_by,
            "flagged_at": self.flagged_at,
            "notice": self.notice,
            "sale": self.sale.to_json(height=height, now=now) if self.sale else None,
        }


class Platform:
    def __init__(self, store, stake_reader, rails=None, rpc=None, hrp="tb",
                 payment_asset=None, payment_label=None, stake_label="SEQ",
                 on_stale=None, operators=(), payment_decimals=8,
                 registry_url=None, leaf_operator=None, local_receivers=(),
                 resolver=None, receiver_timeout=RECEIVER_TIMEOUT,
                 ssl_context=None, unpaid_grace_seconds=UNREACHABLE_UNPAID_GRACE,
                 watcher_receiver_timeout=WATCHER_RECEIVER_TIMEOUT,
                 watcher_sale_lot_budget=WATCHER_SALE_LOT_BUDGET,
                 watcher_total_lot_budget=WATCHER_TOTAL_LOT_BUDGET,
                 fee_bps=0, fee_address=None, fee_network=None):
        self.store = store
        self.stake = stake_reader
        self.rails = rails
        self.rpc = rpc
        # Either the prefix itself or something that answers with it. A levod
        # whose node was down at startup does not know its chain yet, and the
        # answer must not be frozen at that moment.
        self._hrp = hrp
        self._fee_network = fee_network
        self.fee_bps = int(fee_bps or 0)
        if not 0 <= self.fee_bps < C.FEE_BPS_DENOM:
            raise ValueError("fee_bps must be between 0 and %d" % (C.FEE_BPS_DENOM - 1))
        self._fee_address = (str(fee_address).strip() if fee_address else None) or None
        if self.fee_bps > 0 and not self._fee_address:
            raise ValueError("fee_address is required when fee_bps is non-zero")
        if self.fee_bps > 0 and self._fee_address.lower() == ADDR.STAKER_FEE_DRIP_ALIAS:
            net_src = self._fee_network if self._fee_network is not None else self._hrp
            if not callable(net_src):
                ADDR.resolve_fee_address(self._fee_address, net_src)
        self.payment_asset = (payment_asset or (rails.payment_asset if rails else None)
                              or DEFAULT_PAYMENT_ASSET).lower()
        self.payment_label = payment_label or (rails.payment_label if rails else None) or "USDX"
        # How many places the payment asset divides into. Every message that
        # quotes a price or a cap reads atoms through it.
        self.payment_decimals = int(8 if payment_decimals is None else payment_decimals)
        self.stake_label = stake_label
        # Accounts that may flag or hide a listing on this Levo. Empty by
        # default: nobody has that power unless the operator grants it to a
        # named key.
        self.operators = {str(a).lower() for a in (operators or ()) if a}
        # A registry maps asset ids to the contracts committed at their
        # issuance. Levo asks one, when it has one, to check what a project
        # says about its own token -- and never to decide whether a token may
        # be sold: an unregistered asset is an ordinary asset, and a registry
        # that is down must not stop a listing.
        self.registry_url = registry_url
        # The leaf operator whose rounds fill sales for buyers paying from
        # leaves (leaves.py), when this Levo follows one: its answers say which
        # buyer took which share of a round, which the chain cannot.
        self.leaf_operator = leaf_operator
        # Specific local receiver URLs this deployment explicitly permits over
        # http or on non-public addresses (LEVOD_LOCAL_RECEIVERS). Empty by
        # default, so remote receivers must use https on public unicast IPs.
        self.local_receivers = parse_local_receivers(local_receivers)
        self._resolver = resolver or socket.getaddrinfo
        self.receiver_timeout = float(receiver_timeout)
        self._ssl_context = ssl_context
        self.unpaid_grace_seconds = int(unpaid_grace_seconds)
        self.watcher_receiver_timeout = float(watcher_receiver_timeout)
        self.watcher_sale_lot_budget = float(watcher_sale_lot_budget)
        self.watcher_total_lot_budget = float(watcher_total_lot_budget)
        self._receiver_backoff = {}          # slug -> (failures, next_retry_monotonic)
        self._lot_poll_cursor = 0
        # Called when a purchase or lock changes what the chain holds, so the
        # watcher can look now rather than at its next interval.
        self.on_stale = on_stale or (lambda: None)
        self.projects = {}
        # The watcher thread and the request threads all read and write the
        # same listings. One lock around every mutation and every save keeps a
        # poll from rewriting a sale halfway through a purchase being recorded,
        # and keeps the state file from being serialised mid-change.
        self.lock = threading.RLock()
        self._load()

    # --- persistence --------------------------------------------------------

    def _make_sale(self, p, terms, created_at=None):
        label, decimals = self.asset_names(terms.payment_asset)
        return S.Sale(p.slug, terms, p.issuer_account, created_at,
                      token_label=p.ticker, token_decimals=p.decimals,
                      payment_label=label, payment_decimals=decimals)

    def asset_names(self, asset):
        """What an asset is called on this node, and how finely it divides.

        The default asset keeps the deployment's configured label and places.
        Any other takes the node's label (an id where it has none) and eight
        places, which is every asset's precision unless its issuer registered
        another.
        """
        asset = str(asset or "").lower()
        if asset == self.payment_asset:
            return self.payment_label, self.payment_decimals
        label = None
        try:
            labels = self.rpc.call("dumpassetlabels") if self.rpc else {}
            for k, v in (labels or {}).items():
                if str(v).lower() == asset:
                    label = k
                    break
        except Exception:
            label = None
        return (label or asset[:8]), 8

    def check_settlement_asset(self, asset):
        """Refuse a settlement asset the node cannot price, and pegged bitcoin.

        Native bitcoin is paid over Lightning (lnsale.py); a sale settling in
        the pegged asset would sell bitcoin's name for a claim on a bridge.
        """
        if not ASSET_RE.match(asset or ""):
            raise PlatformError("the settlement asset must be a 64-character asset id")
        if asset == self.payment_asset:
            return
        src = getattr(self.rails, "rate_source", None) if self.rails else None
        if src is None or not hasattr(src, "rate_of"):
            raise PlatformError(
                "this Levo reads no rate table, so it can settle sales only in %s"
                % self.payment_label)
        try:
            btc_asset = src.btc_asset()
            rate = src.rate_of(asset)
        except Exception as e:
            raise PlatformError("the node's rate table could not be read: %s" % e)
        if btc_asset and asset == btc_asset:
            raise PlatformError(
                "a sale cannot settle in pegged bitcoin. To be paid in bitcoin, "
                "list a Lightning sale: buyers pay native BTC over Lightning")
        if not rate:
            raise PlatformError(
                "the node prices no such asset, so the sale could not be shown in "
                "BTC or capped. Choose an asset the node's fee table lists")

    def tier_for(self, sale, tier):
        """A tier with its per-sale cap in the sale's own asset.

        Caps are configured in the default asset. A sale settling in another
        is capped at the same value, at the node's rates now; a cap is Levo's
        policy, not the chain's, so a rate that moves moves it.
        """
        pa = sale.terms.payment_asset
        if pa == self.payment_asset or not tier.cap_atoms:
            return tier
        src = getattr(self.rails, "rate_source", None) if self.rails else None
        try:
            ref, own = src.rate_of(self.payment_asset), src.rate_of(pa)
        except Exception:
            ref = own = None
        if not ref or not own:
            raise PlatformError("the node no longer prices this sale's asset, so "
                                "Levo cannot work out your cap in it; try again shortly")
        import copy
        t = copy.copy(tier)
        t.cap_atoms = int(tier.cap_atoms) * int(ref) // int(own)
        return t

    def _load(self):
        """Read the state file, or refuse to start.

        A file that parses as JSON can still be damaged: a sale without its
        terms, a number where an object belongs, a truncated write from a full
        disk. Letting that raise here gives systemd a crash loop and no
        message. The store's refusal exits with a status that says restarting
        cannot help, and names the listing that could not be read.
        """
        try:
            self._read_projects()
        except SystemExit:
            raise
        except Exception as e:
            self.store._refuse(
                "the state file %s parses but cannot be read: %s. Restore it "
                "from a backup rather than starting with an empty ledger."
                % (self.store.path, e))

    def _read_projects(self):
        for slug, d in (self.store.data.get("projects") or {}).items():
            p = Project(d["slug"], d["name"], d["ticker"], d.get("summary"),
                        d.get("description"), d["issuer_account"],
                        d.get("links"), d.get("created_at"), d.get("decimals", 8),
                        issuance_txid=d.get("issuance_txid"))
            p.hidden = bool(d.get("hidden"))
            p.flagged_by = d.get("flagged_by")
            p.flagged_at = d.get("flagged_at")
            p.updated_at = d.get("updated_at")
            p.notice = d.get("notice")
            p.registry = dict(d.get("registry") or {})
            sd = d.get("sale")
            if sd:
                terms = C.SaleTerms.from_json(sd["terms"])
                sl = self._make_sale(p, terms, sd.get("created_at"))
                sl.status = sd.get("status", S.DRAFT)
                sl.funding = _funding_or_none(sd.get("funding"), slug)
                sl.locked_atoms = int(sd.get("locked_atoms", 0))
                sl.sold_atoms = int(sd.get("sold_atoms", 0))
                sl.allocations = {k: int(v) for k, v in (sd.get("allocations") or {}).items()}
                sl.purchases = {k: list(v) for k, v in (sd.get("purchases") or {}).items()}
                sl.index_purchases()
                sl.candidates = list(sd.get("candidates") or [])
                sl.builds = list(sd.get("builds") or [])[-S.MAX_BUILDS:]
                sl.takes = [dict(t) for t in (sd.get("takes") or [])][-S.MAX_TAKES:]
                sl.reclaim_txids = list(sd.get("reclaim_txids") or [])
                sl.strays = list(sd.get("strays") or [])[:MAX_STRAYS_KEPT]
                sl.lots = [dict(x) for x in (sd.get("lots") or [])]
                if sl.capped and sd.get("capped_bought") is not None:
                    sl.advance(sd["capped_bought"])
                # The address is what everything about a sale rests on: the
                # watcher reads it, buyers pay it, and the reclaim spends it.
                # If the terms in this file derive an address other than the
                # one they derived when the sale was funded -- a rollback to a
                # levod that serialised them differently, a hand edit -- then
                # levod would quietly watch, quote and reclaim the wrong one.
                was = sd.get("script_pubkey")
                if was and was != sl.script_pubkey:
                    self.store._refuse(
                        "the sale %s no longer derives the address it was "
                        "funded at: the file says %s and its terms make %s. "
                        "Restore the file from a backup taken by the version "
                        "that wrote it." % (slug, was, sl.script_pubkey))
                p.sale = sl
            self.projects[slug] = p
        self.stake.links.load(self.store.data.get("stake_links"))

    def save(self):
        """Write the platform to disk.

        The lock is held for the shortest part of this: making a structure that
        no other thread can change under the writer. Turning that into bytes
        and putting them on the disk are the slow halves -- a purchase on a
        platform with a thousand sales spent about a second inside the lock,
        which every other purchase, listing, lock and board request waited for
        -- and both now happen outside it.

        What the lock buys is a snapshot nobody else holds a reference into, so
        every mutable value is copied on the way out. A shared list mid-append
        would otherwise be serialised halfway.
        """
        try:
            payload, version = self._snapshot()
        except Exception as e:
            # Health reads exactly these two, and a snapshot that cannot be
            # built is a ledger that is not reaching the disk just as surely as
            # a full disk is. Whatever shape nobody thought to validate, this
            # is where it becomes visible.
            self.store.write_error = "the state could not be serialised: %s" % e
            self.store.dirty = True
            raise
        # A disk that will not take the write is not a fault in the request
        # that asked for it. The change is already in memory and the store has
        # recorded the failure -- `write_error` and `dirty` carry it to health,
        # and the watcher tries again every poll -- so the request completes
        # and says what is true. Raising here turned an edit, a lock or a
        # recorded purchase into a 500 on a read-only disk, with the change
        # made and the caller told it was not.
        try:
            self.store.write(payload, version=version)
        except OSError as e:
            _log_error("the state file could not be written: %s" % e)
            return False
        return True

    def _snapshot(self):
        with self.lock:
            out = {}
            for slug, p in self.projects.items():
                d = p.to_json()
                if p.sale:
                    d["sale"] = p.sale.to_json()
                    d["sale"]["allocations"] = dict(p.sale.allocations)
                    d["sale"]["purchases"] = {k: [dict(e) for e in v]
                                              for k, v in p.sale.purchases.items()}
                    d["sale"]["candidates"] = [dict(c) for c in p.sale.candidates]
                    d["sale"]["builds"] = [dict(b) for b in p.sale.builds]
                    d["sale"]["takes"] = [dict(t, order=dict(t.get("order") or {})) for t in p.sale.takes]
                    d["sale"]["strays"] = [dict(x) for x in p.sale.strays]
                    d["sale"]["funding"] = dict(p.sale.funding) if p.sale.funding else None
                    d["sale"]["reclaim_txids"] = list(p.sale.reclaim_txids)
                    if getattr(p.sale, "lots", None):
                        lots = [dict(x) for x in p.sale.lots if not x.get("pending")]
                        if lots:
                            d["sale"]["lots"] = lots
                    if p.sale.capped:
                        d["sale"]["capped_bought"] = [int(b) for b in p.sale.cov.bought]
                    d["sale"]["created_at"] = p.sale.created_at
                    # Written so a later load can check the terms still derive
                    # it. Nothing reads it but that check.
                    d["sale"]["script_pubkey"] = p.sale.script_pubkey
                    # `status` is recomputed on read for closure; persist the raw one.
                    d["sale"]["status"] = p.sale.status
                out[slug] = d
            data = dict(self.store.data)
            data["projects"] = out
            data["stake_links"] = self.stake.links.to_json()
            self.store.data = data
            version = self.store.next_version()
        # Serialising is done with the lock released: on a platform with a
        # thousand sales it is the slowest part of a save, and every request
        # would otherwise wait for it.
        return self.store.snapshot(data), version

    # --- chain context ------------------------------------------------------

    def height(self, strict=False):
        """The chain's height, or None if the node cannot be asked.

        `strict` turns silence into a refusal, for the paths where an unknown
        height would otherwise pass as 'not closed': planning a buy, listing a
        sale that closes at a height, building a reclaim.
        """
        try:
            return self.rpc.chain_height() if self.rpc else None
        except Exception:
            if strict:
                raise PlatformError("the Sequentia node is unreachable, so the "
                                    "chain height cannot be checked; try again shortly")
            return None

    def median_time(self):
        try:
            return self.rpc.median_time() if self.rpc else None
        except Exception:
            return None

    # --- listing ------------------------------------------------------------

    def list_project(self, account, meta, terms_json):
        """Create a listing. Only a tier that may list can do this."""
        # The registry and DNS checks run BEFORE the lock is taken: waiting on
        # network resolution would otherwise stall every board read, purchase
        # and poll for as long as it hung.
        ln_cfg = (terms_json or {}).get("lightning") if isinstance(terms_json, dict) else None
        if isinstance(ln_cfg, dict) and ln_cfg.get("receiver_url"):
            self._resolve_receiver_bounded(ln_cfg.get("receiver_url"))
        answer = REG.look_up(self.registry_url,
                             str((terms_json or {}).get("token_asset") or "").lower()
                             if isinstance(terms_json, dict) else "")
        with self.lock:
            p = self._list_project(account, meta, terms_json, answer)
        # Outside the lock: turning the platform into bytes and putting them on
        # a disk is the slowest thing levod does, and every board read, plan and
        # purchase queues behind whoever holds the lock. See Platform.save.
        self.save()
        return p

    def _list_project(self, account, meta, terms_json, answer):
        if not isinstance(meta, dict):
            raise PlatformError("project must be an object")
        if not isinstance(terms_json, dict):
            raise PlatformError("terms must be an object")
        standing = self.stake.standing(account)
        if not standing["tier"]["may_list"]:
            lt = self.stake.policy.listing_tier()
            raise NotAuthorised(
                "listing a project needs the %s tier (%s staked); you are %s "
                "with %s staked" % (
                    lt.name, U.fmt(lt.min_stake_atoms, 8, self.stake_label),
                    standing["tier"]["name"],
                    U.fmt(standing["stake_atoms"], 8, self.stake_label)))
        ticker = str(meta.get("ticker") or "").upper()
        # A ticker is free text a lister chooses. It may not be one of the two
        # labels this site prints its own figures in: every cap, price and tier
        # on the board is quoted in one of them, and a listing that took either
        # would make its own token read as the asset those figures are in.
        for taken in (self.payment_label, self.stake_label):
            if ticker and taken and ticker == str(taken).upper():
                raise PlatformError(
                    "%s is a label this Levo prints its own figures in, so a "
                    "token cannot use it as its ticker: amounts on the board "
                    "would read as that asset" % taken)
        slug = meta.get("slug")
        if slug in self.projects:
            raise PlatformError("a project with that page name already exists")
        drafts = [p for p in self.projects.values()
                  if p.issuer_account == account and p.sale
                  and p.sale.status in (S.DRAFT, S.GHOST)]
        if len(drafts) >= MAX_DRAFTS:
            raise PlatformError(
                "you already have %d listings waiting to be funded (%s); lock or "
                "withdraw one before listing another"
                % (len(drafts), ", ".join(sorted(d.slug for d in drafts))))
        p = Project(slug, meta.get("name"), meta.get("ticker"), meta.get("summary"),
                    meta.get("description"), account, meta.get("links"),
                    decimals=meta.get("decimals", 8),
                    issuance_txid=meta.get("issuance_txid"))
        # What the registry says this asset is. A listing that contradicts a
        # registered contract is refused: wallets read the registry, so the
        # sale would show one name and every wallet another, and the price the
        # buyer typed would mean something else again.
        clash = REG.disagreement(answer, p.ticker, p.decimals)
        if clash:
            raise PlatformError(clash)
        p.registry = answer.to_json()
        terms_json = dict(terms_json)
        for k in ("token_asset", "price_num", "price_den", "min_lot",
                  "close_locktime", "reclaim_xonly", "total_atoms"):
            if terms_json.get(k) is None:
                raise PlatformError("the terms are missing %s" % k)
        if terms_json.get("treasury_prog") is None and not terms_json.get("treasury_address"):
            raise PlatformError("the terms are missing the treasury: give "
                                "treasury_address (the address payments should "
                                "land at) or treasury_prog")
        # The treasury is normally given as the address a wallet shows rather
        # than as the witness program the leaf pins. Either version is taken:
        # taproot, or the version-0 address most wallets hand out.
        if terms_json.get("treasury_address"):
            try:
                ver, prog = ADDR.witness_program(
                    terms_json["treasury_address"], self.hrp)
            except ValueError as e:
                raise PlatformError("treasury address: %s" % e)
            terms_json["treasury_prog"] = prog
            terms_json["treasury_ver"] = ver
        # A project chooses the asset its sale settles in. Any asset the
        # node's rate table prices will do: the rate is what shows the sale in
        # BTC and in dollars and what converts a tier's cap into it. No asset
        # is the platform's own; the default is only what the form suggests.
        pa = str(terms_json.get("payment_asset") or self.payment_asset).lower()
        self.check_settlement_asset(pa)
        terms_json["payment_asset"] = pa
        # Canonicalise the price before anything is derived from it: the same
        # ratio in lowest terms buys a large amount of overflow headroom, and
        # after funding it is far too late to change.
        submitted = (terms_json.get("price_num"), terms_json.get("price_den"))
        if submitted[0] and submitted[1]:
            try:
                terms_json["price_num"], terms_json["price_den"] = C.canonical_price(*submitted)
            except (TypeError, ValueError) as e:
                raise PlatformError("price: %s" % e)
        # Platform launchpad commission: when configured on this deployment
        # (LEVOD_FEE_BPS > 0 and LEVOD_FEE_ADDRESS set), commit the fee split
        # into every new ordinary/Lightning sale covenant so the chain itself
        # routes the commission to the collector and the rest to the treasury.
        # When platform fees are disabled, refuse lister-supplied fee parameters.
        if self.fee_bps > 0 and self._fee_address and terms_json.get("allocations") is None:
            try:
                resolved_fee = self._resolve_fee_address()
                fver, fprog = ADDR.witness_program(resolved_fee, self.hrp)
            except ValueError as e:
                raise PlatformError("platform fee address: %s" % e)
            terms_json["fee_bps"] = self.fee_bps
            terms_json["fee_prog"] = fprog
            terms_json["fee_ver"] = fver
        else:
            supplied_fee_bps = terms_json.get("fee_bps")
            if (supplied_fee_bps is not None and str(supplied_fee_bps).strip() not in ("", "0")) \
                    or terms_json.get("fee_prog") is not None:
                if terms_json.get("allocations") is not None:
                    raise PlatformError("a capped sale does not support a platform fee split")
                raise PlatformError("platform fee terms cannot be set by a listing when deployment fees are disabled")
        try:
            terms = C.SaleTerms.from_json(terms_json)
        except ValueError as e:
            raise PlatformError(str(e))
        # A taproot treasury program is an output key: the x coordinate of a
        # point. Not every 32-byte number is one, and a treasury that is not a
        # point can be paid and never spent -- every buyer's payment would land
        # somewhere nobody can reach. An address from a wallet always gives a
        # point; a raw treasury_prog need not, so it is checked here.
        if terms.treasury_ver == 1 and \
                C.EC.lift_x(int(terms.treasury_prog, 16)) is None:
            raise PlatformError(
                "that taproot treasury is not a point on the curve, so anything "
                "paid to it could never be spent. Give treasury_address and let "
                "Levo take the program from it")
        if terms.has_fee and terms.fee_ver == 1 and \
                C.EC.lift_x(int(terms.fee_prog, 16)) is None:
            raise PlatformError(
                "the platform fee collector taproot program is not a point on the curve")
        # A sale that has already closed can never be bought, only reclaimed, so
        # listing one is always a mistake. The close is an absolute locktime:
        # below 500000000 it is a HEIGHT and above it a unix time, and both need
        # checking against the right clock.
        if terms.lightning is not None:
            self._check_receiver_scheme(terms.lightning.receiver_url)
            try:
                LN.check_vest_horizon(terms.lightning.vest_locktime, time.time())
            except ValueError as e:
                raise PlatformError(str(e))
        if terms.close_locktime >= 500_000_000:
            if terms.close_locktime <= time.time():
                raise PlatformError("the sale's close time is already in the past")
        else:
            h = self.height(strict=True)
            if h is not None and terms.close_locktime <= h:
                raise PlatformError(
                    "the sale closes at block %d and the chain is already at "
                    "%d, so it would be closed the moment it was listed"
                    % (terms.close_locktime, h))
        # The covenant's treasury credit is an ordinary output, so it has to
        # clear the node's dust rule. A sale whose SMALLEST purchase pays less
        # than that is a sale no one can ever buy from: every purchase it
        # allows is refused by every node it is offered to.
        vests = bool(terms.lightning is not None and terms.lightning.vest_locktime)
        floor = self.dust_atoms(terms.payment_asset,
                                spk_len=len(terms.treasury_prog) // 2 + 2)
        if floor:
            least_total = terms.cost_for(terms.min_lot)
            if terms.has_fee and not vests:
                least_treasury, least_fee = terms.split_payment(least_total)
            else:
                least_treasury, least_fee = least_total, 0
            if least_treasury < floor:
                # Account for the platform fee cut so the suggested minimum lot
                # actually clears the treasury dust floor after splitting.
                keep_bps = C.FEE_BPS_DENOM - (terms.fee_bps if (terms.has_fee and not vests) else 0)
                need_pay = -(-floor * C.FEE_BPS_DENOM // keep_bps)
                while (terms.split_payment(need_pay)[0] if (terms.has_fee and not vests) else need_pay) < floor:
                    need_pay += 1
                need = -(-need_pay * terms.price_den // terms.price_num)
                raise PlatformError(
                    "the smallest purchase this sale allows pays %d atoms to "
                    "the treasury, and a node will not relay an output that "
                    "small in the asset a fee is paid in -- which is this one "
                    "for every buyer who does not name another. The floor is "
                    "%d atoms. Raise the price, or raise the minimum purchase "
                    "to at least %d atoms of the token"
                    % (least_treasury, floor, need))
            if terms.has_fee and not vests and least_fee > 0:
                fee_floor = self.dust_atoms(terms.payment_asset,
                                            spk_len=len(terms.fee_prog) // 2 + 2)
                if fee_floor and least_fee < fee_floor:
                    need_pay = -(-fee_floor * C.FEE_BPS_DENOM // terms.fee_bps)
                    while terms.split_payment(need_pay)[1] < fee_floor:
                        need_pay += 1
                    need = -(-need_pay * terms.price_den // terms.price_num)
                    raise PlatformError(
                        "the smallest purchase this sale allows pays %d atoms "
                        "to the platform fee collector, below the relay dust "
                        "floor of %d atoms. Raise the price, or raise the "
                        "minimum purchase to at least %d atoms of the token"
                        % (least_fee, fee_floor, need))
        sale = self._make_sale(p, terms)
        # Identical terms derive an identical covenant address, and the address
        # is the whole of what a lock is proven against. Two listings sharing
        # one would let the second adopt the first's locked outpoint and show
        # tokens it does not have, so the second is refused instead.
        clash = next((q for q in self.projects.values()
                      if q.sale and q.sale.script_pubkey == sale.script_pubkey), None)
        if clash is not None:
            raise PlatformError(
                "these terms derive the same sale address as the listing %r, so "
                "the two sales could not be told apart on chain -- a buy from "
                "one would be a buy from the other. The amount for sale is NOT "
                "part of the address, so a second round of the same size, price "
                "and close needs something else to differ: a fresh reclaim key "
                "is the usual answer (`levo keygen`), and a different close, "
                "price, minimum purchase or treasury address would do it too."
                % clash.slug)
        p.sale = sale
        p.price_was_reduced = (submitted[0], submitted[1]) != (terms.price_num, terms.price_den)
        self.projects[slug] = p
        return p

    def withdraw(self, account, slug):
        """Remove a listing that was never funded. A funded sale is the chain's;
        after the close it is reclaimed, not withdrawn."""
        with self.lock:
            p = self._project(slug)
            if p.issuer_account != account:
                raise NotAuthorised("only the project's issuer can withdraw it")
            if p.sale and (p.sale.funding or p.sale.status not in (S.DRAFT, S.GHOST)):
                raise PlatformError("a funded sale cannot be withdrawn; after the close, "
                                    "reclaim what did not sell")
            del self.projects[slug]
        self.save()

    def update_project(self, account, slug, meta):
        with self.lock:
            p = self._project(slug)
            if p.issuer_account != account:
                raise NotAuthorised("only the project's issuer can edit it")
            p.update(meta)
        self.save()
        return p

    def confirm_lock(self, account, slug, txid=None, vout=None):
        """Verify on chain that the project really locked the tokens.

        Levo reads the output itself rather than believing the issuer's claim,
        and the scriptPubKey it finds must equal the one the published terms
        derive. That equality is the entire trust argument for the sale.

        EVERY chain read happens before the platform's lock is taken. Without
        an outpoint the confirmed UTXO set is scanned, which walks the node's
        whole set and can take minutes; even with one, reading the output and
        dating it are three calls that a stalled node answers no sooner than
        the RPC timeout. The lock is what every purchase, board request, poll
        and the shutdown path all queue behind, so nothing that waits on
        another process is done while holding it.
        """
        p = self.project(slug)
        if p.issuer_account != account:
            raise NotAuthorised("only the project's issuer can confirm its lock")
        if p.sale is None:
            raise PlatformError("this project has no sale")
        if self.rpc is None:
            raise PlatformError("no node connection; cannot verify the lock")
        if not txid:
            txid, vout = self._find_lock(p.sale)
        txid = str(txid).lower()
        if not TXID_RE.match(txid):
            raise PlatformError("txid must be 64 hex characters")
        vout = _whole(vout)
        if vout is None or vout < 0:
            raise PlatformError("vout is the output's index in the transaction, 0 or more")
        out = self.rpc.txout(txid, vout)
        if out is None:
            if not self._node_has_seen(txid):
                # Levo's node is not the node the lock was broadcast to, and
                # a transaction takes a moment to cross the network. Nothing
                # is lost by asking again: the tokens are at the address
                # whether or not this call succeeds.
                raise NotYetSeen(
                    "the node Levo reads has not seen %s yet. If you have just "
                    "sent it, wait a few seconds and confirm the lock again; the "
                    "tokens are at the sale address either way" % txid)
            raise PlatformError(
                "no unspent output at %s:%s -- it has been spent, or the "
                "output index is wrong" % (txid, vout))
        dating = self._read_funding_date(out)
        with self.lock:
            p = self._confirm_lock(account, slug, txid, vout, out, dating)
        self.save()
        self.on_stale()
        return p

    def adopt_lock(self, slug, txid, vout):
        """Confirm the lock the watcher found resting at a draft's address.

        Called by the watcher, under no lock of its own. The output has to be
        read from the node first, as an issuer's own confirmation is, so the
        same checks apply: the published amount, the token, an explicit value.
        A sale that is no longer waiting for a lock is left alone.
        """
        p = self.project(slug)
        if p.sale is None or p.sale.status not in (S.DRAFT, S.GHOST):
            return False
        if self.rpc is None:
            return False
        out = self.rpc.txout(txid, vout)
        if out is None:
            return False
        dating = self._read_funding_date(out)
        with self.lock:
            self._confirm_lock(p.issuer_account, slug, txid, vout, out, dating)
        self.save()
        self.on_stale()
        return True

    def _confirm_lock(self, account, slug, txid, vout, out, dating):
        p = self._project(slug)
        if p.issuer_account != account:
            raise NotAuthorised("only the project's issuer can confirm its lock")
        if p.sale is None:
            raise PlatformError("this project has no sale")
        txid = str(txid).lower()
        if not TXID_RE.match(txid):
            raise PlatformError("txid must be 64 hex characters")
        vout = _whole(vout)
        if vout is None or vout < 0:
            raise PlatformError("vout is the output's index in the transaction, 0 or more")
        spk = (out.get("scriptPubKey") or {}).get("hex")
        asset = out.get("asset") or out.get("assetlabel")
        value = _value_atoms(out)
        blinded = bool(out.get("valuecommitment") or out.get("amountcommitment")
                       or out.get("assetcommitment"))
        taken = next((q for q in self.projects.values()
                      if q is not p and q.sale and q.sale.funding
                      and q.sale.funding.get("txid") == txid
                      and q.sale.funding.get("vout") == vout), None)
        if taken is not None:
            raise PlatformError(
                "that outpoint is already the lock of the sale %r; one output "
                "funds one sale" % taken.slug)
        p.sale.confirm_lock(txid, vout, spk, value, asset, blinded=blinded)
        if p.sale.funding is not None:
            p.sale.funding.update(dating)
        return p

    def _read_funding_date(self, out):
        """Which block the lock was mined in, or the height at which it was
        first seen unmined -- as fields to apply, read with no lock held.

        The watcher calls a sale a ghost only when the chain says its funding
        is gone, and it can only say that about a funding it can place in time.
        Dating the lock the moment it is accepted is what keeps a sale that
        sells out between the lock and the first poll from being read as one
        that was never funded at all.
        """
        try:
            conf = int(out.get("confirmations") or 0)
            tip = int(self.rpc.chain_height())
        except Exception:
            return {}
        if conf < 1:
            return {"seen_height": tip}
        try:
            height = tip - conf + 1
            block = self.rpc.call("getblockhash", height)
            if not block:
                raise PlatformError("no block at %s" % height)
            return {"height": height, "block": block}
        except Exception:
            return {"mined": True}          # mined, but the node did not say where

    def _find_lock(self, sale):
        """The outpoint resting at the sale address with the published amount,
        from the confirmed UTXO set."""
        try:
            res = self.rpc.call("scantxoutset", "start", ["raw(%s)" % sale.script_pubkey]) or {}
        except Exception as e:
            if "already in progress" in str(e).lower():
                # A node runs one UTXO-set scan at a time, and Levo's own
                # watcher runs them on its poll. Waiting a minute is the whole
                # of the fix, and saying so beats handing over the node's
                # sentence.
                raise PlatformError(
                    "the node is already scanning its UTXO set for something "
                    "else -- Levo's own watcher does this on its poll. Try "
                    "again in a minute, or give the txid and output index of "
                    "the transaction that funded the sale, which needs no scan")
            raise PlatformError("the node could not scan for the lock: %s" % e)
        if not res.get("success"):
            raise PlatformError("the node could not scan for the lock just now; "
                                "try again, or give the txid and output index")
        found = []
        for u in res.get("unspents") or []:
            if (u.get("asset") or "").lower() != sale.terms.token_asset:
                continue
            found.append((u.get("txid"), int(u.get("vout", 0)), _value_atoms(u, key="amount")))
        exact = [f for f in found if f[2] == sale.terms.total_atoms]
        if not exact:
            if found:
                raise PlatformError(
                    "an output of %s rests at the sale address, but the sale "
                    "publishes %s; send exactly the published allocation in one "
                    "output" % (sale.tokens(max(f[2] for f in found)),
                                sale.tokens(sale.terms.total_atoms)))
            raise PlatformError(
                "nothing is resting at the sale address in a confirmed block yet. "
                "If you sent the tokens a moment ago, wait for a confirmation or "
                "confirm the outpoint by txid and output index")
        return exact[0][0], exact[0][1]

    def lock_instructions(self, project):
        sale = project.sale
        return {
            "address": self.sale_address(sale),
            "script_pubkey": sale.script_pubkey,
            "asset": sale.terms.token_asset,
            "atoms": sale.terms.total_atoms,
            "amount": sale.tokens(sale.terms.total_atoms),
            "how": "send exactly this asset and amount to this address in one "
                   "output, then confirm the lock. Until then the sale is a "
                   "draft and nobody can buy.",
            "must_be_unblinded": "the locked output must be explicit. Sending to "
                                 "this unblinded address makes it so; do not send "
                                 "to a confidential form of it, because tokens "
                                 "locked into a confidential output can never be "
                                 "sold, only taken back by you after the close.",
            "only_the_token": "send nothing but the sale token to this address. "
                              "The sell leaf does not check what asset it is "
                              "spending, so any other asset resting here can be "
                              "taken by anyone at the sale's price.",
            "price_reduced": bool(getattr(project, "price_was_reduced", False)),
            "verify_against": "the terms in this response, not the ones you "
                              "submitted: the price is stored in lowest terms, "
                              "and the address is derived from the stored values.",
        }

    # --- buying -------------------------------------------------------------

    def plan_buy(self, account, slug, token_atoms=None, payment_atoms=None, buyer_key=None):
        p = self._project(slug)
        if p.sale is None:
            raise PlatformError("this project has no sale")
        _direct_purchase_allowed(p.sale)
        standing = self.stake.standing(account)
        tier = self.tier_for(p.sale, self.stake.policy.for_stake(standing["stake_atoms"]))
        height = self.height(strict=p.sale.close_is_height())
        plan = p.sale.plan_buy(account, tier, token_atoms=token_atoms,
                               payment_atoms=payment_atoms, height=height,
                               buyer_key=buyer_key)
        out = plan.to_json()
        if p.sale.capped:
            cov = p.sale.cov
            out["tier"] = tier.to_json()
            out["sale_address"] = self.sale_address(p.sale)
            out["cap"] = {
                "per_sale_token_atoms": S.atoms_out(cov.caps[plan.position]),
                "bought_token_atoms": S.atoms_out(cov.bought[plan.position]),
                "enforced_by": "consensus",
                "note": "this sale's caps are in its address: the covenant sells only to the keys "
                        "on its allocation list, each up to its cap, whoever builds the purchase",
            }
            out["fee"] = self.fee_advice(p.sale, n_inputs=2)
            return out
        out["tier"] = tier.to_json()
        out["allowance_after_atoms"] = p.sale.allowance_for(account, tier) - plan.payment_atoms
        out["sale_address"] = self.sale_address(p.sale)
        out["cap"] = {
            "per_sale_atoms": tier.cap_atoms,
            "committed_atoms": p.sale.allocations.get(account, 0),
            "enforced_by": "levo",
            "note": "tier caps are Levo's allocation policy. The sale covenant "
                    "enforces the price, the treasury, the token and the minimum "
                    "lot; it does not enforce a per-buyer maximum.",
        }
        out["fee"] = self.fee_advice(p.sale, n_inputs=2)
        return out

    def fee_advice(self, sale, n_inputs=2, fee_asset=None, vsize=None, kind="buy"):
        """What a fee should be, from the node's own relay floor.

        The floor is in reference units per kvB; the fee is paid in an asset
        of the payer's choosing, so it is converted through the node's rate
        for that asset. The suggestion carries a margin over the floor because
        a fee exactly at the floor is the first thing dropped when the pool is
        busy.

        Sizing has to be honest in one direction: a figure BELOW the real size
        produces a "minimum" the node then rejects, and the buyer finds out
        only after signing. The constants below are measured against the
        builder's own estimate for the two transaction shapes Levo makes, and
        round up. Once a transaction actually exists its measured size is
        passed in and these are not used at all.
        """
        asset = (fee_asset or sale.terms.payment_asset).lower()
        if vsize is None:
            if kind == "reclaim":
                base = RECLAIM_BASE_VSIZE
            elif sale.terms.has_fee:
                base = BUY_FEE_SPLIT_BASE_VSIZE
            else:
                base = BUY_BASE_VSIZE
            vsize = base + PER_INPUT_VSIZE * max(1, int(n_inputs))
            if kind == "buy" and getattr(sale, "capped", False):
                # The capped sale's witness: its program, its proof and the
                # buyer's signature, about 2.6 kB.
                vsize += -(-CAP.WITNESS_BYTES // 4)
        vsize = int(vsize)
        out = {"asset": asset, "vsize_estimate": vsize,
               "min_atoms": None, "suggested_atoms": None, "rate_atoms_per_kvb": None}
        if self.rpc is None:
            return out
        try:
            floor = self.rpc.min_relay_fee_atoms_per_kvb()
            rates = self.rpc.call("getfeeexchangerates") or {}
        except Exception:
            return out
        rate = _rate_for(rates, asset, self._labels())
        if floor is None or not rate:
            return out
        # floor is reference units per kvB; one atom of the asset is worth
        # rate / 1e8 reference units.
        per_kvb = -(-floor * 100_000_000 // int(rate))
        out["rate_atoms_per_kvb"] = per_kvb
        out["min_atoms"] = -(-vsize * per_kvb // 1000)
        out["suggested_atoms"] = max(out["min_atoms"] * 2, out["min_atoms"] + 1)
        return out

    def _labels(self):
        try:
            return self.rpc.call("dumpassetlabels") or {}
        except Exception:
            return {}

    # --- Lightning sales (lnsale.py) ----------------------------------------

    def _check_receiver_scheme(self, receiver_url):
        try:
            base = LN._check_receiver_url_syntax(receiver_url)
        except ValueError as e:
            raise PlatformError(str(e))
        allow_local = base in self.local_receivers
        p = urlsplit(base)
        if "%" in (p.hostname or ""):
            raise PlatformError("the receiver's address cannot include an interface zone")
        if not allow_local and p.scheme != "https":
            raise PlatformError("the receiver's address must use https (unless this Levo "
                                "explicitly allowlists that local receiver in LEVOD_LOCAL_RECEIVERS)")
        return base, p, allow_local

    def _resolve_receiver(self, receiver_url):
        """Validate `receiver_url` and resolve its DNS once to pinned socket
        addresses, refusing loopback, private, link-local, ULA, CGNAT,
        translated and metadata IPs unless allowlisted in `local_receivers`."""
        base, p, allow_local = self._check_receiver_scheme(receiver_url)
        host = p.hostname
        port = p.port or (443 if p.scheme == "https" else 80)
        try:
            infos = self._resolver(host, port, 0, socket.SOCK_STREAM)
        except (socket.gaierror, OSError):
            raise PlatformError("the receiver's address %r could not be resolved" % host)
        targets = [info[:3] + (info[4],) for info in (infos or ())
                   if info[0] in (socket.AF_INET, socket.AF_INET6)]
        if not targets:
            raise PlatformError("the receiver's address %r did not resolve to an IP address" % host)
        if not allow_local:
            for _, _, _, sockaddr in targets:
                if not _is_public_ip(sockaddr[0]):
                    raise PlatformError("the receiver's address %r resolves to a non-public IP "
                                        "address, which Levo refuses to contact" % host)
        return base, p, port, targets

    def _resolve_receiver_bounded(self, receiver_url, timeout=None):
        budget = float(self.receiver_timeout if timeout is None else timeout)
        box = {}

        def run():
            try:
                box["ok"] = self._resolve_receiver(receiver_url)
            except BaseException as e:
                box["err"] = e

        th = threading.Thread(target=run, daemon=True)
        th.start()
        th.join(max(0.05, budget))
        if th.is_alive():
            raise PlatformError("the receiver's address took longer than %.1fs to resolve" % budget)
        if "err" in box:
            if isinstance(box["err"], PlatformError):
                raise box["err"]
            raise PlatformError(str(box["err"]))
        return box["ok"]

    def _receiver_once(self, ln, path, body, deadline, opened_socks, sock_lock):
        base, p, port, targets = self._resolve_receiver(ln.receiver_url)
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise socket.timeout("timed out")
        url = base + path
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET",
                                     headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _PinnedHTTPHandler((p.hostname or "").lower(), port, targets, deadline,
                               opened_socks, sock_lock),
            _PinnedHTTPSHandler((p.hostname or "").lower(), port, targets, deadline,
                                opened_socks, sock_lock, context=self._ssl_context),
            _NoRedirect,
        )
        try:
            with opener.open(req, timeout=rem) as r:
                raw = _read_bounded(r, MAX_RECEIVER_ANSWER + 1, deadline)
        except PlatformError:
            raise
        except urllib.error.HTTPError as e:
            err_raw = None
            try:
                err_raw = _read_bounded(e, MAX_RECEIVER_ANSWER + 1, deadline)
            except Exception:
                err_raw = None
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            if time.monotonic() >= deadline:
                raise PlatformError("the project's receiver cannot be reached right now "
                                    "(timed out), so this sale cannot be paid over Lightning at "
                                    "the moment; pay in the sale's asset instead, or try again "
                                    "shortly")
            why = None
            if err_raw is not None and len(err_raw) <= MAX_RECEIVER_ANSWER:
                try:
                    parsed_err = json.loads(err_raw.decode("utf-8"))
                    if isinstance(parsed_err, dict) and parsed_err.get("error"):
                        why = _printable(str(parsed_err.get("error")), "receiver error",
                                         strict=False).strip()[:200]
                except Exception:
                    why = None
            raise PlatformError("the project's receiver refused: %s" % (why or ("status %d" % e.code)))
        except urllib.error.URLError as e:
            if isinstance(getattr(e, "reason", None), PlatformError):
                raise e.reason
            raise PlatformError("the project's receiver cannot be reached right now (%s), so "
                                "this sale cannot be paid over Lightning at the moment; pay in "
                                "the sale's asset instead, or try again shortly" % e)
        except Exception as e:
            raise PlatformError("the project's receiver cannot be reached right now (%s), so "
                                "this sale cannot be paid over Lightning at the moment; pay in "
                                "the sale's asset instead, or try again shortly" % e)
        if len(raw) > MAX_RECEIVER_ANSWER:
            raise PlatformError("the project's receiver sent an answer larger than %d bytes"
                                % MAX_RECEIVER_ANSWER)
        try:
            ans = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise PlatformError("the project's receiver did not answer with valid JSON")
        if not isinstance(ans, dict):
            raise PlatformError("the project's receiver did not answer with a JSON object")
        return ans

    def _receiver(self, ln, path, body=None, timeout=None):
        """Ask the project's receiver over a redirect-free, IP-pinned,
        size-bounded request enforced against one total wall-clock deadline."""
        if not str(path).startswith("/") or ".." in str(path) or "?" in str(path) or "#" in str(path):
            raise PlatformError("invalid receiver path")
        budget = max(0.05, float(self.receiver_timeout if timeout is None else timeout))
        deadline = time.monotonic() + budget
        opened_socks = []
        sock_lock = threading.Lock()
        box = {}

        def run():
            try:
                box["ans"] = self._receiver_once(ln, path, body, deadline, opened_socks, sock_lock)
            except BaseException as e:
                box["err"] = e

        th = threading.Thread(target=run, daemon=True)
        th.start()
        th.join(budget)
        if th.is_alive():
            _abort_sockets(opened_socks, sock_lock)
            raise PlatformError("the project's receiver cannot be reached right now "
                                "(timed out after %.1fs), so this sale cannot be paid over "
                                "Lightning at the moment; pay in the sale's asset instead, "
                                "or try again shortly" % budget)
        _abort_sockets(opened_socks, sock_lock)
        if "err" in box:
            if isinstance(box["err"], PlatformError):
                raise box["err"]
            raise PlatformError("the project's receiver cannot be reached right now (%s), so "
                                "this sale cannot be paid over Lightning at the moment; pay in "
                                "the sale's asset instead, or try again shortly" % box["err"])
        return box["ans"]

    def _note_receiver_ok(self, slug):
        with self.lock:
            self._receiver_backoff.pop(slug, None)

    def _note_receiver_failure(self, slug):
        with self.lock:
            prev = self._receiver_backoff.get(slug)
            failures = (prev[0] if prev else 0) + 1
            delay = min(RECEIVER_BACKOFF_MAX, RECEIVER_BACKOFF_BASE * (2 ** (failures - 1)))
            self._receiver_backoff[slug] = (failures, time.monotonic() + delay)

    def _receiver_backed_off(self, slug):
        with self.lock:
            entry = self._receiver_backoff.get(slug)
        return bool(entry and time.monotonic() < entry[1])

    def _expire_stale_unpaid_lot(self, sale, lot, now=None):
        """Fallback expiry for an unpaid invoice whose receiver remains
        unreachable past the invoice's expiry plus `unpaid_grace_seconds`.
        Marks `stale_unconfirmed=True` so a later poll or status query that
        discovers `paid` or `delivered` still transitions and records it."""
        now = time.time() if now is None else now
        with self.lock:
            if sale._lot_state(lot) != S.LOT_AWAITING:
                return False
            exp = lot.get("expires_at")
            if not exp or now <= int(exp) + self.unpaid_grace_seconds:
                return False
            return sale.update_lot(lot, S.LOT_EXPIRED, {"stale_unconfirmed": True})

    def _sync_lot_from_receiver(self, sale, lot, timeout=None):
        """Poll the receiver for one order and apply any state change under the
        platform lock. Unrecognised state strings fail closed by keeping the
        order active so cap headroom is never dropped."""
        rs = self._receiver(sale.terms.lightning, "/invoice/" + lot["payment_hash"],
                            timeout=timeout)
        self._note_receiver_ok(sale.project_id)
        raw_state = str(rs.get("state") or "").strip().lower()
        mapped = self.LIGHTNING_STATES.get(raw_state)
        if mapped is None:
            with self.lock:
                cur = sale._lot_state(lot)
            if (rs.get("held") or rs.get("reserve_txid") or rs.get("claim_txid")
                    or rs.get("stock_txid") or rs.get("distribution_id") or cur == S.LOT_PAID):
                state = S.LOT_PAID
            elif cur == S.LOT_DELIVERED:
                state = S.LOT_DELIVERED
            elif cur in S.LOT_VOID and not lot.get("stale_unconfirmed"):
                state = cur
            else:
                state = S.LOT_AWAITING
        else:
            state = mapped
        if state == S.LOT_AWAITING and rs.get("held"):
            state = S.LOT_PAID
        if (state == S.LOT_AWAITING and not rs.get("held")
                and lot.get("expires_at") and time.time() > int(lot["expires_at"]) + 60):
            state = S.LOT_EXPIRED
        fields = {k: rs.get(k) for k in ("reserve_txid", "bond_vout", "claim_txid",
                                         "rerest_txid", "stock_txid", "distribution_id")
                  if rs.get(k) is not None}
        with self.lock:
            changed = sale.update_lot(lot, state, fields, confirmed_by_receiver=True)
        return state, changed

    def refresh_sale_lots(self, slug, only_past_expiry=False, background=False, deadline=None):
        """Refresh non-terminal (and stale-unconfirmed) Lightning orders against
        the project's receiver without holding the platform lock across network
        calls, honouring per-sale time budgets and exponential backoff."""
        p = self._project(slug)
        sale = p.sale
        if sale is None or sale.terms.lightning is None:
            return False
        now = time.time()
        with self.lock:
            candidates = [lot for lot in getattr(sale, "lots", [])
                          if not lot.get("pending")
                          and TXID_RE.fullmatch(str(lot.get("payment_hash") or ""))
                          and (sale._lot_state(lot) not in S.LOT_TERMINAL
                               or (not only_past_expiry and lot.get("stale_unconfirmed")))
                          and (not only_past_expiry
                               or (sale._lot_state(lot) == S.LOT_AWAITING
                                   and lot.get("expires_at")
                                   and now > int(lot["expires_at"])))]
        if not candidates:
            return False
        any_changed = False
        if background and self._receiver_backed_off(slug):
            for lot in candidates:
                any_changed = self._expire_stale_unpaid_lot(sale, lot, now=now) or any_changed
            if any_changed:
                self.save()
            return any_changed

        sale_deadline = None
        if background:
            sale_deadline = time.monotonic() + self.watcher_sale_lot_budget
            if deadline is not None:
                sale_deadline = min(sale_deadline, deadline)

        failed = False
        for lot in candidates:
            if failed:
                any_changed = self._expire_stale_unpaid_lot(sale, lot) or any_changed
                continue
            req_timeout = self.receiver_timeout
            if background:
                rem = sale_deadline - time.monotonic()
                if rem <= 0.02:
                    break
                req_timeout = min(self.receiver_timeout, self.watcher_receiver_timeout, rem)
            try:
                _, changed = self._sync_lot_from_receiver(sale, lot, timeout=req_timeout)
                any_changed = any_changed or changed
            except PlatformError:
                failed = True
                if background:
                    self._note_receiver_failure(slug)
                any_changed = self._expire_stale_unpaid_lot(sale, lot) or any_changed
        if any_changed:
            self.save()
        return any_changed

    def refresh_watcher_lots(self, slugs, log=None):
        """Poll active Lightning orders across `slugs` within a strict total
        wall-clock budget (`watcher_total_lot_budget`), rotating the starting
        sale each poll so one slow receiver never starves the rest."""
        if not slugs:
            return False
        n = len(slugs)
        with self.lock:
            start = self._lot_poll_cursor % n
            self._lot_poll_cursor = (start + 1) % n
        ordered = list(slugs[start:]) + list(slugs[:start])
        deadline = time.monotonic() + self.watcher_total_lot_budget
        dirty = False
        for slug in ordered:
            if time.monotonic() >= deadline:
                break
            try:
                dirty = self.refresh_sale_lots(slug, background=True, deadline=deadline) or dirty
            except Exception as e:
                if log is not None:
                    log("watcher: %s lots: %s" % (slug, e))
        return dirty

    def lightning_reserve(self, account, slug, body):
        """Order a lot for BTC over Lightning: an invoice from the project's
        receiver, which holds the payment, locks the lot for the buyer and
        delivers it with the payment's secret. The buyer needs only BTC and an
        address to receive the tokens at."""
        p = self._project(slug)
        sale = p.sale
        if sale is None or not sale.funding or sale.terms.lightning is None:
            raise PlatformError("this sale is not open to Lightning payments")
        if not isinstance(body, dict):
            raise PlatformError("the request must be an object")
        ln = sale.terms.lightning
        # Refresh unpaid orders whose invoice expiry has passed so expired
        # invoices release their headroom and paid ones stay counted.
        self.refresh_sale_lots(slug, only_past_expiry=True)
        standing = self.stake.standing(account)
        tier = self.tier_for(sale, self.stake.policy.for_stake(standing["stake_atoms"]))
        height = self.height(strict=sale.close_is_height())
        # A wallet's receive code (`bitcoin:<address>?…`) names the address
        # the tokens go to; the rest of it is for other payments.
        code = str(body.get("token_address") or "")
        if code.lower().startswith("bitcoin:"):
            body = dict(body, token_address=code.split(":", 1)[1].split("?", 1)[0])
        # A sale that vests pays each lot into the buyer's wallet as a holding
        # that cannot move before the vesting date, named by the buyer's key:
        # the key named, or else the one the buyer signed in with, which is a
        # key of the wallet that signed (each of our wallets looks up what is
        # paid to the keys it signs with). Its address is where a lot goes if
        # the vesting date has passed by the time the payment arrives.
        buyer_key = None
        if ln.vest_locktime:
            buyer_key = str(body.get("buyer_key") or account or "").lower()
            if len(buyer_key) != 66 or buyer_key[:2] not in ("02", "03"):
                raise PlatformError("this sale vests, so its tokens are paid to a key of your "
                                    "wallet: sign in with the wallet that receives them")
            try:
                bytes.fromhex(buyer_key)
            except ValueError:
                raise PlatformError("the buyer key is not hex")
            if not (body.get("token_address") or body.get("token_script_pubkey")):
                body = dict(body, token_script_pubkey="0014" + AUTH.hash160(bytes.fromhex(buyer_key)).hex())
        buyer_spk = self._spk(body, "token_script_pubkey", "token_address", "where your tokens go")
        # Reserve the buyer's cap headroom and unpaid-order slot under the lock
        # BEFORE calling out over HTTP, so parallel requests cannot race past
        # the tier cap or the per-buyer unpaid limit.
        pending_id = secrets.token_hex(16)
        with self.lock:
            plan = sale.plan_buy(account, tier, token_atoms=body.get("token_atoms"),
                                 height=height)
            try:
                sale.check_lot_capacity(account)
            except S.SaleError as e:
                raise PlatformError(str(e))
            dest = sale.cov.destination(buyer_spk)
            placeholder = {"pending": True, "pending_id": pending_id,
                           "payment_hash": "pending:" + pending_id,
                           "account": account, "token_atoms": plan.token_atoms,
                           "payment_atoms": plan.payment_atoms,
                           "state": S.LOT_AWAITING, "created_at": int(time.time())}
            sale.add_lot(placeholder)
        req = {"slug": slug, "token_atoms": plan.token_atoms, "dest_spk": dest.hex(),
               "refund_spk": buyer_spk}
        if buyer_key:
            req["buyer_key"] = buyer_key
        lot = None
        try:
            inv = self._receiver(ln, "/invoice", req)
            sats = ln.sats_for(plan.token_atoms)
            if int(inv.get("amount_msat") or 0) != sats * 1000:
                raise PlatformError("the receiver's invoice is not for the published BTC price "
                                    "(%s msat asked, %d expected); do not pay it"
                                    % (inv.get("amount_msat"), sats * 1000))
            raw_hash = inv.get("payment_hash")
            h = raw_hash.lower() if isinstance(raw_hash, str) else ""
            if not TXID_RE.fullmatch(h):
                raise PlatformError("the receiver's invoice did not carry a 64-hex payment hash")
            now = int(time.time())
            lot = {"payment_hash": h, "account": account, "token_atoms": plan.token_atoms,
                   "payment_atoms": plan.payment_atoms, "state": S.LOT_AWAITING,
                   "sats": sats, "bolt11": inv.get("bolt11"),
                   "expires_at": int(inv.get("expires_at") or (now + 600)),
                   "dest_spk": dest.hex(), "refund_spk": buyer_spk, "created_at": now}
            if buyer_key:
                lot["buyer_key"] = buyer_key
            with self.lock:
                sale.drop_pending_lot(pending_id)
                if any(x.get("payment_hash") == h for x in sale.lots):
                    lot = None
                    raise PlatformError("the receiver reused a payment hash already recorded on this sale")
                sale.add_lot(lot)
        finally:
            if lot is None:
                with self.lock:
                    sale.drop_pending_lot(pending_id)
        self.save()
        return {"lot": self._lot_json(sale, lot),
                "next": "pay the invoice from any Lightning wallet; the tokens are delivered "
                        + ("to your wallet, where they cannot move before the vesting date"
                           if buyer_key else "to your address")
                        + ", and until they are, nobody has your BTC"}

    def _lot_json(self, sale, lot):
        ln = sale.terms.lightning
        out = {"payment_hash": lot["payment_hash"], "token_atoms": S.atoms_out(lot["token_atoms"]),
               "sats": lot["sats"], "bolt11": lot["bolt11"], "invoice_expires_at": lot["expires_at"],
               "lock_timeout_seconds": ln.timeout_seconds, "vest_locktime": ln.vest_locktime or None}
        for k in ("reserve_txid", "claim_txid", "rerest_txid", "distribution_id", "buyer_key"):
            if lot.get(k):
                out[k] = lot[k]
        return out

    def _find_lot(self, slug, payment_hash):
        p = self._project(slug)
        sale = p.sale
        want = str(payment_hash or "").lower()
        for lot in getattr(sale, "lots", []) if sale else []:
            if not lot.get("pending") and lot["payment_hash"] == want:
                return sale, lot
        raise PlatformError("no such order on this sale")

    # The receiver's states, in the words a buyer reads.
    LIGHTNING_STATES = {"issued": "awaiting_payment", "reserved": "paid", "claiming": "paid",
                        "stocking": "paid", "boarding": "paid", "distributing": "paid",
                        "delivered": "delivered", "returned": "returned",
                        "expired": "expired", "cancelled": "refunded"}

    def lightning_status(self, slug, payment_hash):
        """Where an order stands: awaiting_payment, paid (held, being locked and
        delivered), delivered, refunded (the payment went back), returned (the
        lot went back to the sale), or expired."""
        sale, lot = self._find_lot(slug, payment_hash)
        state, changed = self._sync_lot_from_receiver(sale, lot)
        if changed:
            self.save()
        out = self._lot_json(sale, lot)
        out["state"] = state
        return out

    def lightning_claim(self, slug, payment_hash, preimage_hex):
        """The delivery of a paid lot, complete and needing no signature, for
        anyone holding the payment's secret to broadcast if the receiver has
        not: it can only pay the lot to the buyer."""
        sale, lot = self._find_lot(slug, payment_hash)
        ln = sale.terms.lightning
        if not lot.get("reserve_txid"):
            self.lightning_status(slug, payment_hash)
        if not lot.get("reserve_txid"):
            raise PlatformError("this order's lot has not been locked yet")
        try:
            pre = bytes.fromhex(str(preimage_hex or ""))
            lock = sale.cov.lock(bytes.fromhex(lot["payment_hash"]), lot["dest_spk"], lot["refund_spk"])
            t = LN.build_claim(lock, lot["reserve_txid"], 0, lot["token_atoms"], int(lot["bond_vout"]),
                               ln.bond_atoms, pre, ln.fee_allowance)
        except ValueError as e:
            raise PlatformError(str(e))
        return {"tx_hex": t.hex(), "txid": t.txid()}

    def build_buy(self, account, slug, plan_json, buyer):
        """Turn a plan into the transaction that settles it."""
        p = self._project(slug)
        if p.sale is None or not p.sale.funding:
            raise PlatformError("this sale is not funded")
        _direct_purchase_allowed(p.sale)
        if not isinstance(buyer, dict):
            raise PlatformError("buyer must be an object")
        standing = self.stake.standing(account)
        tier = self.tier_for(p.sale, self.stake.policy.for_stake(standing["stake_atoms"]))
        height = self.height(strict=p.sale.close_is_height())
        plan = p.sale.plan_buy(account, tier,
                               token_atoms=plan_json.get("token_atoms"),
                               payment_atoms=plan_json.get("payment_atoms"),
                               height=height, buyer_key=plan_json.get("buyer_key"))
        # The outpoint the plan spends has to be unspent NOW, with the mempool
        # included. Between a buy being broadcast and the watcher noticing,
        # every transaction built against the old outpoint would be a double
        # spend the buyer signs for nothing.
        if self.rpc is not None:
            try:
                out = self.rpc.txout(p.sale.funding["txid"], p.sale.funding["vout"])
            except Exception as e:
                raise PlatformError("the Sequentia node could not be asked whether "
                                    "the sale's tokens are still resting: %s" % e)
            if out is None:
                self.on_stale()
                raise PlatformError(
                    "the sale's tokens have just moved: another purchase is "
                    "pending or has confirmed, and the sale carries on from a "
                    "new outpoint once it is seen. Price it again in a minute")
        buyer = dict(buyer)
        buyer["token_script_pubkey"] = self._spk(buyer, "token_script_pubkey",
                                                 "token_address", "where your tokens go")
        if buyer.get("change_address") or buyer.get("change_script_pubkey"):
            buyer["change_script_pubkey"] = self._spk(buyer, "change_script_pubkey",
                                                      "change_address", "where your change goes")
        else:
            # A buyer who names only where the tokens go means the same wallet
            # for the change. Refusing instead would be a refusal over a field
            # whose answer was already given, and change with nowhere to go is
            # burned value.
            buyer["change_script_pubkey"] = buyer["token_script_pubkey"]
        buyer["inputs"] = self.verify_buyer_inputs(buyer.get("inputs"))
        fee_asset = self.resolve_asset(buyer.get("fee_asset") or p.sale.terms.payment_asset)
        buyer["fee_asset"] = fee_asset
        self.check_fee_asset(fee_asset, buyer.get("fee_atoms"))
        self.check_fee_atoms(p.sale, buyer.get("fee_atoms"),
                             n_inputs=len(buyer["inputs"]), fee_asset=fee_asset)
        buyer["fee_atoms"] = S._atoms(buyer.get("fee_atoms"), "fee")
        # A purchase whose treasury credit is below the node's dust rule is
        # refused here rather than at the node, which would be after the buyer
        # had signed it.
        #
        # The rule applies to outputs in the transaction's FEE asset and to no
        # others (policy.cpp, IsStandardTx), so a buyer paying the fee in
        # something else is not subject to it -- and refusing them would be
        # Levo inventing a rule the chain does not have.
        floor = self.dust_atoms(p.sale.terms.payment_asset,
                                spk_len=self._treasury_spk_len(p.sale.terms)) \
            if fee_asset == p.sale.terms.payment_asset else None
        if floor and plan.treasury_atoms < floor:
            raise PlatformError(
                "this purchase pays %s to the treasury, and a node will not "
                "relay an output that small in the asset the fee is paid in. "
                "Buy a larger lot -- %s is the least that will move -- or pay "
                "the fee in another asset"
                % (p.sale.payment(plan.treasury_atoms), p.sale.payment(floor)))
        vests = bool(p.sale.terms.lightning is not None and p.sale.terms.lightning.vest_locktime)
        if p.sale.terms.has_fee and not vests and plan.fee_atoms > 0 and fee_asset == p.sale.terms.payment_asset:
            fee_floor = self.dust_atoms(p.sale.terms.payment_asset,
                                        spk_len=len(p.sale.terms.fee_prog) // 2 + 2)
            if fee_floor and plan.fee_atoms < fee_floor:
                raise PlatformError(
                    "this purchase pays %s to the platform fee collector, below "
                    "the relay dust floor of %s. Buy a larger lot or pay the "
                    "network fee in another asset"
                    % (p.sale.payment(plan.fee_atoms), p.sale.payment(fee_floor)))
        built = TX.build_buy(p.sale, plan, buyer, hrp=self.hrp)
        capped = None
        if p.sale.capped:
            built, capped = self._capped_build(p.sale, plan, built)
        # Remembered before it is handed over, so the watcher can attribute it
        # when it lands whether or not the buyer comes back to confirm. What is
        # remembered is the plan, not the buyer's inputs: the ledger takes the
        # treasury credit from the chain when it records.
        with self.lock:
            p.sale.note_build(built["txid"], account, plan.token_atoms, plan.payment_atoms,
                              spends=p.sale.funding, capped=capped)
        self.save()
        built["token_atoms"] = plan.token_atoms
        built["payment_atoms"] = plan.payment_atoms
        if p.sale.terms.has_fee:
            built["treasury_atoms"] = plan.treasury_atoms
            built["fee_atoms"] = plan.fee_atoms
            built["fee_bps"] = p.sale.terms.fee_bps
        built["remainder_atoms"] = plan.remainder_atoms
        built["fee"] = self.fee_advice(p.sale, n_inputs=len(buyer["inputs"]),
                                       fee_asset=fee_asset,
                                       vsize=built.get("vsize_estimate"))
        built["fee"]["paying_atoms"] = int(buyer["fee_atoms"])
        return built

    # A purchase from a capped sale signed by the buyer's wallet. The covenant
    # input needs the buyer's signature over the whole transaction, so the
    # transaction is the wallet's to build: levod hands its contract engine
    # (the Sequentia Wallet Kit's lwk_contracts, behind signContractSpend) the
    # template, the sale's instance in its current state, the coin, the
    # buyer's leaf and proof, and the outputs the covenant requires. The
    # engine recomputes the sale's address from the instance, checks the cap,
    # runs the program against the final transaction, shows the purchase under
    # the five-point rule, and signs only with the wallet's own contract key,
    # which must be the buyer's key on the list. The wallet adds its own coins
    # for the payment and the fee. levod signs nothing and sees nothing it
    # could sign with.
    WALLET_PURCHASE_VSIZE = 1300        # measured 1,233 vB (contracts harness c1), rounded up

    def fee_rates(self):
        """Every asset the node accepts for fees, by id, with the fee rate in
        atoms of that asset per 1,000 vB at the node's relay floor."""
        if self.rpc is None:
            return {}
        try:
            floor = self.rpc.min_relay_fee_atoms_per_kvb()
            rates = self.rpc.call("getfeeexchangerates") or {}
        except Exception:
            return {}
        labels = self._labels()
        out = {}
        for k, rate in rates.items():
            asset = str(labels.get(k, k)).lower()
            if floor is None or not rate or not ADDR_HEX.match(asset):
                continue
            out[asset] = -(-floor * 100_000_000 // int(rate))
        return out

    def wallet_purchase(self, slug, buyer_key=None, token_atoms=None, token_address=None,
                        fee_asset=None):
        p = self._project(slug)
        sale = p.sale
        if sale is None:
            raise PlatformError("this project has no sale")
        if not sale.capped:
            raise PlatformError("only a capped sale's purchase is signed by a wallet's contract engine; "
                                "an ordinary sale's covenant input needs no signature")
        if not sale.funding:
            raise PlatformError("this sale is not funded")
        height = self.height(strict=sale.close_is_height())
        plan = sale.plan_buy(None, None, token_atoms=token_atoms, height=height, buyer_key=buyer_key)
        if self.rpc is not None:
            try:
                out = self.rpc.txout(sale.funding["txid"], sale.funding["vout"])
            except Exception as e:
                raise PlatformError("the Sequentia node could not be asked whether the sale's tokens "
                                    "are still resting: %s" % e)
            if out is None:
                self.on_stale()
                raise PlatformError("the sale's tokens have just moved: another purchase is pending or "
                                    "has confirmed. Price it again in a minute")
        if not token_address:
            raise PlatformError("token_address: where your tokens go, an address of your wallet")
        try:
            token_spk = ADDR.to_script_pubkey(str(token_address).strip(), self.hrp).hex()
        except ValueError as e:
            raise PlatformError("token_address: %s" % e)
        rates = self.fee_rates()
        pay = sale.terms.payment_asset.lower()
        asset = self.resolve_asset(fee_asset).lower() if fee_asset else (pay if pay in rates else None)
        if asset is None:
            # The fee goes in the asset the buyer pays where the node accepts
            # it. It does not here, so the wallet chooses by the same rule
            # every wallet uses: the accepted asset whose largest coin covers
            # the most fees, none preferred for what it is.
            return {"needs_fee_asset": True, "fee_rates": {a: str(r) for a, r in rates.items()},
                    "why": "the node does not accept fees in the asset this sale is paid in; name "
                           "fee_asset, an asset it accepts"}
        if rates and asset not in rates:
            raise PlatformError("the node Levo reads does not accept fees in %s" % asset)
        per_kvb = rates.get(asset)
        fee = -(-self.WALLET_PURCHASE_VSIZE * per_kvb // 1000) * 2 if per_kvb else 0
        if fee <= 0:
            raise PlatformError("Levo cannot read the node's fee rate for %s" % asset)
        cov = sale.cov
        k = plan.position
        bought = list(cov.bought)
        nxt = cov.after(k, plan.token_atoms)
        genesis = self._genesis()
        token = sale.terms.token_asset.lower()
        coin = {"txid": sale.funding["txid"], "vout": int(sale.funding["vout"]),
                "script_pubkey": cov.spk(bought).hex(), "asset": token,
                "amount": int(sale.locked_atoms)}
        outputs = [{"to": "pay", "script": sale.terms.treasury_spk.hex(),
                    "asset": pay, "amount": int(plan.payment_atoms)}]
        if plan.remainder_atoms > 0:
            outputs.append({"to": "contract", "script": cov.spk(nxt).hex(), "asset": token,
                            "amount": int(plan.remainder_atoms)})
        outputs.append({"to": "wallet", "script": token_spk, "asset": token, "amount": int(plan.token_atoms)})
        outputs.append({"to": "fee", "asset": asset, "amount": int(fee)})
        lit = "[" + ", ".join("(0x%s, %s)" % (sib.hex(), "true" if left else "false")
                              for sib, left in cov.proof(k, bought)) + "]"
        request = {
            "path": "purchase", "coin": coin, "inputs": [{"is": "contract"}], "outputs": outputs,
            "spender": {"BUYER_KEY": cov.keys[k], "CAP": "%016x" % cov.caps[k],
                        "BOUGHT": "%016x" % bought[k], "AMOUNT": "%016x" % plan.token_atoms,
                        "PROOF": lit},
        }
        if plan.remainder_atoms > 0:
            request["next_slots"] = {"ALLOCATIONS": cov.root(nxt)}
        return {
            "templateHash": CAP.PIN["template_hash"],
            "instance": {"instance": 2, "template_hash": CAP.PIN["template_hash"], "params": cov.params(),
                         "slots": {"ALLOCATIONS": cov.root(bought)}, "genesis": genesis},
            "request": request,
            "fund": True,
            "purchase": {"position": k, "buyer_key": cov.keys[k], "cap_atoms": str(cov.caps[k]),
                         "bought_atoms": str(bought[k]), "token_atoms": str(plan.token_atoms),
                         "payment_atoms": str(plan.payment_atoms),
                         "remainder_atoms": str(plan.remainder_atoms),
                         "next_state_root": cov.root(nxt) if plan.remainder_atoms > 0 else None},
            "fee": {"asset": asset, "atoms": str(fee), "rate_atoms_per_kvb": str(per_kvb),
                    "vsize_estimate": self.WALLET_PURCHASE_VSIZE},
            "fee_rates": {a: str(r) for a, r in rates.items()},
        }

    def _genesis(self):
        if self.rpc is None:
            raise PlatformError("a capped sale's purchase is built against the chain, and this "
                                "levod has no node")
        return self.rpc.call("getblockhash", 0)

    def _capped_build(self, sale, plan, built):
        """The signature hash a capped purchase's buyer signs, from the
        program itself, and what `finalize_buy` needs later."""
        cov = sale.cov
        if not built.get("spent_outputs"):
            raise PlatformError("a capped sale's purchase commits to every output it spends, so "
                                "Levo needs each input's script; the node did not supply them")
        try:
            sighash = cov.sighash(built["unsigned_tx_hex"], built["spent_outputs"], 0, self._genesis())
        except CAP.CappedError as e:
            raise PlatformError(str(e))
        capped = {"position": plan.position, "amount": plan.token_atoms,
                  "bought": [int(b) for b in cov.bought],
                  "unsigned_tx_hex": built["unsigned_tx_hex"],
                  "spent_outputs": list(built["spent_outputs"])}
        built["covenant"] = {
            "kind": "capped", "input_index": 0, "sighash": sighash,
            "buyer_key": cov.keys[plan.position],
            "sign": "BIP340, with the key on the allocation list, over this sighash: the program's "
                    "sig_all_hash, which commits to this whole transaction. Recompute it before "
                    "signing (`seqc run` on the transaction), then send the signature to "
                    "finalize, which returns the transaction with this input's witness",
            "next_state_root": cov.root(cov.after(plan.position, plan.token_atoms)),
        }
        return built, capped

    def finalize_buy(self, account, slug, txid, signature):
        """A capped purchase Levo built, with the buyer's signature: the same
        transaction, its covenant input's witness in place. Levo signs
        nothing; the program is run against the transaction with that
        signature, and a purchase the program refuses is refused here, with
        its reason, before the buyer's wallet signs anything."""
        p = self._project(slug)
        if p.sale is None or not p.sale.capped:
            raise PlatformError("only a capped sale's purchase is finalized; an ordinary sale's "
                                "covenant witness is already in the transaction")
        txid = str(txid or "").strip().lower()
        with self.lock:
            build = next((dict(b) for b in p.sale.builds if b.get("txid") == txid), None)
        if build is None or not build.get("capped"):
            raise PlatformError("Levo built no capped purchase with that id, or it has been "
                                "dropped; build the purchase again")
        if build.get("account") != account:
            raise PlatformError("that purchase was built for another account")
        c = build["capped"]
        try:
            stack = p.sale.cov.witness(c["unsigned_tx_hex"], c["spent_outputs"], 0, self._genesis(),
                                       int(c["position"]), int(c["amount"]), signature,
                                       bought=c["bought"])
        except CAP.CappedError as e:
            raise PlatformError(str(e))
        tx_hex = TX.set_witness(c["unsigned_tx_hex"], 0, [bytes.fromhex(x) for x in stack])
        return {"txid": txid, "tx_hex": tx_hex,
                "next": "sign your own inputs (signrawtransactionwithwallet) and broadcast; the "
                        "covenant input's witness is final and your wallet leaves it alone"}

    def _spk(self, body, spk_key, addr_key, what):
        addr = body.get(addr_key)
        if addr:
            try:
                return ADDR.to_script_pubkey(addr, self.hrp).hex()
            except ValueError as e:
                raise PlatformError("%s: %s" % (what, e))
        spk = body.get(spk_key)
        if not spk:
            raise PlatformError("%s: give an address (%s) or a scriptPubKey (%s)"
                                % (what, addr_key, spk_key))
        if not isinstance(spk, str) or len(spk) % 2 or any(c not in "0123456789abcdefABCDEF" for c in spk):
            raise PlatformError("%s: %s must be a scriptPubKey in hex" % (what, spk_key))
        try:
            return ADDR.check_script_pubkey(spk, what)
        except ValueError as e:
            raise PlatformError(str(e))

    def build_reclaim(self, account, slug, body):
        """Sweep unsold tokens after the close. Only the project may ask."""
        with self.lock:
            built = self._build_reclaim(account, slug, body)
        self.save()
        return built

    def _build_reclaim(self, account, slug, body):
        p = self._project(slug)
        if p.issuer_account != account:
            raise NotAuthorised("only the project's issuer can reclaim its sale")
        if not isinstance(body, dict):
            raise PlatformError("send the reclaim details as an object")
        sale = p.sale
        if sale is None or not sale.funding or sale.locked_atoms <= 0 \
                or sale.status in S.FINAL or sale.status == S.GHOST:
            raise PlatformError("this sale holds nothing to reclaim")
        if self.rpc is None:
            raise PlatformError("no node connection; cannot build a reclaim")
        if sale.close_is_height():
            if not sale.has_closed(height=self.height(strict=True)):
                raise PlatformError(
                    "this sale has not closed yet: it closes at block %d and "
                    "the chain is at %d. The covenant will reject a reclaim "
                    "before its close" % (sale.terms.close_locktime, self.height()))
        else:
            # The chain judges a time locktime against median time past, which
            # trails the wall clock by a few blocks. A reclaim built before the
            # chain's clock reaches the close is rejected as non-final.
            mtp = self.median_time()
            now = mtp if mtp is not None else time.time()
            if not sale.has_closed(now=now):
                wait = int(sale.terms.close_locktime - now)
                raise PlatformError(
                    "this sale has not closed yet by the chain's clock: %s to go. "
                    "The covenant will reject a reclaim before its close"
                    % _duration(max(wait, 60)))
        genesis = self.rpc.call("getblockhash", 0)
        dest = self._spk(body, "destination_script_pubkey", "destination_address",
                         "where the reclaimed tokens go")
        # Change from the fee inputs, if any, and a separate address on
        # purpose: the destination may be a wallet that credits only the token.
        change = None
        if body.get("change_address") or body.get("change_script_pubkey"):
            change = self._spk(body, "change_script_pubkey", "change_address",
                               "where the change from your fee inputs goes")
        fee_inputs = self.verify_buyer_inputs(body.get("fee_inputs"))
        fee_asset = self.resolve_asset(body.get("fee_asset") or sale.terms.payment_asset)
        fee_atoms = body.get("fee_atoms")
        self.check_fee_asset(fee_asset, fee_atoms)
        self.check_fee_atoms(sale, fee_atoms, n_inputs=len(fee_inputs),
                             fee_asset=fee_asset, kind="reclaim")
        built = TX.build_reclaim(
            sale,
            destination_spk=dest,
            fee_inputs=fee_inputs,
            fee_atoms=fee_atoms,
            fee_asset=fee_asset,
            genesis_hash=genesis,
            locktime=body.get("locktime"),
            change_spk=change)
        # The transaction id is fixed before any signature is added, so the
        # watcher can recognise this reclaim on chain by its output 0 and call
        # the sale reclaimed rather than merely empty.
        built["fee"] = self.fee_advice(sale, n_inputs=len(fee_inputs),
                                       fee_asset=fee_asset,
                                       vsize=built.get("vsize_estimate"),
                                       kind="reclaim")
        built["fee"]["paying_atoms"] = int(fee_atoms)
        sale.note_reclaim(built["txid"])
        return built

    def record_purchase(self, account, slug, txid, token_atoms, payment_atoms, input_index=None):
        """Record a purchase against the account's allocation for this sale.

        This writes the ALLOCATION LEDGER and nothing else. The watcher owns
        what the sale is -- how much is left, where it rests, whether it is
        finished -- because the chain is the only thing that actually knows,
        and purchases happen that never pass through here at all.

        The ledger is the one thing the per-buyer cap rests on, so it takes
        only what a purchase can honestly be: a named transaction, a positive
        amount, and never less than the covenant's price for the tokens named.
        A purchase whose treasury output has already been spent cannot be
        checked and is still recorded, because it happened and refusing would
        only cost the buyer their own headroom. One that visibly pays somebody
        else is refused, so a mistyped txid does not consume an allocation.
        """
        with self.lock:
            recorded = self._record_purchase(account, slug, txid, token_atoms,
                                             payment_atoms, input_index=input_index)
        # The purchase is already in the ledger in memory, so a save that fails
        # here does not un-record it: `store.write_error` and `store.dirty`
        # carry that to the health endpoint and to the watcher's retry, and the
        # buyer is told what is true, which is that their purchase was taken.
        # The nudge comes after the save so the watcher cannot write first.
        self.save()
        self.on_stale()
        return recorded

    def attribute_build(self, slug, build):
        """Record a purchase Levo built, now that its treasury credit is on chain.

        Called by the watcher, under no lock of its own. Returns True when the
        ledger took it (or already had it), False when the node has not seen
        the transaction yet -- keep waiting -- and raises PlatformError for a
        build that can never be recorded, which the caller drops.
        """
        with self.lock:
            try:
                self._record_purchase(build["account"], slug, build["txid"],
                                      build["token_atoms"], build["payment_atoms"],
                                      planned=True)
            except NotYetSeen:
                return False
            self._project(slug).sale.forget_build(build["txid"])
        return True

    # --- takes from leaves (leaves.py) -----------------------------------

    def leaf_order(self, slug):
        """The sale as an order a buyer's wallet takes from leaves, at the
        outpoint it rests at, or why it cannot be bought that way here."""
        p = self._project(slug)
        with self.lock:
            sale = p.sale
            why = LV.fillable(sale)
            if why is None and self.leaf_operator is None:
                why = "this Levo follows no leaf operator, so it could not attribute a take to its buyer"
            if why is None and not sale.is_open(height=self.height(), now=self.median_time()):
                why = "the sale is not open"
            if why:
                return {"fillable": False, "why": why}
            return {"fillable": True, "order": {"covenant": LV.order_form(sale)},
                    "min_lot": S.atoms_out(sale.terms.min_lot),
                    "locked_atoms": S.atoms_out(sale.locked_atoms)}

    def note_take(self, account, slug, take_id):
        """Records a take from leaves of this sale against the account that
        names it, from the operator's own status of it.

        The take is the buyer wallet's, made with the operator; Levo only reads
        it, refuses one that is not a purchase from this sale at its price, and
        follows it from then on (the watcher): it counts against the account's
        allocation once its round is in a block, and holds the account's
        headroom while it is on its way. A take counts once, for whoever named
        it first."""
        if self.leaf_operator is None:
            raise PlatformError("this Levo follows no leaf operator, so it cannot read a take")
        take_id = str(take_id or "").strip().lower()
        if not LV.TAKE_ID.match(take_id):
            raise PlatformError("take must be the 64-hex id the wallet answered for it")
        p = self._project(slug)
        sale = p.sale
        why = LV.fillable(sale)
        if why:
            raise PlatformError("this sale cannot be bought from leaves: %s" % why)
        standing = self.stake.standing(account)
        tier = self.tier_for(sale, self.stake.policy.for_stake(standing["stake_atoms"]))
        if not tier.cap_atoms:
            raise NotAuthorised(
                "your tier has no allocation in a sale, so a take of it cannot be "
                "recorded against you. The take itself is the operator's either way")
        with self.lock:
            known = sale.take(take_id)
            if known is not None:
                if known.get("account") != account:
                    raise PlatformError("that take is already recorded against another account. "
                                        "A take counts once, for whoever named it first")
                return {"recorded": True, "already_recorded": True, "take": dict(known)}
        try:
            st = self.leaf_operator.take(take_id)
            got = LV.read_take(st, sale)
        except LV.LeafError as e:
            raise PlatformError(str(e))
        if got["state"] in ("void", "expired"):
            raise PlatformError("the operator will not run that take: %s" % (got.get("reason") or got["state"]))
        with self.lock:
            known = sale.take(take_id)
            if known is not None:
                if known.get("account") != account:
                    raise PlatformError("that take is already recorded against another account. "
                                        "A take counts once, for whoever named it first")
                return {"recorded": True, "already_recorded": True, "take": dict(known)}
            try:
                entry = sale.note_take(take_id, account, got["token_atoms"], got["payment_atoms"],
                                       got["order"], got["locked"])
            except S.SaleError as e:
                raise PlatformError(str(e))
            allowance = sale.allowance_for(account, tier)
        self.save()
        self.on_stale()
        return {"recorded": True, "take": dict(entry),
                "allowance_remaining_atoms": allowance,
                "how_it_counts": "the take counts against your allocation once its round "
                                 "is in a block of the chain, and holds that much of your "
                                 "headroom until then; a round undone by an anchor rollback "
                                 "counts again once it is mined again"}

    def takes_of(self, account, slug):
        p = self._project(slug)
        with self.lock:
            sale = p.sale
            if sale is None:
                raise NotFound("this project has no sale")
            mine = [dict(t) for t in sale.takes if t.get("account") == account]
        return {"slug": slug, "takes": mine[::-1]}

    def _record_purchase(self, account, slug, txid, token_atoms, payment_atoms,
                         planned=False, input_index=None):
        p = self._project(slug)
        sale = p.sale
        if sale is None:
            raise PlatformError("this project has no sale")
        if sale.status in (S.DRAFT, S.GHOST):
            raise PlatformError("this sale is not funded, so nothing can have been bought")
        txid = str(txid or "").lower()
        if not TXID_RE.match(txid):
            raise PlatformError("txid must be the 64-hex id of the purchase transaction")
        try:
            token_atoms = S._atoms(token_atoms, "token_atoms")
            payment_atoms = S._atoms(payment_atoms, "payment_atoms")
        except S.SaleError as e:
            raise PlatformError(str(e))
        if token_atoms <= 0 or payment_atoms <= 0:
            raise PlatformError("a purchase has a positive token amount and a positive payment")
        standing = self.stake.standing(account)
        tier = self.tier_for(sale, self.stake.policy.for_stake(standing["stake_atoms"]))
        # A purchase Levo planned passed this gate when it was planned. A stake
        # that has since moved does not un-make the purchase, and a ledger
        # that refused it would hand the account its headroom back.
        if not tier.cap_atoms and not planned:
            raise NotAuthorised(
                "the ledger records a purchase against your allocation, and "
                "your tier has none. Stake to a tier that may buy, then record "
                "it -- the purchase itself is on chain either way, and the "
                "watcher reads the sale from there")
        if sale.round_of(txid):
            raise PlatformError(
                "transaction %s is a round that fills this sale for buyers paying "
                "from leaves; each of them is recorded by its take, not by the "
                "round's transaction" % txid)
        owner = sale.recorded_by(txid)
        if owner is not None and owner != account:
            raise PlatformError(
                "that transaction is already recorded against another account. "
                "A purchase counts once, for whoever recorded it first")
        already = (next((e for e in sale.purchases.get(account, []) if e.get("txid") == txid), None)
                   if owner == account else None)
        if already is not None:
            # The same purchase, recorded again: it counted once and counts
            # once. Answer as the first call did rather than double the ledger.
            return {"recorded": True, "purchase": already, "already_recorded": True,
                    "treasury_payment_verified": already.get("verified"),
                    "committed_atoms": sale.allocations.get(account, 0),
                    "allowance_remaining_atoms": sale.allocation_remaining(account, tier),
                    "sale_status": "the watcher reads this from the chain; a purchase "
                                   "moves it whether or not it was recorded here"}
        if len(sale.purchases.get(account, [])) >= MAX_PURCHASES_PER_ACCOUNT:
            raise PlatformError(
                "this account has already recorded %d purchases of this sale, "
                "which is as many as the ledger keeps. The allocation ledger is "
                "Levo's cap bookkeeping; the purchases themselves are on chain"
                % MAX_PURCHASES_PER_ACCOUNT)
        if token_atoms > sale.terms.total_atoms:
            raise PlatformError(
                "that is more of the token than the sale ever held (%s), so no "
                "such purchase was made"
                % sale.tokens(sale.terms.total_atoms))
        if token_atoms < sale.terms.min_lot:
            raise PlatformError(
                "the covenant refuses a purchase below its minimum purchase of %s, "
                "so no purchase of %s can have been made from this sale"
                % (sale.tokens(sale.terms.min_lot), sale.tokens(token_atoms)))
        # The covenant charged at least this much; a lower figure would be a
        # way to consume less headroom than the purchase used.
        payment_atoms = max(payment_atoms, sale.terms.cost_for(token_atoms))

        # The covenant spent at input k pays the treasury at output 2k and
        # re-rests the remainder at 2k+1. Levo builds its purchases with the
        # sale at input 0; one built elsewhere names its k.
        k = 0
        if input_index is not None:
            try:
                k = int(input_index)
            except (TypeError, ValueError):
                k = -1
            if isinstance(input_index, bool) or k < 0 or k > 255:
                raise PlatformError("input must be the index, 0 to 255, at which the purchase spends the sale")
        treasury_idx = sale.terms.treasury_vout(k)
        remainder_idx = sale.terms.remainder_vout(k)
        fee_idx = sale.terms.fee_vout(k)
        verified = None
        if self.rpc is not None:
            try:
                out = self.rpc.txout(txid, treasury_idx)
            except Exception:
                out = None
            if out is None and not self._node_has_seen(txid):
                # Recording spends the caller's own headroom in this sale, and
                # nothing gives it back, so a transaction this node has never
                # heard of is refused. It may simply not have arrived yet:
                # Levo's node is not the node the buyer broadcast to, and a
                # transaction takes a moment to cross the network. Nothing is
                # lost by waiting -- the purchase is already on chain, the
                # watcher will move the sale whatever happens here, and the
                # record can be made at any time afterwards.
                raise NotYetSeen(
                    "the node Levo reads has not seen %s yet. If you have just "
                    "broadcast it, wait a few seconds and record it again; the "
                    "purchase itself is on chain either way, and this is only "
                    "the allocation ledger. If you have not broadcast it, do "
                    "that first: recording spends your allocation in this sale "
                    "and cannot be undone" % txid)
            if out is not None:
                spk = ((out.get("scriptPubKey") or {}).get("hex") or "").lower()
                want = TX.treasury_script_pubkey(sale.terms).hex()
                verified = (spk == want)
                if verified:
                    # The treasury credit (plus the platform fee output when
                    # fee split is enabled) IS the payment. Reading it from the
                    # chain rather than from the caller keeps the ledger, and
                    # every cap measured against it, equal to what was paid.
                    paid = _value_atoms(out)
                    if paid and (out.get("asset") or "").lower() == sale.terms.payment_asset:
                        if sale.terms.has_fee and fee_idx is not None:
                            try:
                                fout = self.rpc.txout(txid, fee_idx)
                            except Exception:
                                fout = None
                            if fout is not None:
                                fspk = ((fout.get("scriptPubKey") or {}).get("hex") or "").lower()
                                if fspk == sale.terms.fee_spk.hex() and (fout.get("asset") or "").lower() == sale.terms.payment_asset:
                                    paid += _value_atoms(fout) or 0
                        payment_atoms = max(payment_atoms, paid)
                if not verified:
                    raise PlatformError(
                        "transaction %s does not pay this sale's treasury at "
                        "output %d, so it is not a purchase of this sale with "
                        "the sale at input %d" % (txid, treasury_idx, k))

        entry = sale.record_purchase(account, payment_atoms, token_atoms,
                                     txid=txid, verified=verified)
        if k:
            entry["input"] = k
        # Recorded by hand or seen by the watcher, once is enough.
        sale.forget_build(txid)
        # A partial buy re-rests the remainder at the covenant's remainder slot.
        # Telling the watcher where to look lets it see the remainder in the
        # mempool, so the sale moves as soon as the buy is broadcast.
        sale.expect_remainder_at(txid, remainder_idx)
        return {
            "recorded": True,
            "purchase": entry,
            "treasury_payment_verified": verified,
            "committed_atoms": sale.allocations[account],
            "allowance_remaining_atoms": sale.allocation_remaining(account, tier),
            "sale_status": "the watcher reads this from the chain; a purchase "
                           "moves it whether or not it was recorded here",
        }

    # --- reads --------------------------------------------------------------

    def project(self, slug):
        """One listing by its page name, or NotFound."""
        return self._project(slug)

    @property
    def hrp(self):
        return self._hrp() if callable(self._hrp) else self._hrp

    def _resolve_fee_address(self):
        if not self._fee_address:
            return None
        # An explicit address is what it says: the network is only asked for
        # when the symbolic preset has to be expanded.
        if self._fee_address.lower() != ADDR.STAKER_FEE_DRIP_ALIAS:
            return self._fee_address
        net_src = self._fee_network if self._fee_network is not None else self._hrp
        net = net_src() if callable(net_src) else net_src
        if net is None:
            raise ValueError("the node has not reported its chain yet, so %r cannot "
                             "be resolved; set LEVOD_HRP or LEVOD_CHAIN, or retry "
                             "once the node answers" % ADDR.STAKER_FEE_DRIP_ALIAS)
        return ADDR.resolve_fee_address(self._fee_address, net)

    @property
    def fee_address(self):
        return self._resolve_fee_address()

    def _project(self, slug):
        p = self.projects.get(slug)
        if p is None:
            shown = re.sub(r"[^a-z0-9-]", "?", str(slug or "").lower())[:40]
            raise NotFound("no sale is listed as %s" % (shown or "an empty name"))
        return p

    def public_projects(self, status=None, q=None, sort="new", limit=None,
                        offset=0, operator=False):
        """The board: everything but the long description, which the detail
        page carries.

        This is what every visitor downloads first, so it answers in pages and
        takes the question the reader is actually asking -- what can I buy now,
        what closes soonest, where is the one I am looking for -- rather than
        handing over every listing ever made and leaving the sorting to the
        browser.
        """
        h = self.height()
        # The wall clock, which is what every other status site uses. The
        # chain's median time past trails it by half a block window and stops
        # entirely when blocks stall, so a board that asked the chain and a
        # sale page that asked the clock answered "has it closed?" differently
        # about the same sale, minutes apart. The chain's clock stays where it
        # is needed -- the reclaim gate, where the answer has to be one the
        # node will accept.
        now = None
        wanted = (status or "all").lower()
        allowed = SALE_FILTERS + (OPERATOR_STATUSES if operator else ())
        if wanted not in allowed:
            raise PlatformError("status must be one of: %s" % ", ".join(sorted(allowed)))
        sort = (sort or "new").lower()
        if sort not in SALE_SORTS:
            raise PlatformError("sort must be one of: %s" % ", ".join(SALE_SORTS))
        # Normalised the same way the names it searches were: a project typed
        # in one Unicode form and a search typed in another are the same word
        # to a reader, and were two different strings here.
        needle = unicodedata.normalize("NFC", str(q or "")).strip().lower()[:80]
        items = []
        # A listing created or withdrawn while this runs would otherwise change
        # the map mid-iteration and take the whole board down with a 500.
        with self.lock:
            everything = list(self.projects.values())
        for p in everything:
            if p.hidden and not operator:
                continue
            if wanted == "hidden" and not p.hidden:
                continue
            if not self._matches(p, wanted, h, now):
                continue
            # The asset id is searchable too: a ticker is free text any lister
            # may choose and two sales can carry the same one, but a buyer
            # holding an id from their wallet is holding the one thing that
            # names the token, and could not find its sale with it.
            haystack = " ".join(filter(None, [p.slug, p.name, p.ticker, p.summary,
                                               p.sale.terms.token_asset if p.sale else None]))
            if needle and needle not in haystack.lower():
                continue
            items.append(p)
        items.sort(key=self._order(sort, h, now))
        total = len(items)
        offset = max(0, int(offset or 0))
        # A page size is always applied. Without one the board hands back every
        # listing ever made, which is fine with two and not with two thousand.
        limit = DEFAULT_PAGE if limit is None else max(1, min(int(limit), MAX_PAGE))
        items = items[offset:offset + limit]
        out = []
        for p in items:
            d = p.to_json(height=h, now=now)
            d.pop("description", None)
            if not operator:
                d.pop("hidden", None)     # a visitor is told about what is there
            if p.sale:
                d["address"] = self.sale_address(p.sale)
            out.append(d)
        return {"projects": out, "total": total, "offset": offset,
                "limit": limit, "status": wanted, "sort": sort,
                "query": needle or None}

    def _matches(self, p, wanted, height, now):
        if wanted in ("all", "hidden"):
            return True
        sale = p.sale
        shown = sale.shown_status(height=height, now=now) if sale else None
        if wanted == "open":
            return shown in (S.LIVE, S.PARTIAL)
        if wanted == "draft":
            return sale is None or shown in (S.DRAFT, S.GHOST)
        if wanted == "finished":
            return shown in (S.SOLD_OUT, S.CLOSED, S.RECLAIMED)
        return True

    def _order(self, sort, height, now):
        """How the board is sorted. Newest first by default; a sale that is
        about to close is the one a reader can still act on, so that is the
        other order worth having."""
        if sort == "closing":
            far = float("inf")

            def key(p):
                sale = p.sale
                if not sale or sale.shown_status(height=height, now=now) not in (S.LIVE, S.PARTIAL):
                    return (1, far, -p.created_at)
                # As a moment, not as a raw locktime: see Sale.closes_at.
                return (0, sale.closes_at(height=height, now=now), -p.created_at)
            return key
        if sort == "progress":
            def key(p):
                sale = p.sale
                total = sale.terms.total_atoms if sale and sale.terms.total_atoms else 0
                share = (sale.sold_atoms / total) if (sale and total) else -1
                return (-share, -p.created_at)
            return key
        return lambda p: -p.created_at

    def set_visibility(self, account, slug, hidden=None, notice=None):
        """An operator's control over what this Levo advertises.

        It reaches exactly as far as the page: hiding a listing does not touch
        the covenant, which anyone can still buy from with the terms alone.
        Saying so plainly is the point -- an operator who could stop a sale
        would be a party to it.
        """
        if account not in self.operators:
            raise NotAuthorised("only an operator of this Levo can flag a listing")
        with self.lock:
            p = self._project(slug)
            if hidden is not None:
                p.hidden = bool(hidden)
            if notice is not None:
                p.notice = _text(notice, "notice", 400, oneline=True) or None
            # An action taken on somebody else's listing carries who took it
            # and when. Without that, a notice on a project's page is a
            # sentence from nobody, and an operator cannot answer for it.
            if hidden is not None or notice is not None:
                p.flagged_by = account
                p.flagged_at = int(time.time())
        self.save()
        return p

    def projects_of(self, account, limit=None, offset=0):
        h = self.height()
        out = []
        with self.lock:
            mine = sorted((p for p in self.projects.values()
                           if p.issuer_account == account),
                          key=lambda x: -x.created_at)
        total = len(mine)
        offset = max(0, int(offset or 0))
        limit = DEFAULT_PAGE if limit is None else max(1, min(int(limit), MAX_PAGE))
        for p in mine[offset:offset + limit]:
            d = p.to_json(height=h)
            d.pop("description", None)      # the detail page carries it
            if p.sale:
                d["address"] = self.sale_address(p.sale)
                d["lock"] = self.lock_instructions(p) if p.sale.status in (S.DRAFT, S.GHOST) else None
            out.append(d)
        return {"projects": out, "total": total, "offset": offset, "limit": limit}

    def positions(self, account, tier, limit=None, offset=0):
        """What this account has put into each sale, and what it may still put."""
        h = self.height()
        out = []
        with self.lock:
            everything = sorted(self.projects.values(), key=lambda x: -x.created_at)
        offset = max(0, int(offset or 0))
        limit = DEFAULT_PAGE if limit is None else max(1, min(int(limit), MAX_PAGE))
        seen = 0
        for p in everything:
            sale = p.sale
            if sale is None:
                continue
            committed = sale.allocations.get(account, 0)
            purchases = [e for e in sale.purchases.get(account, [])
                         if not e.get("voided") and not e.get("undone")]
            takes = [dict(t) for t in sale.takes if t.get("account") == account]
            if not committed and not purchases and not takes:
                continue
            seen += 1
            if seen <= offset:
                continue
            if len(out) >= limit:
                continue
            out.append({
                "slug": p.slug, "name": p.name, "ticker": p.ticker,
                "payment": {"asset": sale.terms.payment_asset, "label": sale.payment_label,
                            "decimals": sale.payment_decimals},
                "decimals": p.decimals,
                "status": sale.shown_status(height=h),
                "committed_atoms": committed,
                "tokens_atoms": sum(int(e["token_atoms"]) for e in purchases),
                "cap_atoms": tier.cap_atoms,
                "allowance_remaining_atoms": sale.allowance_for(account, tier),
                # The newest first, and only a page of them: an account that has
                # bought a hundred times does not need all hundred to see where
                # it stands, and the whole ledger for one sale is its own route.
                "purchases": purchases[-PURCHASES_SHOWN:][::-1],
                "purchases_total": len(purchases),
                # Its takes from leaves, wherever they stand; only a confirmed
                # one is among the purchases above.
                "takes": takes[-PURCHASES_SHOWN:][::-1],
            })
        return {"positions": out, "total": seen, "offset": offset, "limit": limit}

    def sale_address(self, sale):
        # The address is a pure function of the script and the prefix, and a
        # board of fifty listings encoded fifty of them on every request; the
        # bech32 arithmetic was most of what a board request cost.
        cached = getattr(sale, "_address", None)
        if cached and cached[0] == self.hrp:
            return cached[1]
        addr = ADDR.from_script_pubkey(sale.script_pubkey, self.hrp)
        sale._address = (self.hrp, addr)
        return addr

    @property
    def version(self):
        """A number that changes whenever the platform's state does.

        Every mutation saves, and the store numbers each snapshot it builds, so
        this moves on every listing, lock, purchase, flag and watcher change --
        which is what makes it safe to key a cache on.
        """
        return getattr(self.store, "_version", 0)

    def resolve_asset(self, asset, what="fee_asset"):
        """A 64-hex asset id from what the caller wrote.

        Wallets and the node show assets by label, so a caller naturally sends
        "USDX" where an id is meant. Taking the label here turns a transaction
        that would be built against the label as if it were an id -- and fail
        with a message about an asset nobody has -- into the asset they meant.
        """
        text = str(asset or "").strip()
        if ASSET_RE.match(text):
            return text.lower()
        # `dumpassetlabels` answers label -> asset id.
        for label, aid in (self._labels() or {}).items():
            if str(label).lower() == text.lower() and ASSET_RE.match(str(aid) or ""):
                return str(aid).lower()
        raise PlatformError(
            "%s: %r is neither a 64-character asset id nor a label this node "
            "knows. The node lists the labels it has (dumpassetlabels)."
            % (what, text))

    def dust_atoms(self, asset, spk_len=34):
        """The smallest output of `asset` a node will relay, in atoms.

        A node drops a transaction carrying an output worth less than what it
        would cost to spend it -- three times over, since the rule is written
        as the fee for the output plus a minimum spending input, at a fixed
        rate. The rate is not something a node reports, so it is a deployment
        setting here, defaulting to the node's own compiled-in figure of 100
        reference units per kvB.

        Returns None when the node cannot price the asset, which is the same
        answer the fee floor gives: unknown, so do not refuse anything.
        """
        try:
            rates = self.rpc.call("getfeeexchangerates") or {} if self.rpc else {}
        except Exception:
            return None
        rate = _rate_for(rates, str(asset).lower(), self._labels())
        if not rate:
            return None
        # An explicit Elements output: asset (33), value (9), nonce (1), the
        # length byte, the program -- and the 67 bytes the rule adds for the
        # input that would one day spend it.
        size = 33 + 9 + 1 + 1 + int(spk_len) + 67
        units = -(-DUST_RELAY_UNITS_PER_KVB * size // 1000)
        return -(-units * 100_000_000 // int(rate))

    def _treasury_spk_len(self, terms):
        return len(terms.treasury_prog) // 2 + 2

    def check_fee_atoms(self, sale, fee_atoms, n_inputs, fee_asset, vsize=None,
                        kind="buy"):
        """A fee has to be a whole number of atoms, and it has to be one the
        network will actually take.

        A transaction below the node's relay floor is not rejected by Levo, it
        is rejected by every node it is offered to -- after the payer has
        signed it and gone looking for why nothing happened.
        """
        # A string or a number, as the API document promises of every atom
        # count on the way in; this one refused the string.
        try:
            fee_atoms = S._atoms(fee_atoms, "fee") if fee_atoms is not None else None
        except S.SaleError:
            fee_atoms = None
        if fee_atoms is None:
            raise PlatformError(
                "the fee must be a whole number of atoms of the fee asset")
        if fee_atoms <= 0:
            raise PlatformError(
                "a transaction pays a fee: the fee must be more than 0. Ask "
                "for the current figure and use its suggested_atoms")
        advice = self.fee_advice(sale, n_inputs=n_inputs, fee_asset=fee_asset,
                                 vsize=vsize, kind=kind)
        floor = advice.get("min_atoms")
        if floor and fee_atoms < floor:
            raise PlatformError(
                "a fee of %d atoms is below what this node will relay for a "
                "transaction of %d vB, which is %d atoms; the suggested fee is "
                "%d" % (fee_atoms, advice["vsize_estimate"], floor,
                        advice.get("suggested_atoms") or floor))
        return advice

    def _node_has_seen(self, txid):
        """Whether the node knows this transaction at all.

        Absence of an answer is NOT absence of the transaction, and most nodes
        cannot answer directly: without `-txindex`, `getrawtransaction` fails
        for anything that is not in the mempool, confirmed or invented alike.
        So the question is asked three ways, and only a no from all of them
        counts: is it in the mempool, does it still have an unspent output, and
        does the node happen to have an index that knows it.

        A purchase leaves the buyer their own tokens, so "some output of it is
        unspent" is true of every recent one. The only real purchase this
        refuses is one whose every output has already been spent, and the buyer
        of that one has moved their tokens on.
        """
        if self.rpc is None:
            return True
        try:
            if txid in (self.rpc.call("getrawmempool") or []):
                return True
        except Exception:
            return True                 # cannot tell: do not refuse a real buy
        for vout in range(OUTPUTS_LOOKED_AT):
            try:
                if self.rpc.txout(txid, vout) is not None:
                    return True
            except Exception:
                return True
        try:
            return bool(self.rpc.call("getrawtransaction", txid, True))
        except Exception:
            return False                # no index, no mempool, nothing unspent

    def check_fee_asset(self, asset, fee_atoms):
        """Refuse a fee in an asset this node will not take.

        Sequentia has an open fee market: a fee may be paid in any asset the
        network accepts, and nothing -- the policy asset included -- is the
        default. That freedom means a buyer can pick an asset nobody accepts,
        and the only feedback would be a relay rejection after they signed.
        """
        if not fee_atoms or self.rpc is None:
            return
        try:
            rates = self.rpc.call("getfeeexchangerates") or {}
        except Exception:
            return                      # cannot tell; let the chain decide
        if not rates:
            return
        if _rate_for(rates, asset, self._labels()) is not None:
            return
        raise PlatformError(
            "the node Levo reads does not accept fees in %s. This chain has an "
            "open fee market, so a fee may be paid in any accepted asset and "
            "none is the default; the node lists what it takes "
            "(getfeeexchangerates)." % asset)

    def describe_inputs(self, inputs):
        """Say, for each outpoint, whether a covenant purchase can spend it.

        A wallet knows what it holds but not what a covenant can read: a
        confidential output states no amount, and the sell leaf reads the
        amount it is spending. The wallet cannot tell those apart from its own
        records either, so the page asks here rather than guessing from an
        address form -- which is how a buyer ends up being told their ordinary
        funds are confidential.
        """
        # A body that is not the documented list is refused rather than read
        # as an empty one: a string here answered 200 with nothing checked,
        # which a client would take as "none of my outputs can be spent".
        if not isinstance(inputs, list):
            raise PlatformError("outputs must be a list of {txid, vout}")
        out = []
        for i in inputs[:MAX_INPUTS]:
            if not isinstance(i, dict) or not i.get("txid") or i.get("vout") is None:
                raise PlatformError("each output needs a txid and a vout")
            txid = str(i["txid"]).lower()
            try:
                vout = int(i["vout"])
            except (TypeError, ValueError):
                raise PlatformError("input vout must be a whole number")
            if not TXID_RE.match(txid):
                raise PlatformError("input txid %r is not 64 hex characters" % i["txid"])
            row = {"txid": txid, "vout": vout, "spendable": False,
                   "asset": None, "atoms": None, "why": None}
            if self.rpc is None:
                row["why"] = "no node connection, so nothing can be checked"
                out.append(row)
                continue
            try:
                found = self.rpc.txout(txid, vout)
            except Exception as e:
                row["why"] = "the node could not be asked: %s" % e
                out.append(row)
                continue
            if found is None:
                row["why"] = "not an unspent output: it does not exist, or it is spent"
            elif found.get("valuecommitment") or found.get("amountcommitment") \
                    or found.get("assetcommitment"):
                row["why"] = ("confidential: it commits to an amount instead of "
                              "stating one, and a covenant reads the amount it spends")
            else:
                row["spendable"] = True
                row["asset"] = (found.get("asset") or "").lower()
                row["atoms"] = _value_atoms(found)
            out.append(row)
        return out

    def verify_buyer_inputs(self, inputs):
        """Check the buyer's funding outputs against the chain before building.

        The buyer says what they are spending; the chain says what is actually
        there. Trusting the claim produces a transaction that fails at relay
        with a message about sums that explains nothing, so each input is
        looked up and its asset, value and confidentiality taken from the node.
        """
        if inputs is None:
            inputs = []
        if not isinstance(inputs, list):
            raise PlatformError("inputs must be a list of {txid, vout}")
        if len(inputs) > MAX_INPUTS:
            raise PlatformError("at most %d inputs per transaction; consolidate first"
                                % MAX_INPUTS)
        seen = set()
        cleaned = []
        for i in inputs:
            if not isinstance(i, dict) or not i.get("txid") or i.get("vout") is None:
                raise PlatformError("each input needs a txid and a vout")
            txid = str(i["txid"]).lower()
            if not TXID_RE.match(txid):
                raise PlatformError("input txid %r is not 64 hex characters" % i["txid"])
            try:
                vout = int(i["vout"])
            except (TypeError, ValueError):
                raise PlatformError("input vout must be a whole number")
            if (txid, vout) in seen:
                raise PlatformError("input %s:%d is listed twice" % (txid, vout))
            seen.add((txid, vout))
            cleaned.append(dict(i, txid=txid, vout=vout))
        if self.rpc is None:
            return cleaned
        checked = []
        for i in cleaned:
            out = self.rpc.txout(i["txid"], i["vout"])
            if out is None:
                raise PlatformError(
                    "input %s:%s is not an unspent output -- it does not exist, "
                    "or it has already been spent" % (i["txid"], i["vout"]))
            blinded = bool(out.get("valuecommitment") or out.get("amountcommitment")
                           or out.get("assetcommitment"))
            asset = (out.get("asset") or "").lower()
            value = _value_atoms(out)
            spk = (out.get("scriptPubKey") or {}).get("hex")
            checked.append({"txid": i["txid"], "vout": i["vout"],
                            "asset": asset or str(i.get("asset", "")).lower(),
                            "value_atoms": int(value or 0),
                            "script_pubkey": spk,
                            "blinded": blinded})
        return checked

    def check_registry(self, limit=3):
        """Ask the registry about listings nobody has asked about yet.

        A listing made before this Levo had a registry -- or before it had one
        configured -- carries no answer, and its page says so. That is true but
        thin, and the answer costs one request. A few per poll fills them in
        without a burst, and a listing that has been answered is never asked
        again unless the answer said nothing.
        """
        if not self.registry_url:
            return []
        with self.lock:
            waiting = [p for p in self.projects.values()
                       if p.sale and not (p.registry or {}).get("checked")][:limit]
        filled = []
        for p in waiting:
            answer = REG.look_up(self.registry_url, p.sale.terms.token_asset)
            if not answer.checked:
                continue                    # the registry is down; ask again later
            with self.lock:
                p.registry = answer.to_json()
            filled.append(p.slug)
        return filled

    def _issuer_standing(self, account):
        """The listing account's stake and tier, or nothing if the chain cannot
        be asked. Never a reason to fail a page: this is context, not a term."""
        out = {"account": account, "stake_atoms": None, "tier": None}
        try:
            standing = self.stake.standing(account)
        except Exception:
            return out
        out["stake_atoms"] = standing.get("stake_atoms")
        tier = standing.get("tier") or {}
        out["tier"] = tier.get("name")
        out["may_list"] = bool(tier.get("may_list"))
        return out

    def sale_ledger(self, account, slug, limit=None, offset=0):
        """Every purchase Levo recorded against this sale.

        The chain is reconcilable by anyone: the sale address is unblinded and
        every page links it. This is the other half -- what LEVO believes, and
        what each account has committed against its cap -- which the issuer
        needs to answer "did my purchase register?" without reading a state
        file on a server.
        """
        p = self._project(slug)
        if p.issuer_account != account and account not in self.operators:
            raise NotAuthorised("only the project's issuer, or an operator of "
                                "this Levo, can read a sale's ledger")
        sale = p.sale
        if sale is None:
            raise NotFound("this project has no sale")
        # The maps are written by the purchase path and by the watcher, so a
        # read that walks them unlocked raises the moment somebody buys.
        with self.lock:
            rows = [(acct, list(v)) for acct, v in sale.purchases.items()]
            committed = dict(sale.allocations)
            takes = [dict(t) for t in sale.takes]
        entries = []
        for acct, purchases in rows:
            for e in purchases:
                entries.append(dict(e, account=acct))
        entries.sort(key=lambda e: e.get("at") or 0, reverse=True)
        total = len(entries)
        offset = max(0, int(offset or 0))
        limit = DEFAULT_PAGE if limit is None else max(1, min(int(limit), MAX_PAGE))
        return {
            "slug": slug,
            "purchases": entries[offset:offset + limit],
            "total": total,
            "offset": offset,
            "limit": limit,
            "committed_atoms": committed,
            "buyers": len([a for a, purchases in rows
                           if any(not e.get("undone") and not e.get("voided") for e in purchases)]),
            # Every take from leaves Levo follows for this sale, newest first.
            # A confirmed one is also among the purchases, named by its round's
            # transaction and its take; one whose round's block left the chain
            # is marked undone there and counts for nothing until it is back.
            "takes": sorted(takes, key=lambda t: t.get("at") or 0, reverse=True)[:MAX_PAGE],
            "what_this_is": "Levo's own record, which is what the per-buyer "
                            "caps are measured against. The chain is the "
                            "authority on what the sale holds: a purchase made "
                            "without Levo moves the sale and appears nowhere "
                            "here.",
        }

    def project_detail(self, slug):
        p = self._project(slug)
        d = p.to_json(height=self.height())
        # Who is selling, in the only terms Levo can vouch for: what the chain
        # says their account has staked. It is the whole basis of the tier that
        # let them list, and a buyer deciding whether to send money to a
        # stranger has nothing else here to go on.
        d["issuer"] = self._issuer_standing(p.issuer_account)
        if p.sale:
            d["address"] = self.sale_address(p.sale)
            d["verify"] = {
                "how": "rebuild the sale address from these terms and compare it "
                       "to the scriptPubKey of the funded output; they must be "
                       "identical",
                "committed": list(C.committed_terms(p.sale.terms)),
                "published": list(C.PUBLISHED_TERMS),
                "what_that_means": "the committed terms are compiled into the "
                                   "address, so changing any of them makes a "
                                   "different sale. The published ones are not: "
                                   "the amount for sale is what Levo checked "
                                   "when it accepted the lock, and the covenant "
                                   "simply sells whatever it holds.",
                "script_pubkey": p.sale.script_pubkey,
                "internal_key": "NUMS -- there is no key path, so the project "
                                "cannot spend the sale out from under buyers",
                "sell_leaf": p.sale.cov.sell_leaf.hex() if p.sale.cov.sell_leaf else None,
                "reclaim_leaf": p.sale.cov.reclaim_leaf.hex(),
            } if not p.sale.capped else {
                "how": "rebuild the capped sale's address from these terms, its allocation list "
                       "and the running totals shown, with the sequentia/capped-sale descriptor "
                       "(levod/capped_sale), and compare it to the scriptPubKey of the coin; "
                       "they must be identical",
                "committed": list(C.committed_terms(p.sale.terms)),
                "published": list(C.PUBLISHED_TERMS),
                "what_that_means": "the terms, every buyer's key and cap, and every buyer's "
                                   "running total are in the address, so a purchase past a cap, "
                                   "or by a key not on the list, cannot be mined",
                "script_pubkey": p.sale.script_pubkey,
                "internal_key": "NUMS -- there is no key path",
                "template": {"name": "sequentia/capped-sale",
                             "template_hash": CAP.PIN["template_hash"],
                             "program_cmr": CAP.CMR, "contracts_commit": CAP.PIN["commit"]},
                "state_root": p.sale.cov.root(),
                "reclaim_leaf": p.sale.cov.reclaim_leaf.hex(),
            }
        return d


def _value_atoms(out, key="value"):
    if out.get("valueatoms") is not None:
        return int(out["valueatoms"])
    if out.get("amountatoms") is not None:
        return int(out["amountatoms"])
    v = out.get(key)
    if v is None and key == "value":
        v = out.get("amount")
    return RPCMOD.to_atoms(v) if v is not None else None


def _rate_for(rates, asset, labels):
    """The node's rate for an asset given by id, resolving through labels."""
    a = str(asset).lower()
    for k, v in rates.items():
        if str(k).lower() == a:
            return v
    for label, asset_id in (labels or {}).items():
        if str(asset_id).lower() == a:
            for k, v in rates.items():
                if str(k).lower() == str(label).lower():
                    return v
    return None


def _duration(seconds):
    seconds = int(seconds)
    if seconds < 3600:
        return "about %d minutes" % max(1, seconds // 60)
    if seconds < 86400:
        return "about %d hours" % (seconds // 3600)
    return "about %d days" % (seconds // 86400)
