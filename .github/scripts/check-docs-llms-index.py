#!/usr/bin/env python3
"""Refuse a docs/llms.txt that does not match the repository: a file under docs/ without its line, or a line without its file.

The assistants find the documentation of a tag through this index. The shared documentation check looks at one direction only,
and only at entries with a slash. The first line names no version: the index is read at the tag that runs.

Usage: check-docs-llms-index.py [--root DIR | --self-test]
"""
import argparse
import os
import re
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ENTRY = re.compile(r"^([A-Za-z0-9_.-][A-Za-z0-9_./-]*):(?:\s|$)")


def findings(root):
    with open(os.path.join(root, "docs", "llms.txt"), encoding="utf-8") as f:
        lines = f.read().splitlines()
    out = []
    if lines and re.search(r"\b\d+\.\d+\.\d+\b", lines[0]):
        out.append("the first line names a version")
    entries = [m.group(1) for m in (ENTRY.match(x) for x in lines) if m]
    files = []
    for base, _, names in os.walk(os.path.join(root, "docs")):
        files += [os.path.relpath(os.path.join(base, n), root).replace(os.sep, "/") for n in names if not n.startswith(".")]
    files = [x for x in files if x != "docs/llms.txt"]
    if not entries or not files:
        out.append("nothing to compare: %d entries, %d files" % (len(entries), len(files)))
    out += ["no line for %s" % x for x in sorted(set(files) - set(entries))]
    out += ["a line for %s, which is not a file" % x for x in sorted(set(entries)) if not os.path.isfile(os.path.join(root, x))]
    return out


def self_test():
    cases = [("matching", "# x\ndocs/a.md: a\n", ["a.md"], 0), ("a file without a line", "# x\ndocs/a.md: a\n", ["a.md", "b.md"], 1),
             ("a line without a file", "# x\ndocs/a.md: a\ndocs/gone.md: g\n", ["a.md"], 1),
             ("a path not from the root", "# x\na.md: a\n", ["a.md"], 2), ("a version in the first line", "# x 0.3.20\ndocs/a.md: a\n", ["a.md"], 1)]
    bad = 0
    for name, index, files, want in cases:
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "docs"))
            for n in files:
                open(os.path.join(d, "docs", n), "w").close()
            with open(os.path.join(d, "docs", "llms.txt"), "w", encoding="utf-8") as f:
                f.write(index)
            got = len(findings(d))
            if got != want:
                bad += 1
                print("FAIL %s: %d findings, expected %d" % (name, got, want))
    print("self-test: %d of %d cases hold" % (len(cases) - bad, len(cases)))
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    out = findings(args.root)
    for x in out:
        print("::error::docs/llms.txt: %s" % x)
    print("check-docs-llms-index: %d finding(s)" % len(out))
    return 1 if out else 0


if __name__ == "__main__":
    sys.exit(main())
