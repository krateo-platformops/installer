#!/usr/bin/env python3
"""CI guard: componentValues.authn.serviceAccount's conditional, and the CEL-rule count it implies.

WHAT IT GUARDS. `if create is false then name is required (minLength 1)`, mirrored from authn's own
values.schema.json (#170). authn's chart has enforced it with a template `fail` since 0.53.0 and
declared it in its schema at 0.56.0. Without the mirror the installer ACCEPTS the bad combination
at the CR and it fails later at `helm upgrade` -- measured: the installer schema reported 0
violations for `{create: false}` while authn 0.56.0's own schema reported 1.

WHY IT NEEDS A GUARD AT ALL, rather than being self-evident in the diff. crdgen COMPILES this
if/then into an `x-kubernetes-validations` CEL rule. Measured by authn at plumbing v1.100.0 -- the
version core-provider 2.13.117 carries -- and at v1.104.0, identical output, 0 warnings:

    !(has(self.create) && has(self.create) && self.create == false)
      || (has(self.name) && has(self.name) && size(self.name) >= 1)

A CEL rule binds at ADMISSION. An existing object that violates a new rule is not flagged or
deleted -- it becomes silently UNUPDATABLE, and the failure surfaces on whatever next writes it,
usually a controller, far from the cause. That is why alert-provider 0.2.64 -> 0.2.65 looked
cosmetic to two instruments and was not: key sets 36 -> 36, description bytes 931 -> 931, CEL rules
15 -> 17.

So this file asserts BOTH halves:
  1. the conditional is present and behaves (six values, three of which must be refused);
  2. the installer schema compiles to exactly ONE such conditional, so a SECOND one cannot be added
     without this count changing and someone deciding to change it.

Assertion 2 is the one that earns the file. A guard on "the rule exists" passes just as happily
when a second, unreviewed admission constraint appears beside it.

WHAT THIS CANNOT DO. It never runs crdgen, so it cannot prove the emitted CEL text or its estimated
cost. Those were measured out of band: authn ran crdgen at both plumbing versions, and a server
dry-run against krateo-057 accepted the rule on its real path while a control placing the same rule
under two unbounded arrays was refused at factor 1.153434x. check-cel-cost-shape.py covers the cost
SHAPE in CI -- and is deliberately silent here, because it warns only for a keyword under an
unbounded collection and this one has no array above it. That silence and the apiserver's
acceptance are the same property measured two ways.
"""
import json
import pathlib
import sys

SCHEMA = pathlib.Path("chart/values.schema.json")
PATH = ("properties", "componentValues", "properties", "authn", "properties", "serviceAccount")

