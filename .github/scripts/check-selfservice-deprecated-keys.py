#!/usr/bin/env python3
"""Refuse a DEPRECATED selfservice-platform key that the chart's schema or values still carry.

WHY THIS EXISTS. `chart/values.schema.json` declares `selfservicePlatform` with
`additionalProperties: false`, and that constraint does NOT survive into the generated Installer
CRD: the CRD node carries `x-kubernetes-preserve-unknown-fields: true`, so an undeclared key is
PRESERVED, not pruned (a server-side dry-run accepted and stored an invented key). The closed schema
therefore does not make a combination unreachable through the CR.

The consequence that matters: the selfservice chart still reads a DEPRECATED key,
`llm-gateway-service-names`, superseded by `llm-cost-sources`. Setting both fails the chart's
render, for every tenant. Nothing stops the pair at the CR, so the only control left on THIS side is
never to offer the deprecated key: not declared in the schema, not set in the values.

WHAT THIS ASSERTS, against chart/values.schema.json and chart/values.yaml:
  1. no deprecated key (DEPRECATED_KEYS below) is declared as a property anywhere in the schema;
  2. none is set anywhere in chart/values.yaml.
Prose that merely MENTIONS a key (a description) is not a declaration and is not refused.

SCOPE. This is a gate on what this repo offers. It does not close the CRD node (that is upstream
codegen) and it is not the retracted-versions list, which is keyed on chart and version, not on key.

FAILS CLOSED. If either file cannot be read or parsed the gate exits 2 and says it did NOT judge the
change; a finding exits 1. The two are different on purpose.

    python3 .github/scripts/check-selfservice-deprecated-keys.py             -> check this repo
    python3 .github/scripts/check-selfservice-deprecated-keys.py --self-test -> fixtures
"""
import json
import os
import sys

import yaml

SCHEMA = "chart/values.schema.json"
VALUES = "chart/values.yaml"

# deprecated key -> what to use instead. ADD A KEY HERE; nothing else needs to change.
DEPRECATED_KEYS = {
    "llm-gateway-service-names": "llm-cost-sources",
}
# The key the deprecated one collides with, named in the refusal.
SUCCESSOR_FAILS_WITH = "the selfservice chart's render"


def refusal(key, where):
    return ("deprecated key `%s` is %s. It is deprecated and superseded by `%s`; setting it "
            "alongside `%s` fails %s (for every tenant), and the Installer CRD does not prune it "
            "(x-kubernetes-preserve-unknown-fields), so it is not a closed set. Remove it and use "
            "`%s`." % (key, where, DEPRECATED_KEYS[key], DEPRECATED_KEYS[key],
                       SUCCESSOR_FAILS_WITH, DEPRECATED_KEYS[key]))


