#!/usr/bin/env python3
"""Standing guard for #1814: a check-*.py gate must REFUSE an argument it does not know.

A gate that accepts and discards an unknown flag can report green while checking something other
than what the caller asked for (check-do-not-pin once reported `120 pins checked` for a run that
was handed a 1-pin file and `--pins`; check-componentvalues-coverage ran the full gate on `--help`).

For every gate listed in STRICT this runs, from the repo root:
  1. `--zzz-not-a-flag`       must exit NON-ZERO (and must not hang: a hang means the gate RAN)
  2. `--help`                 must exit 0 and print a usage line first, i.e. print usage and not run
  3. a one-character-short abbreviation of the first flag `--help` lists must also be refused
     (argparse accepts unique prefixes unless allow_abbrev=False)
Arms 2 and 3 apply to PHASE1 only; ALREADY_STRICT is held to arm 1.

The list is explicit, not a glob, because phase 1 of #1814 covers only the gates that already read
a flag from sys.argv. Gates move onto this list as later phases convert them; a gate that is on the
list and regresses fails here. The 11 gates that already refused an unknown argument before #1814
are listed too, so the property is held for them as well.

No token is passed through: GITHUB_TOKEN/GH_TOKEN/PACKAGES_TOKEN are removed from the child env, so
a gate that wrongly RAN on a bogus flag cannot reach the network with a credential.

Usage: selftest-gates-refuse-unknown-argv.py        (exit 0 = every listed gate holds the property)
"""
import concurrent.futures
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
TIMEOUT = 90

# Phase 1 of #1814: gates that read a flag from sys.argv by hand without validating it.
PHASE1 = """
authn-sa-conditional chart-owns-namespace chart-requires-floors componentvalues-couplings
deliberate-ready feature-symmetry gate-trigger-paths gateway-mode-invariants
mcp-feature-has-agp-entry never-pin-components open-verified-against-chart patch-validates pin-ci
pin-moves-are-declared pin-version-shape pins-min-in-sync readergroups-subset
ready-reasons-current registry-auth-coverage rendered-names required-open retired-components
retracted-versions same-version-line schema-size-budget selfservice-deprecated-keys
test-fixture-served-tags tls-feature-wiring values-owned-features workflow-shape
""".split()

# Already refused an unknown argument before #1814 (kept here so that stays true). Only arm 1 is held
# for these: their own `--help` handling is not part of phase 1 and is left as it was.
ALREADY_STRICT = """
coreagents-agp-floor do-not-pin image-default-tag-equals-pin jsonschema-cm-grant keycloak-routes
kog-urls no-pinned-installer-version-in-docs pr-pins-root-schema roll-order schema-no-silent-revert
tag-delta
""".split()

STRICT = PHASE1 + ALREADY_STRICT
BOGUS = "--zzz-not-a-flag"


def run(gate, *args):
    env = {k: v for k, v in os.environ.items()
           if k not in ("GITHUB_TOKEN", "GH_TOKEN", "PACKAGES_TOKEN")}
    script = os.path.join(HERE, "check-%s.py" % gate)
    try:
        p = subprocess.run([sys.executable, script, *args], cwd=ROOT, env=env, capture_output=True,
                           text=True, timeout=TIMEOUT)
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT after %ds: the gate RAN instead of refusing" % TIMEOUT


def judge(gate):
    """-> list of failure strings for one gate."""
    fails = []
    if not os.path.isfile(os.path.join(HERE, "check-%s.py" % gate)):
        return ["check-%s.py does not exist" % gate]
    rc, out = run(gate, BOGUS)
    if rc is None:
        fails.append("%s: %s" % (BOGUS, out))
    elif rc == 0:
        fails.append("%s was ACCEPTED (exit 0): %r" % (BOGUS, out.strip()[:120]))
    elif gate in PHASE1 and "unrecognized arguments" not in out:
        # non-zero for the WRONG reason (an ImportError, a missing file) would pass arm 1 on its own
        fails.append("%s exited %d but not via the argument parser: %r" % (BOGUS, rc, out.strip()[:120]))
    if gate in ALREADY_STRICT:
        return fails
    hrc, hout = run(gate, "--help")
    if hrc != 0:
        fails.append("--help exited %r, want 0: %r" % (hrc, hout.strip()[:120]))
    elif not hout.lstrip().lower().startswith("usage:"):
        fails.append("--help did not lead with a usage line (the gate ran?): %r" % hout.strip()[:120])
    else:
        flags = re.findall(r"(--[a-z][a-z-]{3,})", hout.split("\n\n", 1)[-1] if "\n\n" in hout else hout)
        flags = [f for f in flags if f != "--help"]
        if flags:
            short = flags[0][:-1]
            arc, aout = run(gate, short)
            if arc is None or arc == 0:
                fails.append("abbreviation %s of %s was ACCEPTED (allow_abbrev must be False): %r"
                             % (short, flags[0], aout.strip()[:100]))
    return fails


def main():
    if len(sys.argv) > 1:  # this guard practises what it checks
        print("usage: selftest-gates-refuse-unknown-argv.py  (takes no arguments)", file=sys.stderr)
        return 2
    bad = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        results = list(zip(STRICT, ex.map(judge, STRICT)))
    for gate, fails in results:
        if fails:
            bad += 1
            for f in fails:
                print("::error::check-%s.py: %s" % (gate, f))
        else:
            print("ok   check-%s.py" % gate)
    print("%d of %d gate(s) refuse an unknown argument; %d of those %d phase-1 gate(s) also print usage on "
          "--help and refuse an abbreviation (the other %d are held to refusal only: phase 1 leaves their "
          "--help as it was)" % (len(STRICT) - bad, len(STRICT),
                                 sum(1 for g, f in results if g in PHASE1 and not f), len(PHASE1),
                                 len(ALREADY_STRICT)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
