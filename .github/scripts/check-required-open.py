#!/usr/bin/env python3
"""CI guard: schema paths that MUST STAY OPEN are still open.

THE INVERSE OF check-no-unknowns, and it exists because that gate cannot express this. That one
asks "is any node open WITHOUT permission?" -- a ceiling. This one asks "is a node that must be
open still open?" -- a floor. A ceiling alone cannot catch the regression that matters here,
because CLOSING a node always passes a gate that only looks for holes.

WHY A FLOOR IS NEEDED AT ALL. `core-provider` reaches the installer by two different paths with
two different enforcement regimes, one logical field:

  HOST  installer: `core-provider.*` is a Chart.yaml DEPENDENCY key. It goes straight to the
        subchart and NEVER passes the generated Installer CRD, so it works whether or not this
        schema declares it. chart/values.yaml has set chartInspector.resources.requests.cpu this
        way since 0.3.784 and no schema entry was involved.
  CHILD cluster: the selfservice blueprint writes a child Installer CR, and that CR IS validated
        by the Installer CRD, which crdgen compiles FROM THIS FILE. There, an undeclared key is
        PRUNED SILENTLY: the value disappears, the component chart's own default takes effect, and
        the write reports success. Nothing fails, nothing logs, and the symptom surfaces later as
        a child pod that cannot schedule.

So the host working is NOT evidence that the child works, and a reviewer reading chart/values.yaml
sees a value that demonstrably functions. That asymmetry is what this gate pins down.

WHY NOT LEAVE IT TO check-no-unknowns. Measured 2026-12-11: an open OBJECT named `resources`
passes that gate because `resources` appears in K8S_NATIVE_ARRAYS -- a list of ARRAY names, used
in a membership test that does not check whether the node is an array. So these two paths are
currently permitted by a NAME COLLISION rather than by a decision. They pass, but nobody chose it.
This gate makes the choice explicit, and it fails if a later edit types the subtree closed.

WHAT "OPEN" MEANS, matching crdgen's behaviour and check-no-unknowns' own definition:
  additionalProperties: true, OR an object with neither `properties` nor `additionalProperties`
  (open by JSON Schema default). crdgen emits x-kubernetes-preserve-unknown-fields for both.
A node carrying `description`/`title`/`type` only is still open: those are annotations, not
constraints.

FAIL-CLOSED. A path ABSENT from the schema is a failure, not a skip -- "the key is gone" is the
exact regression this guards, and absence must never read as success. A path that is present but
CLOSED is a failure. A malformed schema is a failure.

NOT ASSERTED HERE: that the generated CRD actually carries x-kubernetes-preserve-unknown-fields.
This gate reads the INPUT to crdgen, not its output. The live CRD is the only authority on that,
and it is checked post-roll against the cluster, not in CI.
"""
import json
import pathlib
import sys

SCHEMA = pathlib.Path("chart/values.schema.json")

# Paths that MUST remain open, with the reason openness is REQUIRED (not merely tolerated).
REQUIRED_OPEN: dict[str, str] = {
    "/properties/core-provider/properties/resources":
        "core-provider CONTROLLER resources. Must be open so a CHILD Installer CR can carry a "
        "resources block through the Installer CRD without pruning. Typing it would also mean "
        "mirroring k8s ResourceRequirements and re-mirroring it on every upgrade that adds a "
        "field; the pinned chart declares it as a bare object for the same reason.",
    "/properties/core-provider/properties/chartInspector/properties/resources":
        "core-provider CHART-INSPECTOR resources, same requirement. This is the one a child needs "
        "most: chartInspector is the component whose CPU request blocked tenant scheduling, and a "
        "child that cannot set it inherits the chart default.",
}


def node_at(schema, pointer: str):
    """Walk a /properties/<k> | /items pointer. Returns None if any segment is missing."""
    cur = schema
    for seg in [s for s in pointer.split("/") if s]:
        if seg == "properties":
            continue
        if seg == "items":
            cur = cur.get("items") if isinstance(cur, dict) else None
        else:
            cur = (cur.get("properties") or {}).get(seg) if isinstance(cur, dict) else None
        if cur is None:
            return None
    return cur


def is_open(node) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get("additionalProperties") is True:
        return True
    return not node.get("properties") and "additionalProperties" not in node


def evaluate(schema, required: dict) -> list:
    """Returns a list of (path, problem). Empty means every required path is open."""
    problems = []
    for path in sorted(required):
        node = node_at(schema, path)
        if node is None:
            problems.append((path, "ABSENT from the schema — a child CR carrying it would be pruned silently"))
        elif not is_open(node):
            keys = sorted(node) if isinstance(node, dict) else type(node).__name__
            problems.append((path, f"present but CLOSED (keys: {keys}) — crdgen will prune unknown children"))
    return problems