# Exactly the values authn measured against crdgen's emitted CEL rule, so the JSON-Schema
# semantics here and the admission semantics there are asserted to agree.
CASES = [
    ({"create": False}, False, "no name at all"),
    ({"create": False, "name": ""}, False, "empty name -- the minLength half, which plumbing <v1.95.0 dropped"),
    ({"create": False, "name": "x"}, True, "a name is given"),
    ({}, True, "CONTROL: nothing set, the 057 and demo state"),
    ({"create": True}, True, "CONTROL: create true needs no name"),
    ({"create": True, "name": ""}, True, "CONTROL: the rule must not fire when create is true"),
]
# componentValues.authn.edge: the conditional added with authn 0.81.0 (entry 6 above).
EDGE_CASES = [
    (None, True, "CONTROL: no authn.edge at all, every existing Installer object"),
    ({"clientAddress": {"enabled": False}}, True, "clientAddress off"),
    ({"clientAddress": {"enabled": True}, "networkPolicy": {"managedExternally": False, "from": [{"podSelector": {"matchLabels": {"a": "b"}}}]}}, True, "on, not managed externally, with from"),
    ({"clientAddress": {"enabled": True}, "networkPolicy": {"managedExternally": False}}, False, "on, not managed externally, without from"),
    ({"clientAddress": {"enabled": True}, "networkPolicy": {"managedExternally": False, "from": []}}, False, "on, not managed externally, empty from"),
    ({"clientAddress": {"enabled": True}, "networkPolicy": {"managedExternally": True}}, True, "on, managed externally: no from needed"),
    ({"clientAddress": {"enabled": True}}, True, "on, managedExternally unset: the condition needs the key present, the chart refuses later"),
]
EXPECTED_CONDITIONALS = 6  # Changing this is a DECISION. Each entry below is one admission rule.
#   1. componentValues.authn.serviceAccount
#        if create is false then name is required (minLength 1). Mirrored from authn's own schema
#        (#170); the chart has enforced it with a template `fail` since 0.53.0.
#   2. componentValues.agentgateway-policies.toolTokenExchange        ADDED 2026-11-28
#        if enabled is true then clientId, endpoint, caRef and clientAssertionSecret are required,
#        endpoint additionally requires service and namespace, and five fields carry minLength 1.
#        Mirrored from agentgateway-policies' OWN values.schema.json at commit 68545b1, the commit
#        0.4.3 will be tagged at -- not from a description. The four fields were previously marked
#        "Required when enabled" in PROSE only, and the owner's prior schema ACCEPTED
#        {"enabled": true} alone, a configuration that cannot work.
#        WHY IT IS SAFE TO ADD, which is what this constant exists to make someone check:
#          - no live CR carries the key. Measured 2026-11-28 09:2xZ: 1 Installer CR on krateo-057
#            and 1 on demo, ZERO with componentValues.agentgateway-policies.toolTokenExchange, so
#            zero would become unupdatable. The scanner was proved to flag violators first
#            (4 missing / 2 missing / 0 / 0 / 0 across five planted shapes).
#          - it is NOT under an unbounded collection: no array and no map sits above it on the path,
#            so the CEL cost reasoning that keeps check-cel-cost-shape silent for
#            authn.serviceAccount applies unchanged. That gate reports 0 errors with it present.
#          - `required` and `minLength` do different work on the two sides: Helm validates MERGED
#            values and the owner's values.yaml defaults several of these to "", so `required` alone
#            always passes there; this schema has no defaults, so `required` is what bites here.

#   3. componentValues.krateo-scheduled-export.sink                  ADDED 2026-12-09
#        if sink.externalSecret.enabled is true then endpoint, region and bucket are required
#        with minLength 1, and externalSecret additionally requires secretStoreRef and remoteRefs.
#        Mirrored from krateo-scheduled-export's OWN values.schema.json (saas#23, 80b2e7f) -- the
#        ExternalSecret sink cannot function without all five, and the previous installer schema
#        could not express ANY of them.
#        WHY IT IS SAFE TO ADD, measured rather than assumed:
#          - NO live CR can be carrying a violating value, and this does not depend on reaching
#            any cluster. On main, componentValues.krateo-scheduled-export.sink is a CLOSED node
#            (additionalProperties: false) declaring exactly ['prefix', 'secretName']. endpoint,
#            region, bucket and externalSecret were therefore PRUNED at write time on every
#            cluster, so no CR anywhere can hold them. Confirmed on krateo-demo directly
#            (2026-12-09 23:2xZ: 1 Installer CR, the krateo-scheduled-export node ABSENT
#            entirely). krateo-057 was unreachable at the time -- billing is disabled on project
#            operations-dev-krateo-io -- but the pruning argument covers it without a read.
#          - it is NOT under an unbounded collection: componentValues -> krateo-scheduled-export
#            -> sink is three object hops with no array and no map above it, so the CEL cost
#            reasoning that keeps check-cel-cost-shape silent for authn.serviceAccount applies
#            unchanged.
#          - the rule was exercised on BOTH sides before this constant moved, with the valid
#            shape BUILT FROM the schema's own required/type/enum rather than typed by hand (an
#            earlier hand-typed "complete" shape was itself malformed and read as a schema
#            defect): 8 cases, 0 failures -- the complete form accepted; enabled-true-alone,
#            refs-without-endpoint/region/bucket, endpoint/region/bucket-without-refs and an
#            EMPTY endpoint all refused; enabled:false, the secretName form, and the empty node
#            all accepted.

