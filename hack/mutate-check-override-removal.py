#!/usr/bin/env python3
"""mutate-check-override-removal.py -- prove every arm and every refusal guard of
hack/check-override-removal.py is actually exercised by its --self-test.

A self-test that is green proves nothing about an arm that no case reaches, or one that a second arm
masks. This forces each `arm(...)` status to PASS, and each `raise Refusal(...)` to be skipped, one at
a time, in a COPY of the tool, and runs `--self-test` against the copy. A mutant that leaves the
self-test green SURVIVED: that arm/guard is dead weight (or is masked by another). Exit 1 on any
survivor.

A guard whose removal only makes the copy crash with a traceback is reported as `crash` and is
counted as caught, but it is a weaker kill: nothing named the guard.

  --self-check   run the harness against a copy whose self-test is neutered (always green) and assert
                 it reports survivors -- a harness that cannot report one proves nothing.

Stdlib only; safe under `python3 -I`. Writes only inside a temp directory.
"""
import os
import re
import subprocess
import sys
import tempfile

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "check-override-removal.py")


def first_arg_end(src, i):
    depth = 0
    while True:
        c = src[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            return i
        i += 1


def run_copy(text, tmp):
    path = os.path.join(tmp, "mutant.py")
    with open(path, "w") as fh:
        fh.write(text)
    r = subprocess.run([sys.executable, path, "--self-test"], capture_output=True, text=True, timeout=300)
    crashed = "Traceback" in r.stderr
    wrong = sum(1 for l in r.stdout.splitlines() if l.rstrip().endswith("WRONG"))
    if r.returncode == 0 and not crashed:
        return "SURVIVED", wrong
    return ("crash" if crashed and not wrong else "killed"), wrong


def mutants(src):
    """(kind, line, description, mutated source)."""
    out = []
    for m in re.finditer(r"\barm\(", src):
        ln = src.count("\n", 0, m.start()) + 1
        text_line = src.split("\n")[ln - 1]
        if src[m.start() - 4:m.start()] == "def " or "`arm(" in text_line:
            continue  # the definition, and the docstring that mentions it
        i = m.end()
        j = first_arg_end(src, i)
        if src[i:j].strip() == "PASS":
            continue  # constant PASS: nothing to mutate
        rule = re.search(r'"([^"]+)"', src[j:j + 120])
        out.append(("arm", ln, rule.group(1) if rule else "?", src[:i] + "PASS" + src[j:]))
    for m in re.finditer(r"raise Refusal\(", src):
        ln = src.count("\n", 0, m.start()) + 1
        msg = re.search(r'"([^"]{0,50})', src[m.start():m.start() + 200])
        out.append(("guard", ln, msg.group(1) if msg else "?", src[:m.start()] + src[m.start() + 6:]))
    return out


def sweep(src, tmp, label=""):
    res = []
    for kind, ln, what, text in mutants(src):
        status, wrong = run_copy(text, tmp)
        res.append((kind, ln, what, status, wrong))
        print("%s%-5s line %-4d %-9s red_cases=%-2d %s" % (label, kind, ln, status, wrong, what))
    surv = [r for r in res if r[3] == "SURVIVED"]
    print("%s%d mutants (%d arm, %d guard): %d survived, %d crash-only"
          % (label, len(res), sum(r[0] == "arm" for r in res), sum(r[0] == "guard" for r in res),
             len(surv), sum(r[3] == "crash" for r in res)))
    return res, surv


def main():
    src = open(TOOL).read()
    with tempfile.TemporaryDirectory(prefix="ovmut-") as tmp:
        if "--self-check" in sys.argv:
            # Neuter the self-test: it now always reports green, so EVERY mutant must survive.
            needle = "    return 1 if bad else 0\n"
            assert src.count(needle) == 1, "self-test return line moved; update this check"
            res, surv = sweep(src.replace(needle, "    return 0\n"), tmp, "[neutered] ")
            # Mutants that crash the copy fail regardless of the self-test, so they cannot survive;
            # every other mutant must, and none may be reported killed by a failing case.
            ok = len(surv) > 0 and not any(r[3] == "killed" for r in res)
            print("RESULT: %s (exit %d)" % (("harness reports survivors", 0) if ok else
                                           ("harness is BLIND: a neutered self-test was still seen as killing mutants", 1)))
            return 0 if ok else 1
        res, surv = sweep(src, tmp)
        if not res:
            print("RESULT: no mutants found -- the harness is blind (exit 1)")
            return 1
        print("RESULT: %s (exit %d)" % (("every arm and guard is exercised", 0) if not surv else
                                       ("%d mutant(s) survived: dead or masked arm/guard" % len(surv), 1)))
        return 1 if surv else 0


if __name__ == "__main__":
    sys.exit(main())
