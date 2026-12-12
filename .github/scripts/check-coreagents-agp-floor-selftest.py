#!/usr/bin/env python3
"""Prove check-coreagents-agp-floor.py can FAIL, and fails for the right reason.

Builds synthetic values/pins in a temp dir, runs the real script as a subprocess, and compares exit
codes. One line per case; exits 1 if any case disagrees.

Absent-pin behaviour (documented in the check): with both flags and gated actions on, a missing
agentgateway-policies pin is a FAILURE (exit 1); with any arm off it is irrelevant and passes.
"""
import os
import subprocess
import sys
import tempfile

import yaml

CHECK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "check-coreagents-agp-floor.py")


def run(ga, cg, actions, pin, pins_style="list"):
    comps = [{"name": "other", "version": "9.9.9"}]
    if pin is not None:
        comps.append({"name": "agentgateway-policies", "version": pin})
    pins = comps if pins_style == "list" else {"components": comps}
    values = {"features": {"agentGateway": ga, "coreAgents": cg},
              "componentValues": {"gatedActions": {"enabled": bool(actions),
                                                   "actions": [{"capability": "x"}] if actions else []}}}
    with tempfile.TemporaryDirectory() as d:
        vp, pp = os.path.join(d, "values.yaml"), os.path.join(d, "pins.yaml")
        yaml.safe_dump(values, open(vp, "w"))
        yaml.safe_dump(pins, open(pp, "w"))
        r = subprocess.run([sys.executable, "-I", CHECK, "--values", vp, "--pins", pp],
                           capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


CASES = [
    ("both on + gated + 0.8.13 (the real failure)", (True, True, True, "0.8.13"), 1),
    ("both on + gated + 0.8.9 (semver trap, 0.8.9 vs 0.8.14)", (True, True, True, "0.8.9"), 1),
    ("both on + gated + 0.8.14", (True, True, True, "0.8.14"), 0),
    ("both on + gated + 0.9.0", (True, True, True, "0.9.0"), 0),
    ("both on + gated + 0.8.100 (numeric, not lexical)", (True, True, True, "0.8.100"), 0),
    ("coreAgents false", (True, False, True, "0.8.13"), 0),
    ("agentGateway false", (False, True, True, "0.8.13"), 0),
    ("both on + 0.8.13 + NO gated actions", (True, True, False, "0.8.13"), 0),
    ("both on + gated + pin ABSENT (documented: refuse)", (True, True, True, None), 1),
    ("coreAgents false + pin ABSENT (irrelevant, pass)", (True, False, True, None), 0),
    ("pins as {components: [...]} dict shape, 0.8.13", (True, True, True, "0.8.13", "dict"), 1),
]


def main():
    bad = 0
    for c in CASES:
        name, args, want = c[0], c[1], c[2]
        got, out = run(*args)
        ok = got == want and "Traceback" not in out
        bad += not ok
        print("%s  %-58s want=%d got=%d  | %s" % ("ok  " if ok else "FAIL", name, want, got, out))
    print("%d cases, %d disagree" % (len(CASES), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