#   4. componentValues.backup-copy.jobs[].source.externalSecret      ADDED 2026-12-20
#   5. componentValues.backup-copy.jobs[].destination.externalSecret ADDED 2026-12-20
#        if externalSecret.enabled is true then storeRef (with a non-empty name),
#        accessKeyIdRemoteKey and secretAccessKeyRemoteKey are required, the latter two with
#        minLength 1. Mirrored from the backup-copy chart's OWN values.schema.json (0.2.157).
#        WHY IT IS SAFE TO ADD:
#          - the component is new and off by default (features.backupCopy), so no live CR can
#            carry componentValues.backup-copy: nothing becomes unupdatable.
#        WHAT IS DIFFERENT FROM 1-3, stated plainly: unlike them these two sit UNDER an
#        unbounded array (`jobs` has no maxItems), so the "no array above it" cost argument does
#        NOT apply. check-cel-cost-shape reports 0 errors (if/then is a warning-class keyword),
#        but the apiserver's cost estimate for these two rules under one unbounded array has not
#        been measured by a server-side dry-run of the generated CRD. Open item for the tag
#        notice.
#   6. componentValues.authn.edge                                      ADDED 2026-12-22
#        if clientAddress.enabled is true and networkPolicy.managedExternally is false then
#        networkPolicy.from is required (minItems 1). Mirrored from authn's OWN values.schema.json
#        (0.81.0): an empty `from` would admit everyone to the edge port.
#        WHY IT IS SAFE TO ADD: it cannot wedge an existing Installer object. authn.edge did not
#        exist before 0.81.0, so no object carries it, and without the key the condition does not
#        apply. The `if` requires BOTH clientAddress and networkPolicy.managedExternally to be
#        present, so enabled:true alone, with managedExternally unset, is accepted here (the chart
#        itself then refuses the render). It is NOT under an unbounded collection: componentValues ->
#        authn -> edge is object hops only. Behaviour is asserted by EDGE_CASES below.


def node_at(schema, path):
    n = schema
    for p in path:
        if not isinstance(n, dict) or p not in n:
            return None
        n = n[p]
    return n


SCALAR_TYPES = {"string", "integer", "number", "boolean"}


def count_conditionals(schema):
    """Every if/then pair in the schema -- each compiles to one CEL rule on the Installer CRD."""
    found = []

    def walk(n, p):
        if isinstance(n, dict):
            if "if" in n and "then" in n:
                found.append(".".join(x for x in p if x not in ("properties", "items")) or "<root>")
            for k, v in n.items():
                walk(v, p + [k])
        elif isinstance(n, list):
            for i, v in enumerate(n):
                walk(v, p + [str(i)])

    walk(schema, [])
    return sorted(found)


def count_cel_sources(schema):
    """EVERY construct crdgen compiles into x-kubernetes-validations, not just if/then.

    Counting if/then alone was this gate's blind spot: the claim "exactly one CEL rule on the
    Installer CRD" happened to be true, but a `dependentRequired` or a bounded non-scalar
    `uniqueItems` could be added and the if/then count would not move. A gate whose subject is
    narrower than the claim it implies passes while the claim becomes false.

    The four sources, from plumbing's crdgen at main (read by authn, not measured -- they had no
    build during marketing's hold, and the measurement is noted below):

        1. if/then/else                  emitIfThenElse, transpile_keywords.go:340
        2. dependentRequired             emitDependentRequired, transpile_keywords.go:141
        3. uniqueItems: true             transpile.go:815-831, and ONLY sometimes:
                                           scalar items        -> x-kubernetes-list-type: set (no CEL)
                                           non-scalar + maxItems -> CEL
                                           non-scalar, no maxItems -> emits NOTHING AT ALL
        4. author-written x-kubernetes-validations   passthroughExtensions, :111

    `enum` inside an array item is NOT a source: `items` is transpiled recursively
    (transpile.go:394-395) and copyEnum (:639) puts the values on the typed child node, so the
    apiserver enforces it natively with no CEL and no CEL cost. On an UNTYPED node an enum is
    dropped with a ConstraintDropped warning -- never turned into CEL. `not`, `const`, `pattern`
    and the numeric bounds are all native too.

    TO SETTLE THIS BY MEASUREMENT rather than by crdgen's source: generate the CRD and run
      yq '.. | select(has("x-kubernetes-validations")) | path'
    with the known if/then pair as the positive control -- it MUST appear, or the probe is wrong.

    Returns {source: [paths]}. Native-but-not-CEL constraints (enums, required, patterns, bounds)
    are deliberately NOT counted: they bind at admission too, but this function's subject is CEL.
    """
    out = {"if_then": [], "dependentRequired": [], "uniqueItems_cel": [], "passthrough": []}
    inert = []

    def label(p):
        return ".".join(x for x in p if x not in ("properties", "items")) or "<root>"

    def walk(n, p):
        if isinstance(n, dict):
            if "if" in n and "then" in n:
                out["if_then"].append(label(p))
            if "dependentRequired" in n:
                out["dependentRequired"].append(label(p))
            if "x-kubernetes-validations" in n:
                out["passthrough"].append(label(p))
            if n.get("uniqueItems") is True:
                it = n.get("items") or {}
                if it.get("type") in SCALAR_TYPES:
                    pass  # becomes x-kubernetes-list-type: set, enforced natively
                elif "maxItems" in n:
                    out["uniqueItems_cel"].append(label(p))
                else:
                    inert.append(label(p))
            for k, v in n.items():
                walk(v, p + [k])
        elif isinstance(n, list):
            for i, v in enumerate(n):
                walk(v, p + [str(i)])

    walk(schema, [])
    for k in out:
        out[k] = sorted(out[k])
    out["_inert_uniqueItems"] = sorted(inert)
    return out