def self_test() -> int:
    """Each case names what it would catch. A gate whose own failure modes are untested is decoration."""
    cases = []

    # --- the three accept shapes, all of which crdgen treats as open ---
    cases.append(("bare object is open", {"properties": {"a": {"type": "object"}}},
                  {"/properties/a": "r"}, 0))
    cases.append(("object with description/title only is still open",
                  {"properties": {"a": {"type": "object", "description": "d", "title": "t"}}},
                  {"/properties/a": "r"}, 0))
    cases.append(("additionalProperties: true is open",
                  {"properties": {"a": {"type": "object", "additionalProperties": True}}},
                  {"/properties/a": "r"}, 0))

    # --- the two failures this gate exists for ---
    cases.append(("CLOSED by properties fails",
                  {"properties": {"a": {"type": "object", "properties": {"x": {"type": "string"}}}}},
                  {"/properties/a": "r"}, 1))
    cases.append(("CLOSED by additionalProperties:false fails",
                  {"properties": {"a": {"type": "object", "additionalProperties": False}}},
                  {"/properties/a": "r"}, 1))
    cases.append(("ABSENT path fails (absence must not read as success)",
                  {"properties": {}}, {"/properties/a": "r"}, 1))

    # --- nesting, because the real paths are three levels deep ---
    cases.append(("nested open path passes",
                  {"properties": {"a": {"type": "object",
                                        "properties": {"b": {"type": "object"}}}}},
                  {"/properties/a/properties/b": "r"}, 0))
    cases.append(("nested CLOSED path fails",
                  {"properties": {"a": {"type": "object", "properties": {
                      "b": {"type": "object", "additionalProperties": False}}}}},
                  {"/properties/a/properties/b": "r"}, 1))
    cases.append(("missing INTERMEDIATE segment fails, not crashes",
                  {"properties": {"a": {"type": "object"}}},
                  {"/properties/a/properties/b": "r"}, 1))

    # --- a non-dict node must not be reported as open ---
    cases.append(("a non-dict node is not open", {"properties": {"a": True}},
                  {"/properties/a": "r"}, 1))

    failed = 0
    for name, schema, req, want_problems in cases:
        got = evaluate(schema, req)
        ok = (1 if got else 0) == want_problems
        if not ok:
            failed += 1
            print(f"  SELF-TEST FAIL: {name}: wanted {'problems' if want_problems else 'clean'}, got {got}")
        else:
            print(f"  ok: {name}")

    # The real file must satisfy the real list -- the self-test's last case is the live one.
    try:
        real = json.loads(SCHEMA.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  SELF-TEST FAIL: could not read {SCHEMA}: {e}")
        return 1
    live = evaluate(real, REQUIRED_OPEN)
    if live:
        failed += 1
        print(f"  SELF-TEST FAIL: the real schema does not satisfy REQUIRED_OPEN: {live}")
    else:
        print(f"  ok: the real schema satisfies all {len(REQUIRED_OPEN)} REQUIRED_OPEN path(s)")

    print(f"check-required-open --self-test: {len(cases) + 1} case(s), {failed} failure(s)")
    return 1 if failed else 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    if not REQUIRED_OPEN:
        print("::error::check-required-open: REQUIRED_OPEN is empty — this gate would pass vacuously")
        return 2
    try:
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"::error::{SCHEMA} not found (run from the installer repo root)")
        return 3
    except json.JSONDecodeError as e:
        print(f"::error::{SCHEMA} is not valid JSON: {e}")
        return 3

    problems = evaluate(schema, REQUIRED_OPEN)
    if problems:
        print("::error::check-required-open: path(s) that MUST stay open are not open. A CHILD "
              "Installer CR setting them would be PRUNED SILENTLY — the value vanishes, the "
              "component chart's default wins, and the write still reports success:")
        for path, why in problems:
            print(f"  {path}: {why}")
            print(f"      required because: {REQUIRED_OPEN[path]}")
        return 1
    print(f"check-required-open: OK — all {len(REQUIRED_OPEN)} required-open path(s) are open "
          f"(bare object, or additionalProperties:true); crdgen emits "
          f"x-kubernetes-preserve-unknown-fields for each")
    return 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-required-open.py", allow_abbrev=False,
                                 description='required-open gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _parse_args(sys.argv[1:])
    sys.exit(main())
