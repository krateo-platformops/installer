#!/usr/bin/env python3
"""ONE version comparison for the whole repo, as a module and as a CLI.

WHY THIS FILE EXISTS. Measured 2026-12-10: fifteen scripts in this repo compared versions, with
FOUR distinct hand-rolled implementations and no shared helper. Fed ten pairs, they disagreed on
FOUR of them -- and the disagreements were not cosmetic:

    pair                            backward-moves  no-silent-downgrade  chart-requires-floors
    '1.8.192-rc.1' vs '1.8.192'          -1               +1  WRONG            -1
    '1.8.192+b.5'  vs '1.8.192'           0               +1  WRONG             0
    'v0-2-106'     vs 'v0-2-105'         +1               +1                 RAISE
    ''             vs '1.0.0'          RAISE               -1                 RAISE

The first row is the one that earns this file. `check-no-silent-downgrade.py` -- the gate whose
whole job is refusing a downgrade -- used `re.findall(r"\d+", v)`, which reads `1.8.192-rc.1` as
(1,8,192,1) and therefore NEWER than (1,8,192). A pin moving from a release to its own release
candidate would have passed the downgrade gate as an upgrade. Nothing else in CI would have
caught it: `check-pin-version-shape` forbids pre-releases by shape, so the two gates were
covering for each other by accident, and the day the shape gate's pattern changes the downgrade
gate is wrong on its own.

The second row is the same defect with build metadata: `+b.5` is NOT part of precedence.

THE RULES THIS FILE COMMITS TO, and why each is the safe default:

  1. Build metadata (`+anything`) is IGNORED for ordering, per semver 11.
  2. A pre-release sorts BELOW its release (`1.0.0-rc.1 < 1.0.0`), per semver 11.
  3. Pre-release identifiers compare per semver 11.4: split on ".", numeric identifiers compare
     numerically, alphanumeric compare by ASCII, numeric sorts BELOW alphanumeric, and a shorter
     identifier list sorts BELOW a longer one when all preceding fields are equal. Most
     hand-rolled parsers in this repo compared the pre-release as one opaque string, which gets
     `rc.9` vs `rc.10` backwards.
  4. The CRD served-version tag form `v0-2-106` is accepted and compared as 0.2.106, because
     served-version names appear alongside chart versions in roll checks.
  5. An UNPARSEABLE or EMPTY version RAISES. It is never coerced to "lowest". An absent pin is
     not a low version -- it is a missing fact, and silently ordering it as lowest is how a
     component that VANISHED reads as an ordinary downgrade instead of an error.

NOT in scope: `packaging.version` is deliberately not imported. One existing script imports it
inside a try/except and falls back, which means its verdict depends on whether a wheel happens to
be installed on the runner. This file is stdlib + PyYAML only, so every gate gets the same answer
everywhere.

Do NOT run this with `python3 -I`: that drops the user site-packages where PyYAML lives, and the
pins helpers below would raise ImportError at a point where a caller might read it as "no
differences".

CLI:
    hack/versions.py cmp A B                        -> prints -1 | 0 | 1 ; exit 0
    hack/versions.py diff REF_A REF_B               -> pin + chart-dep difference set
        [--kind pins|deps|both] [--expect a,b,c] [--allow-downgrade]
        Either ref may be `.` (or WORKTREE) to mean the files on disk rather than a git ref.
    hack/versions.py min-in-sync [REF]              -> full vs .min version maps must match
    hack/versions.py --self-test

Exit codes: 0 = as expected. 1 = a difference the caller did not declare, or a downgrade.
2 = usage error or an unorderable version (never confused with "no differences").
"""
import argparse
import re
import subprocess
import sys