# AUTHOR-WRITTEN x-kubernetes-validations (source 4 of count_cel_sources). Each is a DECISION, like
# EXPECTED_CONDITIONALS above: it binds at ADMISSION, and an existing CR that violates it becomes
# silently UNUPDATABLE. Anything not listed here is refused by main().
EXPECTED_PASSTHROUGH = [
    # componentValues.model-configs.models.<alias>.route.auth   ADDED 2026-12-05
    #   route.auth is EXACTLY ONE of (apiKeyPassthrough=true, no apiKeySecret/apiKeySecretKey) or
    #   (apiKeySecret AND apiKeySecretKey). Mirrored from model-configs' own schema (94140c6). It is
    #   author-written CEL and NOT a oneOf because crdgen v1.121.0 degrades a oneOf of divergent
    #   shapes to x-kubernetes-preserve-unknown-fields (StructureLoosened: the node stops being
    #   closed AND the XOR is lost). Measured against a real apiserver (GKE 1.36.4) before adding:
    #   all six XOR violations refused, the valid forms accepted. CHECKED that no live Installer CR
    #   sets `route` (krateo-057 and krateo-demo: 0 of 1 each; `route` was PRUNED before this, so it
    #   could not have been persisted), so this binds nothing that exists.
    "componentValues.model-configs.models.additionalProperties.route.auth",
    # features   agents require the agent gateway
    "features",
    # componentValues.keycloak.keycloak, .truststores, .update   ADDED 2026-12-26 (keycloak 0.19.0)
    #   The same refusals the keycloak chart makes when it renders, made when the object is written: a serving
    #   certificate with fewer than two instances needs http.certificate.allowSingleInstance; a truststore exactly
    #   one of configMap or secret, with unique names and sources; update.revision only with strategy Explicit.
    #   Each can only fire on a key that no object could hold before (http.certificate, truststores and update were
    #   not declared, so they were pruned). additionalOptions has NO rule here on purpose: it could be written
    #   before with any entry, and a rule would refuse the whole Installer object when it migrates. The keycloak
    #   chart refuses a bad entry itself.
    "componentValues.keycloak.keycloak",
    "componentValues.keycloak.keycloak.truststores",
    "componentValues.keycloak.keycloak.update",
]


