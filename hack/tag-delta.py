#!/usr/bin/env python3
"""Compute the pin delta between two refs and EMIT the claim a tag message must carry.

WHY THIS EXISTS. On 2026-11-14 I cut tag 0.3.638 and wrote in its message "THIS TAG CARRIES THE TWO
PAIRS AND NOTHING ELSE". It carried 29 pin changes. I had rigorously asserted my pull request's
difference set against `origin/main` -- which was exactly two components, and which was the right
question for the PR -- and then described the TAG as if that were its content. A tag is cut from
main, so it carries everything main accumulated since the PREVIOUS TAG: in that case 27 catch-up
pins that were merged and waiting on an unwedge.

The consequence was not a broken cluster, it was worse in a specific way: five sessions and the user
were told the roll carried one thing, and reasoned about attribution on that basis. An acted-flag
regression was attributed to the one component I said had moved; a latency comparison was planned as
if it could isolate a single image; and the user was asked to decide when to ship a change that had
already shipped.

THE MISSING ASSERTION IS TAG-AGAINST-PREVIOUS-TAG. Every pin gate in .github/scripts compares
against the MERGE TARGET, which is correct for a pull request and silent about a tag.

SO THE CLAIM IS GENERATED, NEVER TYPED. This prints a machine-readable block for the tag message:

    PINS-CHANGED: <n>
      <name> <old> -> <new>
      ...
    CHART-DEPS-CHANGED: <n>
      <name> <old> -> <new>

check-tag-delta.py re-derives the same delta from the two refs and refuses a tag whose block does
not match. A hand-written prose claim cannot be checked; a generated block cannot be wrong unless
the generator is, and the generator has its own falsifiers.

    python3 hack/tag-delta.py 0.3.637 0.3.638     -> the block + a human summary
    python3 hack/tag-delta.py 0.3.640             -> that tag against its predecessor
    python3 hack/tag-delta.py --self-test
"""
import json
import re
import subprocess
import sys

import yaml

# The chart's pins moved to a generated data-only copy on 2026-11-14 (helm's release Secret hit
# 1 MiB). Older tags have only the annotated file. Either yields the same data -- check-pins-min-in-
# sync asserts that -- so try the generated one first and fall back.
PIN_PATHS = ("chart/files/component-pins.min.yaml", "chart/files/component-pins.yaml")
CHART = "chart/Chart.yaml"


