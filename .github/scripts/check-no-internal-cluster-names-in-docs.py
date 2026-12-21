#!/usr/bin/env python3
"""CI guard: docs/ and README.md are public and must not name a numbered internal cluster.

ONE predicate, deliberately generic: `krateo-` followed by three or more digits (the numbered-
cluster naming scheme). The failure message prints file and line only, never the matched text.

WHAT IT DOES NOT CATCH, stated so nobody reads a pass as more than it is:
  - an internal cluster whose name does not follow that numbered scheme (a word name, say);
  - the bare number or bare word on its own, without the `krateo-` prefix;
  - project ids, regions, hostnames, account names;
  - anything outside docs/*.md and README.md (chart/, examples/ and .github/ are not scanned).
A list of the other names was left out on purpose: in a public file, a list (even hashed) points at
exactly what it hides. Those are caught by review, and by the docs site's own blocklist.

--self-test proves the predicate fires and that ordinary prose passes, using made-up tokens.
"""
import pathlib
import re
import sys

GENERIC = re.compile(r"\bkrateo-\d{3,}\b", re.I)


def bad(line):
    return bool(GENERIC.search(line))


def scan(root):
    hits = []
    files = list(pathlib.Path(root, "docs").rglob("*.md")) + [pathlib.Path(root, "README.md")]
    for f in files:
        if not f.is_file():
            continue
        for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if bad(line):
                hits.append("%s:%d" % (f.relative_to(root), n))
    return hits


def self_test():
    assert bad("see krateo-123456 here"), "generic pattern did not fire"
    assert bad("KRATEO-0042 and more"), "case-insensitive form did not fire"
    assert not bad("ordinary prose, kind, GKE, krateo-system, krateo-12, installer#524"), "false positive"
    print("check-no-internal-cluster-names-in-docs self-test: OK")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
        sys.exit(0)
    hits = scan(pathlib.Path(__file__).resolve().parents[2])
    if hits:
        print("::error::an internal cluster name appears in public docs at: " + ", ".join(hits)
              + " (the name is not printed; describe the cluster generically and keep the measurement)")
        sys.exit(1)
    print("check-no-internal-cluster-names-in-docs: OK")