def main() -> int:
    if not SCHEMA.is_file():
        print("::error::%s not found -- run from the repo root" % SCHEMA)
        return 1
    try:
        import jsonschema
    except ImportError:
        print("::error::the `jsonschema` package is required (pip install jsonschema). This guard "
              "cannot validate without it, and skipping would make 'no violations' meaningless.")
        return 1

    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    sa = node_at(schema, PATH)
    if sa is None:
        print("::error::componentValues.authn.serviceAccount is missing from the schema")
        return 1

    bad = 0

    # --- 1. the conditional is declared, with the shape authn specified
    if "if" not in sa or "then" not in sa:
        print("::error::componentValues.authn.serviceAccount has no if/then. authn's chart refuses "
              "{create: false} with no name since 0.53.0; without the mirror the installer accepts "
              "it at the CR and it fails later at helm upgrade.")
        return 1
    want_if = {"properties": {"create": {"const": False}}, "required": ["create"]}
    if sa["if"] != want_if:
        print("::error::the `if` clause changed. Expected %s, found %s. It mirrors authn's own "
              "values.schema.json (#170); change it there first."
              % (json.dumps(want_if, sort_keys=True), json.dumps(sa["if"], sort_keys=True)))
        bad += 1
    then = sa["then"]
    if then.get("required") != ["name"] or (then.get("properties") or {}).get("name", {}).get("minLength") != 1:
        print("::error::the `then` clause must require `name` with minLength 1. Found required=%r, "
              "name=%s. The minLength half is what plumbing <v1.95.0 silently dropped, so an empty "
              "name would be accepted without it."
              % (then.get("required"), json.dumps((then.get("properties") or {}).get("name"))))
        bad += 1

    # --- 2. it BEHAVES, on exactly the values authn measured against the emitted CEL rule
    v = jsonschema.Draft202012Validator(schema)
    for value, want_ok, label in CASES:
        errs = list(v.iter_errors({"componentValues": {"authn": {"serviceAccount": value}}}))
        got_ok = not errs
        ok = got_ok == want_ok
        bad += 0 if ok else 1
        print("  %-4s %-34s %s  (%s)%s"
              % ("ok" if ok else "FAIL", json.dumps(value),
                 "accepted" if got_ok else "refused", label,
                 "" if ok else "  <-- expected %s" % ("accepted" if want_ok else "refused")))

    # --- 2b. authn.edge: the conditional added with 0.81.0 behaves on every shape
    for value, want_ok, label in EDGE_CASES:
        inst = {"componentValues": {"authn": ({} if value is None else {"edge": value})}}
        errs = list(v.iter_errors(inst))
        got_ok = not errs
        ok = got_ok == want_ok
        bad += 0 if ok else 1
        print("  %-4s edge %-60s %s  (%s)%s"
              % ("ok" if ok else "FAIL", json.dumps(value)[:60],
                 "accepted" if got_ok else "refused", label,
                 "" if ok else "  <-- expected %s" % ("accepted" if want_ok else "refused")))

    # --- 3. the CEL-rule count. A SECOND conditional means a second admission constraint.
    conds = count_conditionals(schema)
    print("  if/then pairs in the schema: %d -> %s" % (len(conds), conds))

    # --- 3b. EVERY other construct that compiles to CEL, because counting if/then alone would
    # let a dependentRequired or a bounded non-scalar uniqueItems add an admission constraint
    # without moving the number this gate asserts on.
    src = count_cel_sources(schema)
    unexpected_pt = sorted(set(src["passthrough"]) - set(EXPECTED_PASSTHROUGH))
    missing_pt = sorted(set(EXPECTED_PASSTHROUGH) - set(src["passthrough"]))
    if missing_pt:
        print("::error::EXPECTED_PASSTHROUGH names x-kubernetes-validations site(s) the schema no "
              "longer carries: %s. A declared admission rule that vanished is a constraint nobody "
              "chose to drop." % missing_pt)
        bad += 1
    extra = {k: v for k, v in src.items()
             if k not in ("if_then", "passthrough", "_inert_uniqueItems") and v}
    if unexpected_pt:
        extra["passthrough"] = unexpected_pt
    total = sum(len(v) for k, v in src.items() if k != "_inert_uniqueItems")
    print("  CEL-emitting constructs: if_then=%d dependentRequired=%d uniqueItems_cel=%d "
          "passthrough=%d  -> %d CEL rule(s) expected on the CRD"
          % (len(src["if_then"]), len(src["dependentRequired"]),
             len(src["uniqueItems_cel"]), len(src["passthrough"]), total))
    if extra:
        print("::error::%d CEL rule(s) come from a construct other than the counted if/then pair: "
              "%s. Each binds at ADMISSION exactly as an if/then does -- an existing CR that "
              "violates a new one becomes silently UNUPDATABLE. If intended, say so here "
              "deliberately and check no live CR violates it first."
              % (sum(len(v) for v in extra.values()), extra))
        bad += 1
    if src["_inert_uniqueItems"]:
        print("::error::%d `uniqueItems: true` site(s) have NON-SCALAR items and no `maxItems`, so "
              "crdgen emits NOTHING for them and the uniqueness is NOT enforced anywhere: %s. "
              "Add maxItems (which makes it a CEL rule) or drop the uniqueItems, but do not leave "
              "a declared constraint that silently does nothing."
              % (len(src["_inert_uniqueItems"]), src["_inert_uniqueItems"]))
        bad += 1
    if len(conds) != EXPECTED_CONDITIONALS:
        print("::error::expected exactly %d if/then pair(s), found %d: %s. Each compiles to one "
              "x-kubernetes-validations CEL rule on the Installer CRD, and a CEL rule binds at "
              "ADMISSION -- an existing CR that violates a new one becomes silently UNUPDATABLE. "
              "If this addition is intended, raise EXPECTED_CONDITIONALS deliberately, name the "
              "rule in the tag's notice, and check no live CR violates it first."
              % (EXPECTED_CONDITIONALS, len(conds), conds))
        bad += 1

    if bad:
        return 1
    print("check-authn-sa-conditional: OK -- the conditional is declared, behaves on %d value(s), "
          "and the schema carries exactly %d if/then pair(s)" % (len(CASES), len(conds)))
    return 0


