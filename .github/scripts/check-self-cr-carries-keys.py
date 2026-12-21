#!/usr/bin/env python3
"""CI guard (installer#1187): every top-level property of chart/values.schema.json is either carried onto the
fresh-install Installer CR or listed below, with a reason, as deliberately not carried.

WHY. self-bootstrap.yaml builds the fresh-install CR with `pick .Values <names>`. In composition mode the
umbrella's .Values IS that CR's spec, so a top-level key missing from the pick is accepted by
`helm install -f values.yaml` and then silently dropped: the composition render sees the chart default, not
the user's value, and nothing warns. Eight such keys were found at once (installer#1187). A new top-level
key added to the schema without a decision here would repeat it.

WHAT IT CHECKS (all four fail the build):
  1. a schema top-level property that is neither carried nor excluded  -> undecided key
  2. an exclusion naming a property the schema no longer has          -> stale exclusion
  3. a name that is both carried and excluded                         -> contradictory decision
  4. a carried name the schema does not declare                       -> the pick names a ghost key
It also refuses to pass over nothing: zero parsed carried keys or zero schema properties is an error.

"Carried" = a name in the `pick .Values ...` of the CR spec, or set onto the spec with `set $spec "<name>"`
(components and bootstrap are carried the second way: from the pins file and as a constant).

Usage: check-self-cr-carries-keys.py [--self-test]
"""
import json
import re
import sys

SCHEMA = "chart/values.schema.json"
TEMPLATE = "chart/templates/self-bootstrap.yaml"

# Not carried onto the fresh-install CR, and why. Adding a key here is a decision; say what reads it.
EXCLUDED = {
    "componentValuesUnset": "read only by inst.componentValuesPatch, which builds the upgrade patch; the fresh-install CR has nothing to unset and no composition render reads it",
    "valuesOwnedFeatures": "read only while building the upgrade patch (self-bootstrap.yaml); a fresh install carries all of features, and no composition render reads it",
    "global": "subchart passthrough (core-provider); unused in composition mode",
    "core-provider": "subchart passthrough; unused in composition mode",
    "core-provider-crds": "subchart passthrough; unused in composition mode",
}


def carried_names(template_text):
    """Names the template puts on the CR spec: the pick list plus `set $spec "<name>"`."""
    names = set()
    m = re.search(r'\$spec\s*:=\s*pick\s+\.Values((?:\s+"[^"]+")+)', template_text)
    if m:
        names.update(re.findall(r'"([^"]+)"', m.group(1)))
    names.update(re.findall(r'set\s+\$spec\s+"([^"]+)"', template_text))
    return names


def evaluate(schema_props, carried, excluded):
    """Return a list of error strings; empty means the decision table is complete and current."""
    errs = []
    if not schema_props:
        errs.append("parsed ZERO top-level properties from %s: this check verified nothing" % SCHEMA)
    if not carried:
        errs.append("parsed ZERO carried keys from %s: the pick list was not found, so this check verified nothing" % TEMPLATE)
    for k in sorted(schema_props - carried - set(excluded)):
        errs.append("undecided top-level key %r: not carried onto the fresh-install CR by %s and not in EXCLUDED. "
                    "`helm install -f values.yaml` would accept it and silently drop it. Add it to the pick, "
                    "or to EXCLUDED with the reason no composition render needs it." % (k, TEMPLATE))
    for k in sorted(set(excluded) - schema_props):
        errs.append("stale exclusion %r: the schema has no such top-level property any more. Remove it from EXCLUDED." % k)
    for k in sorted(carried & set(excluded)):
        errs.append("contradiction %r: carried by %s AND listed in EXCLUDED. Keep one decision." % (k, TEMPLATE))
    for k in sorted(carried - schema_props):
        errs.append("carried key %r is not a top-level property of %s." % (k, SCHEMA))
    return errs


def self_test():
    props = {"a", "b", "c"}
    ok = evaluate(props, {"a", "b"}, {"c": "r"})
    assert ok == [], ok
    undecided = evaluate(props | {"d"}, {"a", "b"}, {"c": "r"})
    assert any("undecided top-level key 'd'" in e for e in undecided), undecided
    stale = evaluate(props, {"a", "b"}, {"c": "r", "gone": "r"})
    assert any("stale exclusion 'gone'" in e for e in stale), stale
    both = evaluate(props, {"a", "b", "c"}, {"c": "r"})
    assert any("contradiction 'c'" in e for e in both), both
    ghost = evaluate(props, {"a", "b", "zz"}, {"c": "r"})
    assert any("carried key 'zz'" in e for e in ghost), ghost
    assert evaluate(props, set(), {}), "an empty carried set must not pass"
    assert evaluate(set(), {"a"}, {}), "an empty schema must not pass"
    sample = 'x\n{{- $spec := pick .Values "a" "b" }}\n{{- $_ := set $spec "c" (include "x" .) }}\n'
    assert carried_names(sample) == {"a", "b", "c"}, carried_names(sample)
    assert carried_names("nothing here") == set()
    print("check-self-cr-carries-keys self-test: OK -- passes a complete table, and FAILS an undecided key, "
          "a stale exclusion, a contradiction, a ghost carried key, an empty carried set and an empty schema")


def main(argv):
    if argv == ["--self-test"]:
        self_test()
        return 0
    if argv:
        print("usage: check-self-cr-carries-keys.py [--self-test]  (unknown argument: %s)" % " ".join(argv),
              file=sys.stderr)
        return 2
    self_test()
    props = set(json.load(open(SCHEMA))["properties"])
    carried = carried_names(open(TEMPLATE).read())
    errs = evaluate(props, carried, EXCLUDED)
    if errs:
        for e in errs:
            print("::error::" + e)
        return 1
    print("check-self-cr-carries-keys: OK -- %d top-level schema properties: %d carried onto the fresh-install CR, "
          "%d excluded with a reason" % (len(props), len(props & carried), len(props & set(EXCLUDED))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