def schema_declarations(node, path="$"):
    """Yield (key, path) for each deprecated key declared as a `properties` entry, at any depth."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            for k in props:
                if k in DEPRECATED_KEYS:
                    yield k, "%s.properties" % path
        for k, v in node.items():
            yield from schema_declarations(v, "%s.%s" % (path, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from schema_declarations(v, "%s[%d]" % (path, i))


def values_settings(node, path="$"):
    """Yield (key, path) for each deprecated key present as a mapping key at any depth."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in DEPRECATED_KEYS:
                yield k, "%s.%s" % (path, k)
            yield from values_settings(v, "%s.%s" % (path, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from values_settings(v, "%s[%d]" % (path, i))


def judge(schema, values):
    """-> list of refusal strings."""
    out = []
    for k, p in schema_declarations(schema):
        out.append(refusal(k, "DECLARED in %s at %s" % (SCHEMA, p)))
    for k, p in values_settings(values):
        out.append(refusal(k, "SET in %s at %s" % (VALUES, p)))
    return out


def load(schema_path, values_path):
    """-> (schema, values, error). A parse that yields no mapping is an error, not an empty pass."""
    try:
        with open(schema_path) as f:
            schema = json.load(f)
        with open(values_path) as f:
            values = yaml.safe_load(f)
    except (OSError, ValueError, yaml.YAMLError) as e:
        return None, None, "%s" % e
    if not isinstance(schema, dict) or not isinstance(values, dict) or not schema or not values:
        return None, None, "%s or %s did not parse to a non-empty mapping" % (schema_path, values_path)
    return schema, values, None


def run(schema_path, values_path):
    schema, values, err = load(schema_path, values_path)
    if err:
        print("::error::could not read an input (%s). The deprecated-key check did NOT judge this "
              "change -- that is not a pass and not a finding. Run from the repo root." % err)
        return 2
    bad = judge(schema, values)
    for b in bad:
        print("::error::" + b)
    if bad:
        return 1
    print("OK: none of %d deprecated key(s) (%s) is declared in %s or set in %s"
          % (len(DEPRECATED_KEYS), ", ".join(sorted(DEPRECATED_KEYS)), SCHEMA, VALUES))
    return 0


def self_test():
    import contextlib
    import io
    import tempfile
    dk = sorted(DEPRECATED_KEYS)[0]
    clean_schema = {"properties": {"selfservicePlatform": {"properties": {
        "llm-cost-sources": {"type": "string",
                             "description": "supersedes the deprecated %s" % dk}}}}}
    clean_values = {"selfservicePlatform": {"llm-cost-sources": "[]"}, "other": [1, {"a": 2}]}
    import copy
    ds = copy.deepcopy(clean_schema)
    ds["properties"]["selfservicePlatform"]["properties"][dk] = {"type": "array"}
    dv = copy.deepcopy(clean_values)
    dv["selfservicePlatform"][dk] = "x"
    dv_nested = {"a": [{"b": {dk: 1}}]}

    cases = []  # (name, passed, is_falsifier)

    def case(name, ok, falsifier=False):
        cases.append((name, bool(ok), falsifier))

    case("clean state: no findings", judge(clean_schema, clean_values) == [])
    case("description mentioning the key is not a declaration", judge(clean_schema, clean_values) == [])
    r = judge(ds, clean_values)
    case("FALSIFIER schema-declared key is refused", len(r) == 1, True)
    case("FALSIFIER refusal names the key", bool(r) and ("`%s`" % dk) in r[0], True)
    case("FALSIFIER refusal says deprecated", bool(r) and "deprecated" in r[0], True)
    case("FALSIFIER refusal says the render fails", bool(r) and "fails the selfservice chart's render" in r[0], True)
    case("FALSIFIER refusal names the replacement", bool(r) and "`%s`" % DEPRECATED_KEYS[dk] in r[0], True)
    r = judge(clean_schema, dv)
    case("FALSIFIER values-set key is refused", len(r) == 1 and ("`%s`" % dk) in r[0], True)
    case("FALSIFIER key nested in a list is found", len(judge(clean_schema, dv_nested)) == 1, True)
    case("FALSIFIER both places yield two findings", len(judge(ds, dv)) == 2, True)

    with tempfile.TemporaryDirectory() as d:
        sp, vp = os.path.join(d, "s.json"), os.path.join(d, "v.yaml")
        def write(s, v):
            with open(sp, "w") as f:
                json.dump(s, f)
            with open(vp, "w") as f:
                yaml.safe_dump(v, f)
        def quiet(*a):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run(*a)
            return rc, buf.getvalue()
        write(clean_schema, clean_values)
        case("end to end: clean exits 0", quiet(sp, vp)[0] == 0)
        write(ds, clean_values)
        rc, out = quiet(sp, vp)
        case("FALSIFIER end to end: declared exits 1 with ::error naming it", rc == 1 and "::error::" in out and dk in out, True)
        write(clean_schema, dv)
        case("FALSIFIER end to end: set exits 1", quiet(sp, vp)[0] == 1, True)
        rc, out = quiet(os.path.join(d, "missing.json"), vp)
        case("FALSIFIER unreadable schema exits 2 and says NOT judged", rc == 2 and "did NOT judge" in out, True)
        rc, out = quiet(sp, os.path.join(d, "missing.yaml"))
        case("FALSIFIER unreadable values exits 2", rc == 2, True)
        with open(sp, "w") as f:
            f.write("{not json")
        case("FALSIFIER unparseable schema exits 2 (not 0, not 1)", quiet(sp, vp)[0] == 2, True)
        with open(sp, "w") as f:
            f.write("{}")
        case("FALSIFIER empty schema exits 2, not a vacuous pass", quiet(sp, vp)[0] == 2, True)

    bad = [n for n, ok, _ in cases if not ok]
    for n, ok, _ in cases:
        print("  %-4s %s" % ("ok" if ok else "FAIL", n))
    print("self-test: %d case(s), %d falsifier(s), %d failure(s)"
          % (len(cases), sum(1 for c in cases if c[2]), len(bad)))
    return 1 if bad else 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-selfservice-deprecated-keys.py", allow_abbrev=False,
                                 description='selfservice-deprecated-keys gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _parse_args(sys.argv[1:])
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(run(SCHEMA, VALUES))
