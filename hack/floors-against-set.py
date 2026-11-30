#!/usr/bin/env python3
"""Check a PROPOSED component-version set against its `krateo.io/requires-*` floors, post-roll.

OPERATOR TOOL, NOT A PR GATE. It is deliberately not wired into any workflow.

THE GAP. check-chart-requires-floors.py judges a PR's own change set against the pins file in that
same PR. That is correct for a PR and silent about a CLUSTER: a values-only roll (an edit to the
Installer CR's `spec.components`) moves component versions without touching any pins file, so it
bypasses that gate. Measured on demo: live frontend-crd 1.8.97 against portal line 1.8.240, whose
charts declare eleven floors on frontend-crd (portal >= 1.8.134, blueprints-page >= 1.8.125,
incidents-page >= 1.8.123, marketplace-page >= 1.8.122, seven pages >= 1.8.117), ALL violated by
1.8.97. They were satisfied only because the roll moved frontend-crd in the same hand-built patch.
A partial roll -- pages without frontend-crd -- is the silent-prune shape: the Layout CRD would
lack `headerContext` and portal's field would be pruned with no error.

WHAT THIS DOES. For every chart in the PROPOSED set, pulled at its proposed version, read every
`krateo.io/requires-<component>` annotation and evaluate it against the POST-ROLL version of the
named component: the proposed version if it is in the proposed set, else its current version.

REUSE, NOT REIMPLEMENTATION. The annotation reader (chart_annotations), the annotation matcher
(ANNOT_RE), the constraint comparison (satisfies -> cmp_version -> parse_version), the per-chart
evaluation and its fail-closed branches (evaluate) and the chart reference (chart_ref) are IMPORTED
from check-chart-requires-floors.py. Nothing in the comparison is re-derived here, so this check
cannot drift from the gate it extends.

FAILS CLOSED, as that gate does: an unpullable chart, an annotation naming a component in neither
set, an unparseable constraint -> refusal. "I could not check" never reads as "fine".

Usage:
    check-floors-against-set.py --proposed FILE --current FILE
    check-floors-against-set.py --self-test

FILE is YAML or JSON in any of these shapes (a `kubectl get installer ... -o jsonpath=
'{.spec.components}'` dump works directly):
    {component: version, ...}                       map of name -> version
    [{name: x, version: 1.2.3, repo?, chart?}, ...] the Installer CR spec.components array
    {spec: {components: [...]}} or {components: [...]}   a whole CR or pins-file document
A component with no repo/chart in the file takes them from chart/files/component-pins.yaml and
chart/Chart.yaml (the same universe the existing gate reads); otherwise the default registry.

Exit: 0 accepted, 1 refused, 2 unreadable input.
"""
import importlib.util
import io
import json
import os
import sys

import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
# This tool lives in hack/ (operator tools) but imports the GATE from .github/scripts/
# (CI gates). gate-trigger-paths refuses a script in .github/scripts/ that no workflow
# runs -- "a gate nothing runs is not a gate" -- and this is an operator tool for a
# values-only roll, not a PR gate. So it sits here and reaches across by repo root.
_GATES = os.path.join(os.path.dirname(_HERE), ".github", "scripts")
_spec = importlib.util.spec_from_file_location(
    "check_chart_requires_floors", os.path.join(_GATES, "check-chart-requires-floors.py"))
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)  # main() is guarded by __name__, so importing runs nothing

# Imported, not reimplemented: gate.evaluate, gate.chart_annotations, gate.ANNOT_RE, gate.satisfies,
# gate.chart_ref, gate.load_universe, gate.DEFAULT_REPO.


def parse_set(doc, label):
    """{name: {"name", "version", optional "repo"/"chart"}} from any accepted shape. ValueError on junk."""
    if isinstance(doc, dict) and "spec" in doc and isinstance(doc["spec"], dict):
        doc = doc["spec"].get("components")
    elif isinstance(doc, dict) and isinstance(doc.get("components"), list):
        doc = doc["components"]
    out = {}
    if isinstance(doc, list):
        for e in doc:
            if not isinstance(e, dict) or not e.get("name") or not e.get("version"):
                raise ValueError("%s: component entry without name/version: %r" % (label, e))
            ent = {"name": e["name"], "version": str(e["version"])}
            for k in ("repo", "chart"):
                if e.get(k):
                    ent[k] = e[k]
            out[e["name"]] = ent
    elif isinstance(doc, dict) and doc:
        for n, v in doc.items():
            if isinstance(v, dict):
                v = v.get("version")
            if v is None or isinstance(v, (dict, list)):
                raise ValueError("%s: component %r has no scalar version" % (label, n))
            out[n] = {"name": n, "version": str(v)}
    else:
        raise ValueError("%s: no components found (empty or unrecognised shape)" % label)
    return out


