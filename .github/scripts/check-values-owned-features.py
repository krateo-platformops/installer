#!/usr/bin/env python3
"""CI guard: the three places that name a feature must agree EXACTLY, because valuesOwnedFeatures
(self-bootstrap upgrade patch) depends on all of them.

  1. values.schema.json  features.properties          -- the real feature names
  2. values.schema.json  valuesOwnedFeatures.items.enum -- the names a values file may list
  3. files/feature-defaults.yaml                       -- the chart default per feature, which
     templates/self-bootstrap.yaml compares a values feature against to decide whether it DIVERGES

WHY A FILE FOR 3: helm hides values.yaml from .Files (`.Files.Get "values.yaml"` is empty), and
.Values already has the defaults merged in, so a template cannot tell "set" from "default" without a
copy. A hand-copied copy drifts silently; this gate is what stops that.

ASSERTS, both directions, each reported by name:
  * enum == features.properties         (a feature missing from the enum cannot be owned; an enum entry
                                         with no feature is a typo the schema would then accept)
  * feature-defaults keys == features.properties
  * every feature-defaults value is a bool equal to chart/values.yaml's `features.<k>` (false when
    values.yaml ships none) and to the schema `default` where one is declared
  * every values.yaml features key is a schema feature
  * a floor: at least one feature was read, so an empty or renamed input is a failure, not a pass

`--selftest` proves the gate detects drift: it mutates a known-good set in memory, each way, and
requires every mutation to produce errors and the unmutated set to produce none.
"""
import copy, json, sys, yaml

SCHEMA = "chart/values.schema.json"
DEFAULTS = "chart/files/feature-defaults.yaml"
VALUES = "chart/values.yaml"


def check(schema, defaults, values_features):
    errs = []
    props = schema["properties"]["features"]["properties"]
    feats = set(props)
    if not feats:
        return ["read ZERO features from %s: nothing was verified" % SCHEMA]
    node = schema["properties"].get("valuesOwnedFeatures")
    if not node:
        return ["%s declares no valuesOwnedFeatures" % SCHEMA]
    enum = node.get("items", {}).get("enum")
    if not isinstance(enum, list):
        return ["valuesOwnedFeatures.items.enum is missing: the allowed set is unbounded"]
    es = set(enum)
    if len(es) != len(enum):
        errs.append("valuesOwnedFeatures enum has duplicates")
    for k in sorted(feats - es):
        errs.append("feature %r is in features.properties but NOT in the valuesOwnedFeatures enum" % k)
    for k in sorted(es - feats):
        errs.append("valuesOwnedFeatures enum names %r, which is NOT in features.properties" % k)
    ds = set(defaults)
    for k in sorted(feats - ds):
        errs.append("feature %r has no entry in feature-defaults.yaml" % k)
    for k in sorted(ds - feats):
        errs.append("feature-defaults.yaml names %r, which is NOT in features.properties" % k)
    for k in sorted(set(values_features) - feats):
        errs.append("values.yaml features.%s is NOT in features.properties" % k)
    for k in sorted(feats & ds):
        d = defaults[k]
        if not isinstance(d, bool):
            errs.append("feature-defaults.yaml %s must be a bool, got %r" % (k, d))
            continue
        v = values_features.get(k, False)
        if d != v:
            errs.append("feature-defaults.yaml %s=%r but values.yaml ships %r%s" %
                        (k, d, v, "" if k in values_features else " (absent => false)"))
        if "default" in props[k] and props[k]["default"] != d:
            errs.append("feature-defaults.yaml %s=%r but the schema default is %r" % (k, d, props[k]["default"]))
    return errs


def selftest(schema, defaults, vf):
    base = check(schema, defaults, vf)
    if base:
        print("selftest: the UNMUTATED inputs already fail, so no mutation can be judged:")
        for e in base: print("  " + e)
        return 1
    k0 = sorted(schema["properties"]["features"]["properties"])[0]
    cases = []
    def m(name, fn):
        s, d, v = copy.deepcopy(schema), copy.deepcopy(defaults), copy.deepcopy(vf)
        fn(s, d, v); cases.append((name, check(s, d, v)))
    m("enum drops a feature", lambda s, d, v: s["properties"]["valuesOwnedFeatures"]["items"]["enum"].remove(k0))
    m("enum gains a name with no feature", lambda s, d, v: s["properties"]["valuesOwnedFeatures"]["items"]["enum"].append("noSuchFeature"))
    m("schema gains a feature (enum + defaults now short)", lambda s, d, v: s["properties"]["features"]["properties"].update({"newFeat": {"type": "boolean"}}))
    m("schema loses a feature (enum + defaults now long)", lambda s, d, v: s["properties"]["features"]["properties"].pop(k0))
    m("defaults file loses a key", lambda s, d, v: d.pop(k0))
    m("defaults file gains a key", lambda s, d, v: d.update({"ghost": False}))
    m("a default flipped against values.yaml", lambda s, d, v: d.update({"coreProvider": not d["coreProvider"]}))
    m("a default flipped against the schema", lambda s, d, v: s["properties"]["features"]["properties"]["accessReview"].update({"default": True}))
    m("a non-bool default", lambda s, d, v: d.update({k0: "no"}))
    m("values.yaml names an unknown feature", lambda s, d, v: v.update({"typo": True}))
    m("no enum at all", lambda s, d, v: s["properties"]["valuesOwnedFeatures"]["items"].pop("enum"))
    m("zero features", lambda s, d, v: s["properties"]["features"].update({"properties": {}}))
    bad = [n for n, e in cases if not e]
    for n, e in cases:
        print("  %-55s %s" % (n, "DETECTED (%d error(s))" % len(e) if e else "MISSED"))
    if bad:
        print("selftest FAILED: the gate did not detect: %s" % ", ".join(bad))
        return 1
    print("selftest OK: %d mutations, all detected; unmutated inputs pass" % len(cases))
    return 0


def main():
    schema = json.load(open(SCHEMA))
    defaults = yaml.safe_load(open(DEFAULTS)) or {}
    vf = (yaml.safe_load(open(VALUES)) or {}).get("features") or {}
    if "--selftest" in sys.argv:
        return selftest(schema, defaults, vf)
    errs = check(schema, defaults, vf)
    for e in errs:
        print("::error::check-values-owned-features: " + e)
    if errs:
        return 1
    n = len(schema["properties"]["features"]["properties"])
    print("check-values-owned-features: OK -- %d features: enum, features.properties and feature-defaults.yaml agree; defaults match values.yaml and the schema" % n)
    return 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-values-owned-features.py", allow_abbrev=False,
                                 description='values-owned-features gate. With no arguments, runs the gate.')
    ap.add_argument("--selftest", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _parse_args(sys.argv[1:])
    sys.exit(main())
