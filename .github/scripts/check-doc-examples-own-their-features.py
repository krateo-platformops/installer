#!/usr/bin/env python3
"""Refuse a docs example that the chart would refuse on an upgrade: a `features` flag set to a value that differs
from the chart default and is not named in `valuesOwnedFeatures` in the same example.

WHY. chart/templates/self-bootstrap.yaml fails the render of an upgrade for such a flag (a fresh install would
apply it, an upgrade never would). A reader who pastes a docs example gets a platform that installs and then
refuses its first upgrade. Five examples did this.

WHAT THIS CHECKS. Every yaml block in docs/ and the top-level *.md files whose top level has a `features`
mapping. For each flag under it whose value differs from chart/values.yaml `features` (an absent default counts
as false, exactly as the template reads it), the same block must have a top-level `valuesOwnedFeatures` list
naming it. Placeholders written <like-this> are made plain words before parsing. A block that does not parse is
skipped and COUNTED; the gate fails if fewer than MIN_BLOCKS blocks were checked, so it cannot pass by reading
nothing. This is a static check of the rule, not a render of the examples.

    python3 .github/scripts/check-doc-examples-own-their-features.py [--self-test]
"""
import glob
import pathlib
import re
import sys

import yaml

MIN_BLOCKS = 5
FENCE = "`" * 3
BLOCK = re.compile(FENCE + r"ya?ml\n(.*?)" + FENCE, re.S)


def defaults():
    return (yaml.safe_load(pathlib.Path("chart/values.yaml").read_text(encoding="utf-8")) or {}).get("features") or {}


def check_block(text, feat_defaults):
    """Return (problems, parsed). problems = flag names that differ from the default and are not owned."""
    try:
        doc = yaml.safe_load(re.sub(r"<([^<>\n]*)>", lambda m: re.sub(r"\W+", "_", m.group(1)), text))
    except yaml.YAMLError:
        return [], False
    if not isinstance(doc, dict) or not isinstance(doc.get("features"), dict):
        return [], True
    owned = doc.get("valuesOwnedFeatures")
    owned = set(owned) if isinstance(owned, list) else set()
    bad = [k for k, v in doc["features"].items()
           if k not in owned and v != feat_defaults.get(k, False)]
    return bad, True


def run(files, feat_defaults):
    checked = skipped = 0
    errs = []
    for f in files:
        t = pathlib.Path(f).read_text(encoding="utf-8")
        for m in BLOCK.finditer(t):
            if not re.search(r"^features:", m.group(1), re.M):
                continue
            bad, parsed = check_block(m.group(1), feat_defaults)
            if not parsed:
                skipped += 1
                continue
            checked += 1
            if bad:
                errs.append("%s:%d: features %s differ from the chart default and are not in valuesOwnedFeatures "
                            "of the same example" % (f, t[:m.start()].count("\n") + 2, ", ".join(bad)))
    return checked, skipped, errs


def self_test():
    d = {"portal": True, "coreAgents": False}
    good = "valuesOwnedFeatures: [coreAgents]\nfeatures:\n  coreAgents: true\n"
    bad = "features:\n  coreAgents: true\n"
    same = "features:\n  portal: true\n"
    absent = "features:\n  newFlag: true\n"
    absent_owned = "valuesOwnedFeatures: [newFlag]\nfeatures:\n  newFlag: true\n"
    ph = "features:\n  coreAgents: true\nx: <your-name>\n"
    assert check_block(good, d) == ([], True), "an owned flag must pass"
    assert check_block(bad, d) == (["coreAgents"], True), "an unowned flag that differs must be found"
    assert check_block(same, d) == ([], True), "a flag equal to the default needs no entry"
    assert check_block(absent, d) == (["newFlag"], True), "a flag absent from the defaults counts as false"
    assert check_block(absent_owned, d) == ([], True)
    assert check_block(ph, d) == (["coreAgents"], True), "placeholders must not stop the parse"
    assert check_block("a: [", d) == ([], False), "an unparseable block must be counted as skipped"
    print("self-test OK: owned/unowned/equal/absent-default/placeholder/unparseable behave")
    return 0


def main():
    if sys.argv[1:] == ["--self-test"]:
        return self_test()
    if sys.argv[1:]:
        print("usage: check-doc-examples-own-their-features.py [--self-test]")
        return 2
    files = sorted(glob.glob("docs/**/*.md", recursive=True) + glob.glob("*.md"))
    checked, skipped, errs = run(files, defaults())
    print("  docs examples with a top-level features block: checked %d, not parseable (skipped) %d" % (checked, skipped))
    for e in errs:
        print("::error::" + e)
    if checked < MIN_BLOCKS:
        print("::error::only %d example(s) checked, fewer than %d: the gate read too little to mean anything" % (checked, MIN_BLOCKS))
        return 1
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