def load_set(path, label):
    with io.open(path, encoding="utf-8") as f:
        return parse_set(yaml.safe_load(f), label)  # YAML is a superset of JSON


def post_roll(proposed, current, universe=None):
    """The set that would be live after the roll: current, overlaid by proposed. Repo/chart for a
    component absent from its own entry come from `universe` (the repo's pins + Chart.yaml deps)."""
    universe = universe or {}
    merged = {}
    for src in (current, proposed):
        for n, e in src.items():
            ent = dict(e)
            u = universe.get(n, {})
            for k in ("repo", "chart"):
                if k not in ent and n in merged and merged[n].get(k):
                    ent[k] = merged[n][k]  # proposed entry omits it: keep the current entry's
                elif k not in ent and u.get(k):
                    ent[k] = u[k]
            merged[n] = ent
    return merged


def check(proposed, current, fetch=None, universe=None):
    """(lines, failures, n_annotations). Evaluation is gate.evaluate over the post-roll set."""
    fetch = fetch or gate.chart_annotations
    seen = {"n": 0}

    def counting_fetch(pin):
        annots, err = fetch(pin)
        if annots is not None:
            seen["n"] += sum(1 for k in annots if gate.ANNOT_RE.match(k))
        return annots, err

    pins = post_roll(proposed, current, universe)
    lines, failures = gate.evaluate(pins, set(proposed), fetch=counting_fetch)
    return lines, failures, seen["n"]


def run(proposed, current, fetch=None, universe=None, out=print):
    lines, failures, n = check(proposed, current, fetch, universe)
    out("  proposed: %d component(s); current: %d component(s); post-roll: %d"
        % (len(proposed), len(current), len(post_roll(proposed, current))))
    for ln in lines:
        out(ln)
    if failures:
        for f in failures:
            out("::error::check-floors-against-set: REFUSED: %s" % f)
        out("check-floors-against-set: REFUSED -- %d violation(s) across %d annotation(s) examined "
            "on %d proposed chart(s)" % (len(failures), n, len(proposed)))
        return 1, failures, n
    out("check-floors-against-set: OK -- no violations; %d krateo.io/requires-* annotation(s) "
        "examined on %d proposed chart(s)" % (n, len(proposed)))
    return 0, failures, n


