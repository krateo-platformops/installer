#!/usr/bin/env python3
"""Would an installer roll move any component BACKWARD?  Answered from three CAPTURED files.

OPERATOR TOOL, NOT A PR GATE. Not wired into any workflow. It reads NO cluster: it calls neither
kubectl nor helm, because a tool that reads live state cannot be run against a capture taken an
hour ago, and captures come from whoever owns the cluster. Run it BEFORE a roll on a
hand-operated cluster.

THE MECHANISM, which is the whole point. For every entry in the Installer CR's spec.components:

    effective = the release's .Values.components override for that name, IF it carries a version
                ELSE the chart's baked pin (chart/files/component-pins.yaml) for that name
    compare `effective` against the CR's CURRENT version

An entry ABSENT from the overrides does not keep its CR value: it falls back to the baked pin.
`spec.components` is an array the self-bootstrap's merge patch replaces WHOLESALE, so a roll
re-asserts the entire effective set. Diffing only the components you mean to change cannot see
this; that is how a "scoped values roll" turned out to be a 21-component regression.

THE TRAP THIS TOOL'S SELF-TEST PINS. `overrides.get(name, baked)` only uses the default when the
KEY IS ABSENT, not when it is present holding None. demo carries a real override entry
`{name: agentgateway, version: None, registerOnly: True}`; `.get` scored it NO-PIN instead of
falling back to the baked pin, which would hide a real backward move. `effective()` tests
presence AND non-null explicitly, and a self-test case fails if that test is weakened.

CLASSES (one per CR entry)
  FORWARD     effective > CR
  BACKWARD    effective < CR                          -> exit 1
  UNCHANGED   effective == CR
  NO-PIN      no usable override AND no baked pin: the roll would not assert this component
              (loud, listed, but not itself a failure: nothing is moved)
  UNPARSEABLE a version on either side this tool cannot order  -> exit 3, never skipped

VERSION SHAPES. `1.8.281`, `0.2.95`, `2.13.161`; an optional leading `v`; a `-prerelease` suffix
(sorts BELOW its release, as semver); `+build` ignored; and the served-tag form `v1-12-90`, which
orders as 1.12.90. Anything else (two parts, `latest`, `1.8`, a float, a list) is UNPARSEABLE:
ordering it would be a guess, and a guess that says "unchanged" hides a backward move. It is
reported by name with the offending value and fails the run (exit 3). A version that is merely
`None`/"" in an override is "no version here", not unparseable: it falls back to the baked pin.

EXIT CODES
  0  no BACKWARD and no UNPARSEABLE
  1  at least one BACKWARD (wins over 3: it is the finding that matters)
  2  usage or input error (unreadable file, wrong shape, duplicate name): nothing was judged
  3  no BACKWARD, but at least one UNPARSEABLE: could not be judged, so not a pass

Usage:
    backward-moves.py --cr CR.json --values VALUES.json --pins PINS.yaml
    backward-moves.py --self-test
CR.json      `kubectl get installer X -o jsonpath='{.spec.components}'`, or a whole CR, or
             {components: [...]}
VALUES.json  `helm get values RELEASE -o json` ({components: [...]}), or the bare list
PINS.yaml    chart/files/component-pins.yaml ({components: [...]})
"""
import argparse
import json
import os
import re
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import versions  # noqa: E402  -- the repo's one version comparator



def compare_versions(a, b):
    """-1 | 0 | 1 through hack/versions.py, the repo's one comparator. Raises ValueError
    (versions.BadVersion is one) on anything it cannot order: ordering it would be a guess.

    Replaces a local parse_version that compared the pre-release as one opaque string, so a roll
    from `1.0.0-rc.10` to `1.0.0-rc.9` was reported FORWARD."""
    return versions.compare(a, b)


def _components(doc, label, may_be_absent=False):
    if isinstance(doc, dict) and isinstance(doc.get("spec"), dict):
        doc = doc["spec"].get("components")
    elif isinstance(doc, dict) and "components" in doc:
        doc = doc["components"]
    elif may_be_absent and isinstance(doc, dict):
        return {}  # `helm get values` of a release with no component overrides: no `components` key
    if doc is None:
        if may_be_absent:
            return {}
        raise ValueError("%s: no components list" % label)
    if not isinstance(doc, list):
        raise ValueError("%s: expected a components list, got %s" % (label, type(doc).__name__))
    out = {}
    for e in doc:
        if not isinstance(e, dict) or not isinstance(e.get("name"), str) or not e["name"]:
            raise ValueError("%s: entry without a string name: %r" % (label, e))
        if e["name"] in out:
            raise ValueError("%s: duplicate entry %r (ambiguous which one wins)" % (label, e["name"]))
        out[e["name"]] = e
    return out


def _has_version(entry):
    """Presence AND non-null AND non-empty. NOT `.get(name, default)`: see the module docstring."""
    return entry is not None and entry.get("version") is not None and entry.get("version") != ""