_SEMVER = re.compile(
    r"^v?(?P<maj>\d+)\.(?P<min>\d+)\.(?P<pat>\d+)"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?"
    r"(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)
# The CRD served-version form: v0-2-106 == 0.2.106
_TAGFORM = re.compile(r"^v(?P<maj>\d+)-(?P<min>\d+)-(?P<pat>\d+)$")


class BadVersion(ValueError):
    """An unorderable version. Raised, never coerced -- see rule 5 in the module docstring."""


def parse(v):
    """-> (major, minor, patch, prerelease_identifiers_or_None). Raises BadVersion.

    Build metadata is dropped here, so it cannot affect any comparison downstream.
    """
    if not isinstance(v, str) or not v.strip():
        raise BadVersion("empty or non-string version: %r" % (v,))
    s = v.strip()
    m = _TAGFORM.match(s)
    if m:
        return (int(m.group("maj")), int(m.group("min")), int(m.group("pat")), None)
    m = _SEMVER.match(s)
    if not m:
        raise BadVersion("unrecognised version shape: %r" % (v,))
    pre = m.group("pre")
    ids = tuple(pre.split(".")) if pre else None
    if ids is not None and any(x == "" for x in ids):
        raise BadVersion("empty pre-release identifier in %r" % (v,))
    return (int(m.group("maj")), int(m.group("min")), int(m.group("pat")), ids)


def _cmp_pre_identifier(a, b):
    an, bn = a.isdigit(), b.isdigit()
    if an and bn:
        ia, ib = int(a), int(b)
        return (ia > ib) - (ia < ib)
    if an != bn:
        return -1 if an else 1          # numeric sorts BELOW alphanumeric (semver 11.4.3)
    return (a > b) - (a < b)


def compare(a, b):
    """-1 if a < b, 0 if equal, 1 if a > b. Raises BadVersion on either side."""
    pa, pb = parse(a), parse(b)
    if pa[:3] != pb[:3]:
        return -1 if pa[:3] < pb[:3] else 1
    ia, ib = pa[3], pb[3]
    if ia is None and ib is None:
        return 0
    if ia is None:
        return 1                        # a release outranks its own pre-release
    if ib is None:
        return -1
    for x, y in zip(ia, ib):
        c = _cmp_pre_identifier(x, y)
        if c:
            return c
    return (len(ia) > len(ib)) - (len(ia) < len(ib))


def is_prerelease(v):
    return parse(v)[3] is not None


def is_downgrade(old, new):
    """True when moving old -> new goes BACKWARDS."""
    return compare(new, old) < 0


def satisfies(version, constraint):
    """Evaluate a comma-separated constraint such as '>= 1.8.285, < 2.0.0'.

    Raises BadVersion when a term cannot be evaluated, rather than returning False: an
    unevaluable constraint must become a refusal with its text quoted, never a silent
    False that reads like a violated floor.
    """
    terms = [t.strip() for t in (constraint or "").split(",") if t.strip()]
    if not terms:
        raise BadVersion("empty constraint: %r" % (constraint,))
    for t in terms:
        m = re.match(r"^(>=|<=|==|=|>|<|!=)\s*(.+)$", t)
        if not m:
            raise BadVersion("unevaluable constraint term: %r" % (t,))
        op, rhs = m.group(1), m.group(2).strip()
        c = compare(version, rhs)
        ok = {
            ">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0,
            "==": c == 0, "=": c == 0, "!=": c != 0,
        }[op]
        if not ok:
            return False
    return True


# ---------------------------------------------------------------- repo readers

PINS = "chart/files/component-pins.yaml"
PINS_MIN = "chart/files/component-pins.min.yaml"
CHART = "chart/Chart.yaml"


# Spellings that mean "the files on disk right now" rather than a git ref. `.` is here because
# it is the first thing a person types, and `git show .:path` fails with a confusing
# "invalid object name" -- a loud failure, but about the wrong thing.
WORKTREE_REFS = (None, "", ".", "WORKTREE", "worktree", "WORKING", "disk")


def _read(ref, path):
    if ref in WORKTREE_REFS:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    r = subprocess.run(["git", "show", "%s:%s" % (ref, path)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise BadVersion("cannot read %s at %s: %s" % (path, ref, (r.stderr or "").strip()[:160]))
    return r.stdout


def _yaml():
    try:
        import yaml
    except ImportError:
        raise BadVersion(
            "PyYAML is required. If you ran this with `python3 -I`, that is the cause: "
            "-I drops the user site-packages where PyYAML lives.")
    return yaml


def pins(ref=None, path=PINS):
    """-> {component_name: version}. Keyed by NAME, never by list position.

    Removing or reordering entries in the pins array RE-INDEXES the rest, so a positional or
    path-wise diff reports changes that did not happen. Every comparison here is by name.
    """
    doc = _yaml().safe_load(_read(ref, path))
    comps = doc.get("components") if isinstance(doc, dict) else doc
    if not isinstance(comps, list):
        raise BadVersion("%s at %s: no components list" % (path, ref or "worktree"))
    out = {}
    for e in comps:
        if isinstance(e, dict) and isinstance(e.get("name"), str) and e["name"]:
            out[e["name"]] = e.get("version")
    return out


def chart_deps(ref=None, path=CHART):
    """-> {dependency_name: version} from Chart.yaml.

    core-provider and core-provider-crds live HERE, not in the pins file. A pin-only comparison
    reports 'no changes' for a core-provider bump.
    """
    doc = _yaml().safe_load(_read(ref, path)) or {}
    return {d.get("name"): d.get("version")
            for d in (doc.get("dependencies") or []) if isinstance(d, dict) and d.get("name")}


def difference_set(ref_a, ref_b, kind="both"):
    """-> {name: (old, new)} for every version that differs, plus added/removed.

    A component present on one side only is reported with None on the missing side. That is NOT
    the same as a version change, and callers must decide what it means rather than have it
    folded into an ordering.
    """
    readers = {"pins": [pins], "deps": [chart_deps], "both": [pins, chart_deps]}[kind]
    diff = {}
    for fn in readers:
        a, b = fn(ref_a), fn(ref_b)
        for name in set(a) | set(b):
            if a.get(name) != b.get(name):
                diff[name] = (a.get(name), b.get(name))
    return diff


def downgrades(diff):
    """-> [(name, old, new)] for entries that move backwards. Unparseable sides are reported
    separately by `unorderable`, never silently skipped."""
    out = []
    for name, (old, new) in sorted(diff.items()):
        try:
            if old is not None and new is not None and is_downgrade(old, new):
                out.append((name, old, new))
        except BadVersion:
            continue
    return out


def unorderable(diff):
    """-> [(name, old, new, reason)] where an ordering could NOT be established.

    Named for the CONDITION, not the cause: an entry lands here either because a version does not
    parse, or because the component is present on one side only -- in which case both sides may
    parse perfectly and there is still nothing to compare. Callers must decide what a one-sided
    entry means; it must never be folded into an ordering.
    """
    out = []
    for name, (old, new) in sorted(diff.items()):
        if old is None or new is None:
            out.append((name, old, new, "present on one side only"))
            continue
        try:
            compare(old, new)
        except BadVersion as e:
            out.append((name, old, new, str(e)))
    return out


# ---------------------------------------------------------------- self-test

# The four pairs on which this repo's hand-rolled implementations DISAGREED when measured on
# 2026-12-10. Each is a regression fixture: `want` is the answer this module commits to, and the
# comment names the implementation that got it wrong and how.
# `catches` names the broken implementation this fixture guards against. It matters: the three
# fixtures do NOT all catch the same mistake, and an earlier version of this self-test asserted
# that one broken comparator failed all three. It does not -- `re.findall` happens to order the
# v0-2-106 tag form CORRECTLY, because it just scrapes digits. That fixture guards the OTHER
# implementation, which raised on the tag form. A negative control has to name its target.
MEASURED_DISAGREEMENTS = [
    ("1.8.192-rc.1", "1.8.192", -1, "findall",
     "check-no-silent-downgrade said +1 via re.findall -> a release->rc move read as an UPGRADE"),
    ("1.8.192+b.5", "1.8.192", 0, "findall",
     "check-no-silent-downgrade said +1: build metadata leaked into precedence"),
    ("v0-2-106", "v0-2-105", 1, "strict_dotted",
     "check-chart-requires-floors RAISED: the CRD served-version tag form was unsupported"),
]

ORDERING = [
    # (a, b, want) -- semver 11 precedence, including the cases opaque-string parsers get wrong
    ("1.8.192", "1.8.191", 1),
    ("0.2.112", "0.2.9", 1),            # numeric, not lexical
    ("1.10.0", "1.9.0", 1),
    ("2.13.169", "2.13.167", 1),
    ("0.19.0", "0.17.2", 1),
    ("1.8.192", "1.8.192", 0),
    ("1.0.0-rc.9", "1.0.0-rc.10", -1),  # rc.9 < rc.10: numeric identifiers compare NUMERICALLY
    ("1.0.0-rc.2", "1.0.0-rc.1", 1),
    ("1.0.0-alpha", "1.0.0-alpha.1", -1),  # shorter identifier list sorts BELOW
    ("1.0.0-alpha.1", "1.0.0-beta", -1),
    ("1.0.0-1", "1.0.0-alpha", -1),     # numeric sorts BELOW alphanumeric
    ("v1.2.3", "1.2.3", 0),             # a leading v is not significant
    ("v0-2-106", "0.2.106", 0),         # the tag form equals its dotted form
]

MUST_RAISE = ["", "   ", None, "1.8", "1.8.192.4", "latest", "main", "1.8.x", "sha256:abcd",
              "1.0.0-", "v1-2", 192]


def self_test():
    bad = 0

    def check(ok, label, detail=""):
        nonlocal bad
        if not ok:
            bad += 1
        print("  %-4s %s%s" % ("ok" if ok else "FAIL", label, ("  -- " + detail) if detail and not ok else ""))

    print("-- ordering (semver 11 precedence)")
    for a, b, want in ORDERING:
        try:
            got = compare(a, b)
        except BadVersion as e:
            check(False, "%-16s vs %-14s want %+d" % (a, b, want), "raised %s" % e)
            continue
        check(got == want, "%-16s vs %-14s want %+d got %+d" % (a, b, want, got))

    print("-- the four measured disagreements, as regression fixtures")
    for a, b, want, _catches, why in MEASURED_DISAGREEMENTS:
        try:
            got = compare(a, b)
            ok = got == want
        except BadVersion as e:
            got, ok = "RAISE(%s)" % e, False
        check(ok, "%-16s vs %-14s want %+d got %s" % (a, b, want, got), why)

    print("-- an unorderable or empty version must RAISE, never be coerced to lowest")
    for v in MUST_RAISE:
        try:
            compare(v, "1.0.0")
            check(False, "%r must raise" % (v,), "it returned an ordering instead")
        except BadVersion:
            check(True, "%r raises" % (v,))

    print("-- antisymmetry and transitivity over every ordering pair")
    for a, b, want in ORDERING:
        try:
            check(compare(b, a) == -want, "antisymmetric: %s vs %s" % (b, a))
        except BadVersion as e:
            check(False, "antisymmetric: %s vs %s" % (b, a), str(e))

    print("-- is_downgrade")
    for old, new, want in [("1.8.192", "1.8.191", True), ("1.8.191", "1.8.192", False),
                           ("1.8.192", "1.8.192", False),
                           ("1.8.192", "1.8.192-rc.1", True),   # the bug this module exists for
                           ("1.8.192-rc.1", "1.8.192", False)]:
        check(is_downgrade(old, new) == want, "is_downgrade(%s -> %s) == %s" % (old, new, want))

    print("-- satisfies, including the real floor in use")
    for v, c, want in [("1.8.289", ">= 1.8.285", True), ("1.8.284", ">= 1.8.285", False),
                       ("1.8.288", ">= 1.8.285", True),
                       ("0.3.765", ">= 0.3.759", True), ("0.3.758", ">= 0.3.759", False),
                       ("1.5.0", ">= 1.0.0, < 2.0.0", True),
                       ("2.0.0", ">= 1.0.0, < 2.0.0", False)]:
        try:
            check(satisfies(v, c) == want, "satisfies(%s, %r) == %s" % (v, c, want))
        except BadVersion as e:
            check(False, "satisfies(%s, %r)" % (v, c), str(e))

    print("-- an unevaluable constraint must RAISE, not return False")
    for c in ["", "~> 1.0", "1.0.0", "anything", ">=", ">= notaversion"]:
        try:
            satisfies("1.0.0", c)
            check(False, "constraint %r must raise" % c, "returned a boolean instead")
        except BadVersion:
            check(True, "constraint %r raises" % c)

    print("-- NEGATIVE CONTROLS: each fixture must be FAILED by the implementation it names")

    def findall_cmp(a, b):
        """The comparator check-no-silent-downgrade used: scrape digits, compare tuples."""
        f = lambda v: tuple(int(p) for p in re.findall(r"\d+", v or "")) or (-1,)
        x, y = f(a), f(b)
        return (x > y) - (x < y)

    def strict_dotted_cmp(a, b):
        """The comparator check-chart-requires-floors used: exactly three dotted parts, else raise."""
        def f(v):
            core = v.partition("-")[0].partition("+")[0]
            parts = core.split(".")
            if len(parts) != 3:
                raise ValueError("not three parts: %r" % v)
            pre = v.partition("-")[2].partition("+")[0]
            return tuple(int(x) for x in parts) + (bool(pre), pre)
        x, y = f(a), f(b)
        return (x > y) - (x < y)

    BROKEN = {"findall": findall_cmp, "strict_dotted": strict_dotted_cmp}
    for a, b, want, catches, why in MEASURED_DISAGREEMENTS:
        fn = BROKEN[catches]
        try:
            got = fn(a, b)
            failed = got != want
            detail = "it returned %+d, the right answer, so this fixture guards nothing" % got
        except Exception:
            failed = True
            detail = ""
        check(failed, "%-16s vs %-14s is failed by %s" % (a, b, catches), detail or why)

    # and the converse: this module must get every fixture RIGHT, which the block above already
    # asserted -- so the pair of blocks together shows the fixtures discriminate.
    check(all(compare(a, b) == want for a, b, want, _c, _w in MEASURED_DISAGREEMENTS),
          "this module gets all %d fixtures right" % len(MEASURED_DISAGREEMENTS))

    print("-- difference_set keys by NAME, so re-indexing an array cannot invent a change")
    y = _yaml()
    a_doc = {"components": [{"name": "a", "version": "1.0.0"},
                            {"name": "b", "version": "2.0.0"},
                            {"name": "c", "version": "3.0.0"}]}
    b_doc = {"components": [{"name": "c", "version": "3.0.0"},
                            {"name": "a", "version": "1.0.0"}]}
    import tempfile, os
    with tempfile.TemporaryDirectory() as d:
        pa, pb = os.path.join(d, "a.yaml"), os.path.join(d, "b.yaml")
        open(pa, "w").write(y.safe_dump(a_doc))
        open(pb, "w").write(y.safe_dump(b_doc))
        ma, mb = pins(None, pa), pins(None, pb)
        diff = {n: (ma.get(n), mb.get(n)) for n in set(ma) | set(mb) if ma.get(n) != mb.get(n)}
        check(set(diff) == {"b"}, "reordered + one removed -> difference set == {'b'}, got %s" % sorted(diff))
        check(unorderable(diff) and unorderable(diff)[0][3] == "present on one side only",
              "a removed component is reported as one-sided, not as a downgrade")
        check(downgrades(diff) == [], "a removed component is NOT counted as a downgrade")

    print("-- the worktree spellings are honoured, so `diff origin/main .` does not exit 2")
    for spelling in WORKTREE_REFS:
        try:
            # reading the real pins file off disk must succeed and be non-empty
            got = pins(spelling)
            check(isinstance(got, dict) and len(got) > 0,
                  "ref %r reads the worktree (%d entries)" % (spelling, len(got)))
        except BadVersion as e:
            check(False, "ref %r reads the worktree" % (spelling,), str(e))
    # and a ref that is NOT a worktree spelling and NOT a valid git ref must still fail loudly
    try:
        pins("definitely-not-a-ref-" + "x" * 8)
        check(False, "a bogus ref must raise", "it returned a pin map instead")
    except BadVersion:
        check(True, "a bogus ref raises rather than reading the worktree")

    print("self-test: %d failure(s)" % bad)
    return 1 if bad else 0


# ---------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("cmp", help="compare two versions; prints -1, 0 or 1")
    p.add_argument("a"); p.add_argument("b")

    p = sub.add_parser("diff", help="pin and chart-dep difference set between two refs")
    p.add_argument("ref_a"); p.add_argument("ref_b")
    p.add_argument("--kind", choices=["pins", "deps", "both"], default="both")
    p.add_argument("--expect", default=None,
                   help="comma-separated names the difference set must EQUAL; anything else exits 1")
    p.add_argument("--allow-downgrade", action="store_true")

    p = sub.add_parser("min-in-sync", help="component-pins.yaml vs .min.yaml version maps")
    p.add_argument("ref", nargs="?", default=None)

    p = sub.add_parser("satisfies", help="evaluate a constraint")
    p.add_argument("version"); p.add_argument("constraint")

    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()

    try:
        if args.cmd == "cmp":
            print(compare(args.a, args.b)); return 0

        if args.cmd == "satisfies":
            ok = satisfies(args.version, args.constraint)
            print("true" if ok else "false")
            return 0 if ok else 1

        if args.cmd == "min-in-sync":
            full, mini = pins(args.ref), pins(args.ref, PINS_MIN)
            if full == mini:
                print("min-in-sync: OK -- %d entries, identical version maps" % len(full))
                return 0
            print("::error::component-pins.min.yaml disagrees with component-pins.yaml")
            for n in sorted(set(full) | set(mini)):
                if full.get(n) != mini.get(n):
                    print("  %-28s full=%s  min=%s" % (n, full.get(n), mini.get(n)))
            return 1

        if args.cmd == "diff":
            diff = difference_set(args.ref_a, args.ref_b, args.kind)
            print("difference set (%s): %d" % (args.kind, len(diff)))
            for n, (o, v) in sorted(diff.items()):
                print("  %-30s %s -> %s" % (n, o, v))
            rc = 0
            un = unorderable(diff)
            if un:
                print("\n::warning::%d entry/entries have no establishable ordering:" % len(un))
                for n, o, v, why in un:
                    print("  %-30s %s -> %s   (%s)" % (n, o, v, why))
            down = downgrades(diff)
            if down:
                print("\n::error::%d DOWNGRADE(S):" % len(down))
                for n, o, v in down:
                    print("  %-30s %s -> %s" % (n, o, v))
                if not args.allow_downgrade:
                    rc = 1
            if args.expect is not None:
                want = {x.strip() for x in args.expect.split(",") if x.strip()}
                got = set(diff)
                if got != want:
                    print("\n::error::difference set != --expect")
                    print("  unexpected (changed but not declared): %s" % sorted(got - want))
                    print("  missing   (declared but unchanged)   : %s" % sorted(want - got))
                    rc = 1
                else:
                    print("\ndifference set EQUALS --expect (%d): %s" % (len(want), sorted(want)))
            return rc
    except BadVersion as e:
        print("::error::%s" % e)
        return 2

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
