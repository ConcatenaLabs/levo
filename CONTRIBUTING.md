# Contributing to Levo

Levo is a launchpad on Sequentia: a Python service that holds no keys, a
single-page app, and a command-line client. This page says how a change gets
in. What the pieces are and how to run them is in the [README](README.md);
the design notes are in [doc/](doc/).

## Run the gate before you open a pull request

```sh
npm --prefix web ci                 # once, and after the lockfile moves
python3 levod/tests/run.py          # unit checks, and the guards that walk the sources
python3 levod/tests/test_e2e.py     # the API end to end, over a stub node
npm --prefix web test && npm --prefix web run build
python3 levod/tests/test_render.py  # every page in a real browser; skipped without a chromium
```

Everything after `npm ci` runs on every push and pull request
(`.github/workflows/gate.yml`), and `main` refuses a merge until it is green.
`levod/tests/run.py` includes `levod/tests/test_docs.py`, which checks API
routes, settings and their defaults, error codes, CLI commands and usage,
documented limits, and `contrib/deploy.sh`'s fallback host and port both ways
against the source. `npm --prefix web test` includes source-walking guards for
unused imports, free identifiers, markup in prose, decisions made on raw atom
strings, and resources loaded from another origin.

Additional suites need a Sequentia node (and, where applicable, `seqc`, a
wallet, or a Lightning stack) and say so when they skip: `test_node.py`,
`test_cli.py`, `test_capped.py`, `test_lnsale_node.py`,
`test_lightning_e2e.py`, `test_vest_e2e.py`, and `test_browser.py` (see
[README.md](README.md#tests)). Run `test_node.py` whenever `covenant.py`,
`tx.py`, `pset.py`, or `watcher.py` changes; it is the suite that verifies
ordinary-sale consensus behaviour.

## How a change lands

- One change per pull request, on a branch named `area/short-description`.
- Write the subject as `area: what changed`, one line, and put the reasoning in
  the body: why, rather than what. The diff already says what.
- Documentation is part of the change. If a README, a doc page, or a comment
  becomes wrong, fix it in the same pull request, and write it in the present
  tense about current behaviour, with no history in it.
- Keep `web/` in plain CSS with no component library and no Tailwind.
- Read the diff before you commit. The repository is public: no keys, seeds,
  wallet files, credentials, or environment files, ever.

## Lines not to cross

- **levod holds no keys and signs nothing.** Do not add a route that accepts
  key material, a signing path in `levod/tx.py` (reclaim returns a sighash;
  `bin/levo` signs on the project's machine), or a wallet call in
  `levod/rpc.py`. That absence is why a compromised levod can mislead but
  cannot rob.
- **Frozen addresses and pinned templates.**
  - `levod/vectors.json` is frozen and checked by `levod/covenant.py` on every
    import. A failing check means sale addresses have moved, and tokens locked
    under the old bytes sit at an address the new bytes no longer derive. Never
    regenerate the vectors to make a failing check pass; that is a migration,
    and existing sales must close out under the old bytes first.
  - Lightning sale (with and without SELL), lot-lock, and bond-lock addresses
    are similarly frozen in `levod/tests/test_lnsale.py`. Treat any mismatch as
    a migration.
  - `levod/capped_sale/` vendors `sequentia-contracts`' `sequentia/capped-sale`
    template alongside `levod/sequentia_address.py` and checks it against
    `levod/capped_sale/PIN.json` on every import. Update it only by copying a
    new commit's files and `PIN.json` together; `capped.run_seqc` refuses a
    `seqc` that compiles another root.
- **The internal key is always NUMS.** Any other internal key creates a taproot
  key path that could spend a live sale out from under its buyers;
  `SaleCovenant` refuses to build one.
- **A capped sale's address moves with every purchase.** Its state lives in the
  address, so `sale.script_pubkey` is the current state's address, a purchase
  remainder goes to the next state's address, and the watcher follows the coin
  (`_follow_capped`) before anything reads the address. Never compare a capped
  remainder with the current address.
- **Reduce prices before deriving an address.** `ceil(n * num / den)` is
  unchanged by reducing the fraction, but the sell leaf's 64-bit arithmetic
  aborts on overflow when forming `filled * num`. `market.list_project`
  canonicalises prices; because unreduced and reduced forms derive different
  addresses, clients verify against the published terms rather than the
  submitted ones.
- **Never reserve cap allowance at plan time, and never report on-chain
  bookkeeping as a failure.** Every purchase build spends the single resting
  outpoint, so parallel builds are self-limiting and a reservation would block
  a legitimate retry; levod tracks its own builds in `builds` and records them
  against the account once the treasury credit appears. Recording a purchase
  (`record_purchase`) is bookkeeping for a transaction that already happened on
  chain: the ledger only grows, requires a txid and positive amounts, never
  records less than the covenant's price for the tokens named, and answers a
  repeated txid without adding a duplicate entry.
- **Signed statements match the issued text and end without a newline.** Login
  and stake-link verification compare the whole statement, not just the nonce,
  and statements end without a trailing newline so shells and text boxes
  produce identical bytes.
- **Every state mutation goes through `save()`.** `GET /api/projects` caches
  the board by `(state version, height, query)` for a few seconds, and `save()`
  advances the store's version; mutating state without calling it serves a
  stale board.
- **Refusals are sentences.** A person at the form typed into a box with a
  label; a refusal names that, not a JSON key.
- **An atom count is a decimal string on the wire.** In `web/`, every decision
  about an amount goes through `big()` or `positive()`
  (`web/src/lib/format.js`): `atoms ? a : b` is truthy on `"0"`, and
  `atoms > 0` loses exactness past `2**53`. A test walks the sources for both
  shapes; mark chart or bar geometry that legitimately uses floating-point
  numbers with `// geometry` on the line.
- **Pages showing chain-derived state reread periodically.** The sale page,
  board, and account lists refresh on a timer and when their tab returns to
  view via `useReread` (`web/src/components/ui.jsx`), and the sale page rereads
  again when a time close passes so an open tab does not keep offering a closed
  buy panel.

## Reporting a security problem

Do not open a public issue for a vulnerability. Use the repository's private
vulnerability reporting on GitHub, which reaches the maintainers alone. GitHub's
dependency alerts are on for this repository as well, so a known problem in a
package the app or the gate pulls in reaches the maintainers without anyone
reporting it.