def effective(name, overrides, pins):
    """(version, source) with source in override|baked|none."""
    ov = overrides.get(name)
    if _has_version(ov):
        return ov["version"], "override"
    bk = pins.get(name)
    if _has_version(bk):
        return bk["version"], "baked"
    return None, "none"


def classify(cr, overrides, pins):
    rows = []
    for name, entry in cr.items():
        cur = entry.get("version")
        eff, src = effective(name, overrides, pins)
        if eff is None:
            rows.append((name, "NO-PIN", cur, None, src, ""))
            continue
        try:
            order = compare_versions(eff, cur)
        except ValueError as ex:
            rows.append((name, "UNPARSEABLE", cur, eff, src, str(ex)))
            continue
        k = "UNCHANGED" if order == 0 else ("FORWARD" if order > 0 else "BACKWARD")
        rows.append((name, k, cur, eff, src, ""))
    return rows


def verdict(rows):
    kinds = {r[1] for r in rows}
    return 1 if "BACKWARD" in kinds else (3 if "UNPARSEABLE" in kinds else 0)


def report(rows, out):
    order = ["BACKWARD", "UNPARSEABLE", "NO-PIN", "FORWARD", "UNCHANGED"]
    counts = {k: sum(1 for r in rows if r[1] == k) for k in order}
    out.write("backward-moves: %d CR component(s): %s\n" % (
        len(rows), ", ".join("%s=%d" % (k, counts[k]) for k in order)))
    for k in order[:4]:
        for name, kind, cur, eff, src, why in sorted(rows):
            if kind == k:
                out.write("  %-11s %-34s CR %-10s -> effective %-10s (%s)%s\n" % (
                    kind, name, cur, eff, src, "  " + why if why else ""))
    return counts