def self_test() -> int:
    """Mutate the schema in memory and require each mutation to be caught."""
    import copy
    try:
        import jsonschema
    except ImportError:
        print("  jsonschema missing -- cannot self-test")
        return 1
    base = json.loads(SCHEMA.read_text(encoding="utf-8"))
    bad = 0

    def behaves(schema):
        v = jsonschema.Draft202012Validator(schema)
        for value, want_ok, _ in CASES:
            errs = list(v.iter_errors({"componentValues": {"authn": {"serviceAccount": value}}}))
            if (not errs) != want_ok:
                return False
        return True

    # the real schema must pass both halves
    ok = behaves(base) and len(count_conditionals(base)) == EXPECTED_CONDITIONALS
    bad += 0 if ok else 1
    print("  %-4s the REAL schema passes" % ("ok" if ok else "FAIL"))

    # removing the conditional must be caught by the behaviour half
    m = copy.deepcopy(base)
    sa = node_at(m, PATH)
    sa.pop("if"), sa.pop("then")
    ok = not behaves(m)
    bad += 0 if ok else 1
    print("  %-4s removing the if/then is caught" % ("ok" if ok else "FAIL"))

    # dropping ONLY the minLength must be caught -- this is plumbing <v1.95.0's silent drop
    m = copy.deepcopy(base)
    node_at(m, PATH)["then"]["properties"]["name"].pop("minLength")
    ok = not behaves(m)
    bad += 0 if ok else 1
    print("  %-4s dropping only `minLength` is caught (the pre-v1.95.0 drop)" % ("ok" if ok else "FAIL"))

    # a SECOND conditional elsewhere must change the count
    m = copy.deepcopy(base)
    other = node_at(m, ("properties", "componentValues", "properties", "frontend",
                        "properties", "serviceAccount"))
    other["if"] = {"properties": {"create": {"const": False}}, "required": ["create"]}
    other["then"] = {"required": ["name"]}
    n = len(count_conditionals(m))
    ok = n == EXPECTED_CONDITIONALS + 1
    bad += 0 if ok else 1
    print("  %-4s a second if/then raises the count to %d" % ("ok" if ok else "FAIL", n))

    # and the count must NOT be satisfied by an `if` with no `then`, which emits nothing
    m = copy.deepcopy(base)
    node_at(m, ("properties", "componentValues", "properties", "frontend",
                "properties", "serviceAccount"))["if"] = {"required": ["create"]}
    ok = len(count_conditionals(m)) == EXPECTED_CONDITIONALS
    bad += 0 if ok else 1
    print("  %-4s a bare `if` with no `then` does NOT count" % ("ok" if ok else "FAIL"))

    print("self-test: 5 case(s), %d failure(s)" % bad)
    return 1 if bad else 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-authn-sa-conditional.py", allow_abbrev=False,
                                 description='authn service-account conditional gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _args = _parse_args(sys.argv[1:])
    sys.exit(self_test() if _args.self_test else main())