def _show(ref, path):
    r = subprocess.run(["git", "show", "%s:%s" % (ref, path)], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def pins_at(ref):
    """{name: version} at ref, or None when no pins file exists there."""
    for p in PIN_PATHS:
        t = _show(ref, p)
        if t is None:
            continue
        d = yaml.safe_load(t) or {}
        c = d.get("components") if isinstance(d, dict) else d
        if c is None:
            continue
        return {x["name"]: x for x in c}
    return None


def deps_at(ref):
    t = _show(ref, CHART)
    if t is None:
        return None
    d = yaml.safe_load(t) or {}
    return {x["name"]: {"version": x.get("version")} for x in (d.get("dependencies") or [])}


def delta(old, new):
    """[(name, field, old, new)] sorted, for EVERY field that differs -- not just `version`.

    COMPARING ONLY `version` WAS THIS GATE'S OWN FIRST BUG, caught by running it against real
    history before shipping it. Tag 0.3.639's entire content was authn's `gatewayPath` moving
    /auth -> /authn, which changed live routing on 057 and which a version-only delta reported as
    ZERO CHANGES. The fields that are not versions are exactly the ones that bite: gatewayPath
    moves a route, `kind` and `deps` change what renders, a renamed mapping destroys a credential.
    So every field is compared, and a name appearing or disappearing is reported as such.
    """
    if old is None or new is None:
        return None
    out = []
    for k in sorted(set(old) | set(new)):
        a, b = old.get(k), new.get(k)
        if a == b:
            continue
        if a is None:
            out.append((k, "(added)", None, b.get("version") if isinstance(b, dict) else b))
            continue
        if b is None:
            out.append((k, "(removed)", a.get("version") if isinstance(a, dict) else a, None))
            continue
        for f in sorted(set(a) | set(b)):
            if a.get(f) != b.get(f):
                out.append((k, f, a.get(f), b.get(f)))
    return out


def scalar(v):
    r"""A value rendered so a row stays parseable: ONE whitespace-free token.

    WHY. Every row was `name field old -> new` with scalar values, and both BLOCK_RE and LINE_RE
    require `\S*` for old and new. The first non-scalar field to change broke that: on tag 0.3.651
    the `resources` field moved from absent to a nested dict, and Python's repr of a dict contains
    spaces, so BLOCK_RE did not match the block AT ALL. The gate then reported "declares no
    PINS-CHANGED block" about a tag whose message carried a correct, generated block -- because the
    generator emitted something the parser could not read. Generator and parser disagreeing about
    their own format is worse than either being wrong alone: the claim looked right to a human and
    absent to the check.

    So a non-scalar is rendered as COMPACT JSON with sorted keys: no spaces, and stable across runs
    so the same delta always produces the same row.
    """
    if v is None:
        return "~"
    if isinstance(v, (str, int, float, bool)):
        return str(v)
    return json.dumps(v, separators=(",", ":"), sort_keys=True)


def block(pin_delta, dep_delta):
    """The machine-readable claim. Generated, never typed."""
    def fmt(rows):
        return ["  %s %s %s -> %s" % (n, f, scalar(a), scalar(b))
                for n, f, a, b in rows]
    lines = ["PINS-CHANGED: %d" % len(pin_delta)] + fmt(pin_delta)
    lines += ["CHART-DEPS-CHANGED: %d" % len(dep_delta)] + fmt(dep_delta)
    return "\n".join(lines)


# The two HEADER lines tolerate leading whitespace; the rows always did (they match `\n\s+`).
# Measured on tag 0.3.766: the block was GENERATED correctly with this tool, then indented by two
# spaces to sit inside the tag message, and the gate reported "declares no PINS-CHANGED block" --
# about a tag whose block was right. That is the same wrong-object error check-tag-delta.py already
# documents for the lightweight-ref case: reporting "the claim is absent" when the truth is "I could
# not find the claim" sends the reader to rewrite a message that is already correct.
# This does NOT loosen the check. The claimed rows are still compared row-for-row against the
# derived delta, and the count must still match the rows. An indented block that disagrees with what
# the tag carries fails exactly as loudly as it did before -- it is only the "I see no block at all"
# verdict that stops being wrong.
BLOCK_RE = re.compile(
    r"^[ \t]*PINS-CHANGED:\s*(\d+)[ \t]*$(?P<pins>(?:\n\s+\S+ \S+ \S* -> \S*)*)"
    r"\n[ \t]*CHART-DEPS-CHANGED:\s*(\d+)[ \t]*$(?P<deps>(?:\n\s+\S+ \S+ \S* -> \S*)*)",
    re.M)
LINE_RE = re.compile(r"^\s+(\S+) (\S+) (\S*) -> (\S*)$")


def parse_block(text):
    """(pin_delta, dep_delta) from a tag message, or None when no block is present."""
    m = BLOCK_RE.search(text or "")
    if not m:
        return None
    def rows(s):
        out = []
        for l in (s or "").split("\n"):
            mm = LINE_RE.match(l)
            if mm:
                a = None if mm.group(3) == "~" else mm.group(3)
                b = None if mm.group(4) == "~" else mm.group(4)
                out.append((mm.group(1), mm.group(2), a, b))
        return out
    pins, deps = rows(m.group("pins")), rows(m.group("deps"))
    if len(pins) != int(m.group(1)) or len(deps) != int(m.group(3)):
        return "COUNT_MISMATCH"
    return pins, deps


OCI_CHART = "oci://ghcr.io/krateo-platformops/charts/installer"
# How far back to look for a RELEASED tag before giving up. Skipped tags are rare -- one in the
# whole history as of 2026-11-15 -- so a published predecessor is normally the first candidate.
MAX_WALK = 10


def chart_published(version, _probe=None):
    """True if this version's chart resolves in the registry. `_probe` is for the self-tests."""
    if _probe is not None:
        return _probe(version)
    r = subprocess.run(["helm", "show", "chart", OCI_CHART, "--version", version],
                       capture_output=True, text=True, timeout=300)
    return r.returncode == 0


def candidate_tags(ref):
    """Every semver tag strictly older than `ref`, newest first. [] if `ref` is not a tag."""
    r = subprocess.run(["git", "tag", "--sort=-v:refname"], capture_output=True, text=True)
    tags = [t for t in r.stdout.split("\n") if re.match(r"^\d+\.\d+\.\d+$", t)]
    if ref not in tags:
        return []
    return tags[tags.index(ref) + 1:]


def previous_released_tag(ref, _probe=None):
    """(tag, skipped, error) -- the previous tag whose CHART WAS ACTUALLY PUBLISHED.

    WHY NOT JUST THE PREVIOUS TAG. 0.3.658 was cut from a branch for a validation run and
    release-oci REFUSED it ("Release tags must be cut from main"), so the tag exists and no chart
    was ever published for it. Comparing 0.3.659 against it reported

        CHART-DEPS-CHANGED: 2
          core-provider version 2.13.102 -> 2.13.101    <- reads as a DOWNGRADE

    a transition no cluster can make, because nothing ever ran 2.13.102 from the installer. The
    harmless direction is the one that happened. THE DANGEROUS DIRECTION IS THE REVERSE: a REAL
    dependency change reading as EXPECTED because the unpublished baseline already contained it --
    the gate would then confirm that a tag declares what it carries, against content nothing ran.

    A FLOOR, NOT A SILENT SKIP. If no candidate resolves within MAX_WALK, this returns an error
    rather than a tag. An unresolvable baseline is not an empty delta.

    AND THE TWO CAUSES ARE NOT DISTINGUISHABLE FROM THIS PROBE, so the error says so instead of
    picking one: an unreachable registry and a long run of unpublished tags both look like "nothing
    resolves". A negative control does not separate them either -- if the registry is unreachable,
    an impossible version fails for the same reason a real one does.

    NOTE the current tag is NOT usable as a positive control: at tag time release-oci is still
    running, so `ref`'s own chart legitimately does not resolve yet. Measured on 0.3.661, where
    check-tag-delta went green while release-oci was still in progress."""
    cands = candidate_tags(ref)
    if not cands:
        return None, [], "%s is not a semver tag in this repo, or it has no predecessor" % ref
    skipped = []
    for c in cands[:MAX_WALK]:
        if chart_published(c, _probe):
            return c, skipped, None
        skipped.append(c)
    return None, skipped, (
        "no RELEASED tag found in the %d candidates before %s (%s). Either the registry is "
        "unreachable from here or those tags were all cut and never published -- this probe cannot "
        "tell which, so it refuses rather than comparing against an unpublished baseline."
        % (len(cands[:MAX_WALK]), ref, ", ".join(cands[:MAX_WALK])))


def previous_tag(ref):
    """Kept for the two-argument path's callers; prefer previous_released_tag."""
    c = candidate_tags(ref)
    return c[0] if c else None


def self_test():
    fails = 0
    E = lambda **kw: dict(kw)
    cases = [
        ("one version moved", {"a": E(version="1")}, {"a": E(version="2")},
         [("a", "version", "1", "2")]),
        ("nothing moved", {"a": E(version="1")}, {"a": E(version="1")}, []),
        ("a pin added", {"a": E(version="1")}, {"a": E(version="1"), "b": E(version="3")},
         [("b", "(added)", None, "3")]),
        ("a pin removed", {"a": E(version="1"), "b": E(version="3")}, {"a": E(version="1")},
         [("b", "(removed)", "3", None)]),
        ("THE 0.3.639 CASE: gatewayPath moved, version did not",
         {"a": E(version="1", gatewayPath="/auth")}, {"a": E(version="1", gatewayPath="/authn")},
         [("a", "gatewayPath", "/auth", "/authn")]),
        ("a non-version field APPEARS", {"a": E(version="1")},
         {"a": E(version="1", registerOnly=True)}, [("a", "registerOnly", None, True)]),
        ("two fields on one component", {"a": E(version="1", kind="K")},
         {"a": E(version="2", kind="L")},
         [("a", "kind", "K", "L"), ("a", "version", "1", "2")]),
    ]
    for label, a, b, want in cases:
        got = delta(a, b)
        if got != want:
            print("FAIL  delta %-26s got %s want %s" % (label, got, want)); fails += 1
        else:
            print("ok    delta %-26s %s" % (label, got or "(empty)"))

    # round trip: a generated block must parse back to the same delta
    pd = [("snowplow", "version", "1.12.67", "1.12.70"),
          ("authn", "gatewayPath", "/auth", "/authn")]
    dd = [("core-provider", "version", "2.13.82", "2.13.95")]
    rt = parse_block("header\n\n" + block(pd, dd) + "\n\ntrailer")
    if rt != (pd, dd):
        print("FAIL  round trip: %r" % (rt,)); fails += 1
    else:
        print("ok    round trip: a generated block parses back to the same delta")

    # INDENTED ROUND TRIPS. A tag message usually quotes the block under a line of prose, and a
    # person indents what they quote. Tag 0.3.766 did exactly that and the gate read a correct block
    # as absent, because BLOCK_RE anchored its two header lines at column 0 while the ROWS already
    # matched `\n\s+`. The parser's own format was therefore inconsistent: indent the rows, fine;
    # indent the headers with them, invisible.
    for label, pad in (("two spaces", "  "), ("four spaces", "    "), ("a tab", "\t")):
        text = "header\n\nDelta against the previous tag:\n\n" + "\n".join(
            pad + l for l in block(pd, dd).split("\n")) + "\n\ntrailer"
        got = parse_block(text)
        if got != (pd, dd):
            print("FAIL  round trip indented by %s: %r" % (label, got)); fails += 1
        else:
            print("ok    round trip: a block indented by %-12s parses to the same delta" % label)
    # and indentation must not make a WRONG block look right: the count check still applies
    badind = "  PINS-CHANGED: 5\n    a version 1 -> 2\n  CHART-DEPS-CHANGED: 0"
    if parse_block(badind) != "COUNT_MISMATCH":
        print("FAIL  falsifier: an INDENTED block with a bad count was accepted"); fails += 1
    else:
        print("ok    falsifier: an indented block whose count disagrees is still refused")

    # FALSIFIERS -- the parser must refuse what it must not accept
    for label, text in [
        ("prose instead of a block", "THIS TAG CARRIES THE TWO PAIRS AND NOTHING ELSE."),
        ("no block at all", "0.3.638 - some release\n\nwords words"),
    ]:
        if parse_block(text) is not None:
            print("FAIL  falsifier: %s was parsed as a block" % label); fails += 1
        else:
            print("ok    falsifier: %-34s is not a block" % label)
    # a count that disagrees with its own rows must be refused
    bad = "PINS-CHANGED: 5\n  a version 1 -> 2\nCHART-DEPS-CHANGED: 0"
    if parse_block(bad) != "COUNT_MISMATCH":
        print("FAIL  falsifier: a block whose count disagrees with its rows was accepted"); fails += 1
    else:
        print("ok    falsifier: a block whose count disagrees with its rows is refused")
    # THE REAL CASE: 0.3.638's actual prose claim must not satisfy the gate
    real = ("THIS TAG CARRIES THE TWO PAIRS AND NOTHING ELSE. The 27-change catch-up stays on "
            "main for a later tag")
    if parse_block(real) is not None:
        print("FAIL  falsifier: 0.3.638's real prose claim parsed as a block"); fails += 1
    else:
        print("ok    falsifier: 0.3.638's REAL prose claim does not satisfy this gate")

    # ---- the previous-RELEASED-tag walk. An INJECTED probe, so these never touch the registry:
    # a self-test that needs the network is one that gets skipped on the day it matters.
    import unittest.mock as _mock
    walk_cases = [
        ("the immediate predecessor IS published -> used, nothing skipped",
         ["0.3.660", "0.3.659"], {"0.3.660"}, "0.3.660", []),
        ("THE REAL CASE: the predecessor is UNPUBLISHED -> skipped, the next is used",
         ["0.3.658", "0.3.657", "0.3.656"], {"0.3.657", "0.3.656"}, "0.3.657", ["0.3.658"]),
        ("TWO unpublished in a row -> both skipped",
         ["0.3.658", "0.3.657", "0.3.656"], {"0.3.656"}, "0.3.656", ["0.3.658", "0.3.657"]),
        ("THE FLOOR: none published -> no tag and an ERROR, never an empty delta",
         ["0.3.658", "0.3.657"], set(), None, ["0.3.658", "0.3.657"]),
    ]
    for label, cands, published, want_tag, want_skipped in walk_cases:
        with _mock.patch.object(sys.modules[__name__], "candidate_tags", lambda _r, _c=cands: list(_c)):
            tag, skipped, err = previous_released_tag("X", _probe=lambda v, _p=published: v in _p)
        ok = tag == want_tag and skipped == want_skipped and (err is None) == (want_tag is not None)
        print("%s  walk: %s" % ("ok   " if ok else "FAIL ", label))
        if not ok:
            print("        got tag=%r skipped=%r err=%s" % (tag, skipped, bool(err)))
            fails += 1
    # the floor's message must NAME the ambiguity rather than assert one cause
    with _mock.patch.object(sys.modules[__name__], "candidate_tags", lambda _r: ["0.3.658"]):
        _t, _s, err = previous_released_tag("X", _probe=lambda v: False)
    if err and "cannot tell which" in err and "unreachable" in err:
        print("ok    the floor's error names BOTH causes instead of picking one")
    else:
        print("FAIL  the floor's error does not name the registry/unpublished ambiguity"); fails += 1
    # a ref that is not a tag must error, not silently compare against the newest tag
    with _mock.patch.object(sys.modules[__name__], "candidate_tags", lambda _r: []):
        _t, _s, err = previous_released_tag("not-a-tag", _probe=lambda v: True)
    if err and "not a semver tag" in err:
        print("ok    a non-tag ref errors rather than picking a baseline")
    else:
        print("FAIL  a non-tag ref did not error"); fails += 1

    print("tag-delta: %s" % ("OK -- %d field-level delta cases, 4 round trips, 5 falsifiers, "
                             "%d walk cases + 2 floor falsifiers" % (len(cases), len(walk_cases))
                             if not fails else "%d FAILURE(S)" % fails))
    return 1 if fails else 0


def main(argv):
    if "--self-test" in argv:
        return self_test()
    if not argv:
        sys.stderr.write("usage: tag-delta.py <ref> [<newer-ref>] | --self-test\n")
        return 2
    if len(argv) >= 2:
        old, new = argv[0], argv[1]
    else:
        new = argv[0]
        old, skipped, err = previous_released_tag(new)
        if err:
            sys.stderr.write("tag-delta: %s\n" % err)
            return 2
        for s in skipped:
            sys.stderr.write("tag-delta: SKIPPING %s as a baseline -- its chart was never "
                             "published, so a delta against it describes a transition no cluster "
                             "can make.\n" % s)
    po, pn = pins_at(old), pins_at(new)
    do, dn = deps_at(old), deps_at(new)
    if po is None or pn is None:
        sys.stderr.write("tag-delta: no pins file at %s or %s\n" % (old, new))
        return 2
    pd, dd = delta(po, pn), delta(do, dn) or []
    sys.stderr.write("tag-delta: %s -> %s   %d pin change(s), %d chart dependency change(s)\n"
                     % (old, new, len(pd), len(dd)))
    sys.stderr.write("           component count %d -> %d\n" % (len(po), len(pn)))
    print(block(pd, dd))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
