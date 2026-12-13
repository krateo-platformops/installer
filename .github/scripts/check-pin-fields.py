#!/usr/bin/env python3
"""CI guard: every field used in component-pins.yaml must exist in values.schema.json's
`properties.components.items.properties`.

That schema is `additionalProperties: false` and feeds core-provider's crdgen verbatim, becoming the
Installer CRD's structural schema. self-bootstrap.yaml applies the FULLY RENDERED pin list as
spec.components[] on that CRD, so a pin field the schema does not declare is rejected by the
apiserver's strict decoding:

    unknown field "spec.components[5].internalUrls"

and installer-self-instance CrashLoopBackOffs on a clean install. The chart still renders, lints and
publishes cleanly, so nothing catches it before someone installs the release (internalUrls shipped
unschema'd in 0.3.59 and stayed broken through 0.3.70).
"""
import sys, json, yaml

def meaningless_combos(entries):
    """Entries that set `ensureNamespaces` AND `registerOnly: true`. A registerOnly component installs
    nothing from the umbrella (its chart runs only when a user instantiates it, in a namespace the
    USER picks), so the pin cannot know which namespace it needs and the umbrella emits nothing for
    it: the key would be accepted and silently do nothing. The Installer CRD cannot express this
    conditional (`if/then` is dropped by the CRD, `anyOf` is enforced), so it is refused here, in CI.
    Pure, so the self-test below can hand it constructed entries."""
    return [c.get("name") for c in entries
            if isinstance(c, dict) and c.get("ensureNamespaces") and c.get("registerOnly") is True]


# SELF-TEST, run on every invocation (this script has no separate self-test step in CI): the rule must
# FIRE on the planted combination and stay quiet on either key alone, or it is not a gate.
_planted = [{"name": "both", "registerOnly": True, "ensureNamespaces": ["x"]},
            {"name": "only-ensure", "ensureNamespaces": ["x"]},
            {"name": "only-registeronly", "registerOnly": True},
            {"name": "ensure-and-registeronly-false", "registerOnly": False, "ensureNamespaces": ["x"]}]
if meaningless_combos(_planted) != ["both"]:
    print("::error::check-pin-fields self-test FAILED: the ensureNamespaces+registerOnly rule did not "
          "flag exactly the planted combination (got %r). The rule is broken, so a pass here proves "
          "nothing." % (meaningless_combos(_planted),))
    sys.exit(1)

schema = json.load(open("chart/values.schema.json"))
item = schema["properties"]["components"]["items"]
declared = set(item["properties"])
pins = yaml.safe_load(open("chart/files/component-pins.yaml"))["components"]

# THE INSTRUMENT MUST HAVE FOUND SOMETHING. With an empty, renamed or unparseable pins file this
# script used to print "OK -- all 0 pins ..." and exit 0: a pass over nothing, which is the same
# defect as a join that emitted zero rows and printed `ok`. The message was even honest about the
# zero and still succeeded, which is why nobody would notice. A floor of >0 is enough -- a
# hardcoded count would need editing on every pin addition and would rot into a lie.
if not pins:
    print("::error::%s: parsed ZERO components from chart/files/component-pins.yaml. The file was "
          "read but yielded no pins, so this check verified nothing. That is not a pass." % 'check-pin-fields')
    sys.exit(1)


if item.get("additionalProperties") is not False:
    print("::error::components[].items is no longer additionalProperties:false — this guard assumes it")
    sys.exit(1)

bad = [(i, c.get("name"), k) for i, c in enumerate(pins) for k in c if k not in declared]
if bad:
    print("::error::pin field(s) missing from values.schema.json components[].items.properties — "
          "the apiserver will reject the self-instance CR with 'unknown field':")
    for i, name, k in bad:
        print(f"  spec.components[{i}].{k}  ({name})")
    sys.exit(1)
combos = meaningless_combos(pins)
if combos:
    print("::error::`ensureNamespaces` together with `registerOnly: true` is meaningless and would be a "
          "silent no-op (a registerOnly component installs nothing, and the namespace its users need is "
          "chosen at instantiation, not by the pin): %s" % ", ".join(map(str, combos)))
    sys.exit(1)
print(f"pin-fields: OK — all {len(pins)} pins use only schema-declared fields")
