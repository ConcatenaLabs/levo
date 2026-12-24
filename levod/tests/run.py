#!/usr/bin/env python3
"""Run every Levo unit test. No dependencies, no framework, no network.

    python3 levod/tests/run.py

The suites that need something outside this process -- a stub node, a real
sequentiad, a browser, a wallet -- live beside it and are run on their own;
they are named in STANDALONE below, this runner refuses to import them, and
it refuses a standalone suite the CI gate does not list.
"""

import importlib
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

# The suites that run on their own, each against something this runner does
# not have: a real node, a browser, a wallet, or the HTTP surface end to end.
STANDALONE = {"test_e2e", "test_node", "test_lnsale_node", "test_lightning_e2e", "test_vest_e2e", "test_cli", "test_capped", "test_render", "test_browser"}

MODULES = ["test_crypto", "test_auth", "test_covenant", "test_address", "test_pset",
           "test_tiers", "test_precision", "test_rails", "test_rpc", "test_store",
           "test_tx", "test_fee_split", "test_watcher", "test_leaves", "test_bundle", "test_handler", "test_capped_terms", "test_lnsale", "test_receiver_vest", "test_lightning_guards", "test_docs"]


class T:
    def __init__(self):
        self.passed = 0
        self.failed = []

    def eq(self, got, want, what):
        self.ok(got == want, what, "got %r, want %r" % (got, want))

    def ok(self, cond, what, detail=""):
        if cond:
            self.passed += 1
        else:
            self.failed.append("%s%s" % (what, (" (%s)" % detail) if detail else ""))


def main():
    argv = sys.argv[1:]
    if any(a in ("-h", "--help") for a in argv):
        sys.stdout.write(__doc__.strip() + "\n")
        return 0
    if argv:
        sys.stderr.write("run.py takes no arguments; it runs every unit test (--help says which)\n")
        return 2
    # A unit module that is on disk and in neither list is a suite nobody runs,
    # and nothing else would say so: it would pass by never being asked.
    here = Path(__file__).resolve().parent
    on_disk = {f.stem for f in here.glob("test_*.py")}
    unlisted = sorted(on_disk - set(MODULES) - STANDALONE)
    if unlisted:
        print("these test modules exist and nothing runs them: %s\n"
              "add each to MODULES in run.py, or to STANDALONE if it runs on its own"
              % ", ".join(unlisted))
        return 1
    # And the gate that runs on every push names every standalone suite, so a
    # suite added here is not one CI quietly never runs.
    gate = here.parent.parent / ".github" / "workflows" / "gate.yml"
    if gate.is_file():
        text = gate.read_text()
        missing = sorted(name for name in STANDALONE if name + ".py" not in text)
        if missing:
            print("the CI gate (.github/workflows/gate.yml) does not run: %s" % ", ".join(missing))
            return 1
    t = T()
    for name in MODULES:
        mod = importlib.import_module(name)
        for fn in sorted(x for x in dir(mod) if x.startswith("test_")):
            try:
                getattr(mod, fn)(t)
            except Exception:
                t.failed.append("%s.%s raised:\n%s" % (name, fn, traceback.format_exc()))
        print("  %-16s %d checks so far" % (name, t.passed))

    print()
    for f in t.failed:
        print("FAIL %s" % f)
    print("%d passed, %d failed" % (t.passed, len(t.failed)))
    return 1 if t.failed else 0


if __name__ == "__main__":
    sys.exit(main())