# ---------------------------------------------------------------------------------------------
def self_test():
    cases = {"n": 0, "f": 0, "bad": 0}

    def ok(label, cond, falsifier=False):
        cases["n"] += 1
        cases["f"] += 1 if falsifier else 0
        cases["bad"] += 0 if cond else 1
        print("%s  %s%s" % ("ok  " if cond else "FAIL", "[falsifier] " if falsifier else "", label))

    def V(**kw):
        return {n.replace("_", "-"): {"name": n.replace("_", "-"), "version": v} for n, v in kw.items()}

    def mk(annots):
        def fetch(pin):
            a = annots.get(pin["name"], {})
            return (None, "injected pull failure") if a is None else (a, None)
        return fetch

    quiet = lambda *_a: None
    # 1. violated floor -> refused, message names chart, floor, effective version
    prop, cur = V(page="1.0.0", crd="1.8.50"), V(crd="1.8.50")
    fa = {"page": {"krateo.io/requires-crd": ">= 1.8.71"}}
    rc, fails, n = run(prop, cur, mk(fa), out=quiet)
    blob = "\n".join(fails)
    ok("1 violated floor REFUSED, naming chart, floor and effective version",
       rc == 1 and all(s in blob for s in ("page 1.0.0", "requires crd >= 1.8.71", "pinned at 1.8.50")) and n == 1)
    # 2. same, floor target raised too -> accepted
    rc, fails, n = run(V(page="1.0.0", crd="1.8.80"), cur, mk(fa), out=quiet)
    ok("2 same set with the target raised ACCEPTED (a refuse-everything gate fails here)",
       rc == 0 and n == 1, falsifier=True)
    # 3. floor satisfied by CURRENT only
    rc, fails, n = run(V(page="1.0.0"), V(crd="1.8.90"), mk(fa), out=quiet)
    ok("3 floor satisfied by the CURRENT set (target not proposed) ACCEPTED", rc == 0 and n == 1)
    rc, fails, n = run(V(page="1.0.0"), V(crd="1.8.50"), mk(fa), out=quiet)
    ok("3b same shape, current set too low -> REFUSED (current really is consulted)",
       rc == 1 and "1.8.50" in "\n".join(fails), falsifier=True)
    # 4. component in neither set
    rc, fails, n = run(V(page="1.0.0"), V(other="1.0.0"), mk(fa), out=quiet)
    ok("4 floor naming a component in NEITHER set REFUSED, fail-closed",
       rc == 1 and "IS NOT PINNED" in "\n".join(fails), falsifier=True)
    # 5. the demo fixture: 11 floors, live frontend-crd 1.8.97
    floors = {"portal": ">= 1.8.134", "blueprints-page": ">= 1.8.125", "incidents-page": ">= 1.8.123",
              "marketplace-page": ">= 1.8.122"}
    for i in range(1, 8):  # the seven remaining pages; real names not given, placeholders here
        floors["fixture-page-%d" % i] = ">= 1.8.117"
    fa5 = {n: {"krateo.io/requires-frontend-crd": c} for n, c in floors.items()}
    prop5 = {n: {"name": n, "version": "1.8.240"} for n in floors}
    cur5 = V(frontend_crd="1.8.97")
    msgs = []
    rc, fails, n = run(prop5, cur5, mk(fa5), out=msgs.append)
    blob = "\n".join(fails)
    ok("5a demo: portal line 1.8.240 without frontend-crd REFUSED, 11 floors named",
       rc == 1 and len(fails) == 11 and n == 11 and all(x in blob for x in floors) and "1.8.97" in blob)
    print("      verbatim, first refusal: %s" % [m for m in msgs if m.startswith("::error::")][0])
    print("      verbatim, summary:       %s" % msgs[-1])
    rc, fails, n = run(dict(prop5, **V(frontend_crd="1.8.134")), cur5, mk(fa5), out=quiet)
    ok("5b demo: with frontend-crd 1.8.134 ACCEPTED", rc == 0 and n == 11, falsifier=True)
    # 6. unpullable chart
    rc, fails, n = run(V(page="1.0.0", crd="1.8.80"), cur, mk({"page": None}), out=quiet)
    ok("6 unpullable chart REFUSED, naming it", rc == 1 and "page 1.0.0" in "\n".join(fails)
       and "COULD NOT READ" in "\n".join(fails), falsifier=True)
    # denominator and loader
    msgs = []
    run(V(page="1.0.0"), V(crd="9.0.0"), mk(fa), out=msgs.append)
    ok("7 a clean verdict carries the annotation count", "1 krateo.io/requires-* annotation(s)" in msgs[-1])
    cr = [{"name": "a", "version": "1.0.0", "repo": "oci://x/y"}, {"name": "b", "version": "2.0.0"}]
    ok("8 CR spec.components array, bare map, whole CR and JSON text all load identically",
       parse_set(cr, "t") == parse_set({"spec": {"components": cr}}, "t")
       == parse_set(yaml.safe_load(json.dumps(cr)), "t")
       and parse_set({"a": "1.0.0", "b": "2.0.0"}, "t")["b"]["version"] == "2.0.0")
    try:
        parse_set([{"name": "a"}], "t"); bad = False
    except ValueError:
        bad = True
    ok("9 an entry with no version is refused as input", bad, falsifier=True)
    pr = post_roll(V(a="2.0.0"), {"a": {"name": "a", "version": "1.0.0", "repo": "oci://x"}})
    ok("10 post-roll takes the proposed version and keeps the current entry's repo",
       pr["a"]["version"] == "2.0.0" and pr["a"]["repo"] == "oci://x")

    good = cases["bad"] == 0
    print("check-floors-against-set: %s -- %d case(s), %d falsifier(s)"
          % ("OK" if good else "FAIL (%d failed)" % cases["bad"], cases["n"], cases["f"]))
    return 0 if good else 1


def main(argv):
    if "--self-test" in argv:
        return self_test()
    args = {}
    it = iter(argv)
    for a in it:
        if a in ("--proposed", "--current"):
            args[a] = next(it, None)
        else:
            print("usage: check-floors-against-set.py --proposed FILE --current FILE | --self-test")
            return 2
    if not args.get("--proposed") or not args.get("--current"):
        print("usage: check-floors-against-set.py --proposed FILE --current FILE | --self-test")
        return 2
    try:
        proposed = load_set(args["--proposed"], "--proposed")
        current = load_set(args["--current"], "--current")
        universe = gate.load_universe()
    except (OSError, ValueError, yaml.YAMLError) as e:
        print("::error::check-floors-against-set: cannot read input: %s" % e)
        return 2
    rc, _f, _n = run(proposed, current, universe=universe)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