def _selftest():
    P = lambda *a: {n: {"name": n, "version": v} for n, v in a}
    CR = lambda *a: {n: {"name": n, "version": v} for n, v in a}
    OV = lambda *es: {e["name"]: e for e in es}
    fails = []
    n = [0]

    def check(label, got, want):
        n[0] += 1
        if got != want:
            fails.append(label)
            print("  FAIL %s: got %r want %r" % (label, got, want))
        else:
            print("  ok   %s" % label)

    def kinds(cr, ov, pins):
        return {r[0]: r[1] for r in classify(cr, ov, pins)}

    # parsing
    check("parse 1.8.281", versions.parse("1.8.281")[:3], (1, 8, 281))
    check("parse 0.2.95", versions.parse("0.2.95")[:3], (0, 2, 95))
    check("parse 2.13.161", versions.parse("2.13.161")[:3], (2, 13, 161))
    check("parse v1-12-90 == 1.12.90", versions.parse("v1-12-90")[:3], versions.parse("1.12.90")[:3])
    check("numeric not lexical: 1.8.100 > 1.8.99", compare_versions("1.8.100", "1.8.99"), 1)
    check("numeric not lexical: 0.7.11 > 0.7.4", compare_versions("0.7.11", "0.7.4"), 1)
    check("prerelease < release", compare_versions("1.0.0-rc1", "1.0.0"), -1)
    check("prerelease ids compare numerically: rc.10 > rc.9", compare_versions("1.0.0-rc.10", "1.0.0-rc.9"), 1)
    check("+build is not precedence", compare_versions("1.8.192+b.5", "1.8.192"), 0)
    for bad in ("latest", "1.8", "1.8.x", "", "v1-12", None, 1.8, ["1.0.0"]):
        try:
            versions.parse(bad)
            check("unparseable %r raises" % (bad,), "no raise", "raise")
        except ValueError:
            check("unparseable %r raises" % (bad,), "raise", "raise")

    # direction
    cr = CR(("a", "1.8.100"))
    check("forward", kinds(cr, {}, P(("a", "1.8.101"))), {"a": "FORWARD"})
    check("backward", kinds(cr, {}, P(("a", "1.8.99"))), {"a": "BACKWARD"})
    check("unchanged", kinds(cr, {}, P(("a", "1.8.100"))), {"a": "UNCHANGED"})
    check("tag form vs dotted unchanged", kinds(CR(("a", "v1-12-90")), {}, P(("a", "1.12.90"))), {"a": "UNCHANGED"})
    # OLD: rc.9 vs rc.10 compared as text, so a roll moving rc.10 -> rc.9 was called FORWARD
    check("prerelease rc.10 -> rc.9 is BACKWARD", kinds(CR(("a", "1.0.0-rc.10")), {}, P(("a", "1.0.0-rc.9"))), {"a": "BACKWARD"})
    check("prerelease rc.9 -> rc.10 is FORWARD", kinds(CR(("a", "1.0.0-rc.9")), {}, P(("a", "1.0.0-rc.10"))), {"a": "FORWARD"})
    check("tag form backward", kinds(CR(("a", "v1-12-90")), {}, P(("a", "1.12.89"))), {"a": "BACKWARD"})

    # the mechanism: absent from overrides -> baked pin, NOT the CR value
    check("absent override falls to baked pin (backward)", kinds(cr, OV({"name": "other", "version": "9.9.9"}), P(("a", "1.8.1"))), {"a": "BACKWARD"})
    check("override wins over baked", kinds(cr, OV({"name": "a", "version": "1.8.200"}), P(("a", "1.8.1"))), {"a": "FORWARD"})
    check("override backward under a forward baked pin", kinds(cr, OV({"name": "a", "version": "1.8.1"}), P(("a", "1.8.500"))), {"a": "BACKWARD"})

    # THE NULL-VERSION CASE: present with version None must fall back to the baked pin, not NO-PIN
    nullov = OV({"name": "agentgateway", "version": None, "registerOnly": True})
    got = classify(CR(("agentgateway", "0.5.0")), nullov, P(("agentgateway", "0.4.0")))
    check("null-version override falls back to baked pin (BACKWARD, not NO-PIN)", got[0][1], "BACKWARD")
    check("null-version override reports source=baked", got[0][4], "baked")
    check("override with no version key falls back", kinds(CR(("agentgateway", "0.5.0")), OV({"name": "agentgateway"}), P(("agentgateway", "0.4.0"))), {"agentgateway": "BACKWARD"})
    check("empty-string override version falls back", kinds(CR(("agentgateway", "0.5.0")), OV({"name": "agentgateway", "version": ""}), P(("agentgateway", "0.4.0"))), {"agentgateway": "BACKWARD"})

    # NO-PIN and UNPARSEABLE
    check("no override, no pin -> NO-PIN", kinds(cr, {}, {}), {"a": "NO-PIN"})
    check("null override, no pin -> NO-PIN", kinds(cr, OV({"name": "a", "version": None}), {}), {"a": "NO-PIN"})
    check("unparseable effective is loud", kinds(cr, {}, P(("a", "latest"))), {"a": "UNPARSEABLE"})
    check("unparseable CR version is loud", kinds(CR(("a", "1.8")), {}, P(("a", "1.8.1"))), {"a": "UNPARSEABLE"})
    check("CR entry with no version is loud", kinds(CR(("a", None)), {}, P(("a", "1.8.1"))), {"a": "UNPARSEABLE"})
    check("float version is loud", kinds(cr, OV({"name": "a", "version": 1.8}), {}), {"a": "UNPARSEABLE"})

    # verdict / exit codes
    r = lambda *k: [("x", kk, "", "", "", "") for kk in k]
    check("exit: clean", verdict(r("FORWARD", "UNCHANGED", "NO-PIN")), 0)
    check("exit: backward", verdict(r("FORWARD", "BACKWARD")), 1)
    check("exit: unparseable only", verdict(r("UNCHANGED", "UNPARSEABLE")), 3)
    check("exit: backward wins over unparseable", verdict(r("UNPARSEABLE", "BACKWARD")), 1)
    check("exit: empty CR is clean", verdict([]), 0)

    # input shapes
    check("shape: bare list", list(_components([{"name": "a", "version": "1.0.0"}], "t")), ["a"])
    check("shape: whole CR", list(_components({"spec": {"components": [{"name": "a"}]}}, "t")), ["a"])
    check("shape: helm values without components is empty", _components({"features": {}}, "t", may_be_absent=True), {})
    for label, bad in (("CR without components", {"features": {}}), ("null CR components", {"components": None})):
        try:
            _components(bad, "t")
            check("shape rejects %s" % label, "accepted", "rejected")
        except ValueError:
            check("shape rejects %s" % label, "rejected", "rejected")
    for label, bad in (("duplicate", [{"name": "a"}, {"name": "a"}]), ("nameless", [{"version": "1.0.0"}]), ("not a list", {"components": "x"})):
        try:
            _components(bad, "t")
            check("shape rejects %s" % label, "accepted", "rejected")
        except ValueError:
            check("shape rejects %s" % label, "rejected", "rejected")

    print("self-test: %d case(s), %d failure(s)" % (n[0], len(fails)))
    return 1 if fails else 0


def _load(path, yaml_ok=False):
    with open(path) as f:
        return yaml.safe_load(f) if yaml_ok else json.load(f)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--cr")
    ap.add_argument("--values")
    ap.add_argument("--pins")
    a = ap.parse_args(argv)
    if a.self_test:
        return _selftest()
    if not (a.cr and a.values and a.pins):
        ap.error("--cr, --values and --pins are all required (or --self-test)")
    try:
        cr = _components(_load(a.cr), "CR")
        ov = _components(_load(a.values), "values", may_be_absent=True)
        pins = _components(_load(a.pins, yaml_ok=True), "pins")
    except (OSError, ValueError, yaml.YAMLError) as ex:
        sys.stderr.write("backward-moves: input error, nothing judged: %s\n" % ex)
        return 2
    rows = classify(cr, ov, pins)
    report(rows, sys.stdout)
    return verdict(rows)


if __name__ == "__main__":
    sys.exit(main())
