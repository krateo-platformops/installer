#!/usr/bin/env python3
"""No object may be created by BOTH releases of this chart, except the ones named below.

The chart is rendered twice on a platform: by the first-install release (bootstrap.coreProvider.enabled=true) and by the
Installer's own release (false). An object of the same kind, namespace and name in both is created by one and refused to the
other on ownership. A template that forgets the condition passes every other check, which renders one mode at a time.

Both modes are rendered with the same values, offline (`helm template`: lookups are empty, so what appears only when a
lookup finds something is not seen here), for the cases in CASES. It fails on a common object that ALLOWED does not name,
on a name in ALLOWED that no case renders in both any more, and on a render too small to mean anything.

Usage: check-render-overlap.py [--chart DIR] [--list] | --self-test
  --list   print the common objects of every case and judge nothing
"""
import argparse
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
NAMESPACE = "krateo-system"

# (kind, namespace, name) -> why it is deliberately in both releases.
ALLOWED = {
    # The first-install release needs the namespace for the teardown Role it puts there. On a platform each release emits it only
    # when no other release owns it (inst.namespaceEmittable), a lookup that an offline render cannot answer. Keyed with the
    # release's namespace because a Namespace has none of its own.
    ("Namespace", NAMESPACE, "krateo-assistants"): "the assistants' namespace, emitted by whichever release does not find it owned",
}


def owned(features):
    """The first-install release refuses a feature that differs from the chart's default unless the values name it as theirs."""
    return ["--set", "valuesOwnedFeatures={%s}" % ",".join(sorted(features))] if features else []


def floors(chart):
    """The setting of the assistants' namespace is refused below these versions, so that case renders at them."""
    with open(os.path.join(chart, "templates", "_helpers.tpl"), encoding="utf-8") as f:
        table = re.search(r'define "inst.assistantsFloors" -\}\}(.*?)\{\{- end', f.read(), re.S)
    return re.findall(r'^([a-z0-9-]+): "([0-9.]+)"$', table.group(1), re.M) if table else []


def cases(declared, at_floors):
    every = {f: True for f in declared}
    some = {"coreAgents": True, "agentGateway": True}
    return [
        ("defaults", {}, []),
        ("every feature on", every, owned(every)),
        ("assistants namespace", some, owned(some) +
         ["--set", "namespaces.assistants=krateo-assistants",
          "--set", "components[0].name=alert-provider", "--set", "components[0].registerOnly=true"] +
         [a for i, (name, version) in enumerate(at_floors, 1)
          for a in ("--set", "components[%d].name=%s" % (i, name), "--set-string", "components[%d].version=%s" % (i, version))]),
    ]


def keyed(ids):
    return {(k, NAMESPACE if ns == "-" else ns, n) for k, ns, n in ids}


def judge(pairs, allowed):
    """pairs: [(case, first-install objects, Installer-release objects)]. Returns the findings."""
    bad, seen = [], set()
    if not pairs:
        return ["no case was rendered"]
    for case, a, b in pairs:
        if len(a) < 5 or len(b) < 5:
            bad.append("%s: %d and %d objects, too few to compare" % (case, len(a), len(b)))
        common = keyed(a) & keyed(b)
        seen |= common
        for o in sorted(common - set(allowed), key=str):
            bad.append("%s: both releases create %s %s/%s. Put it under one of the two modes, or name it in ALLOWED with the reason"
                       % ((case,) + tuple(map(str, o))))
    for o in sorted(set(allowed) - seen, key=str):
        bad.append("ALLOWED names %s %s/%s, which no case renders in both releases: remove it" % tuple(map(str, o)))
    return bad


def self_test():
    base = {("Kind", "-", "n%d" % i) for i in range(6)}
    one = {("ConfigMap", "krateo-system", "x")}
    rows = [
        ("nothing common", [("c", base, {("K", "-", "m%d" % i) for i in range(6)})], {}, 0),
        ("a common object is refused", [("c", one | base, one | {("K", "-", "m%d" % i) for i in range(6)})], {}, 1),
        ("a missing namespace is the release's", [("c", {("ConfigMap", "-", "x")} | base,
                                                   one | {("K", "-", "m%d" % i) for i in range(6)})], {}, 1),
        ("a named object is accepted", [("c", one | base, one | {("K", "-", "m%d" % i) for i in range(6)})],
         {("ConfigMap", "krateo-system", "x"): "why"}, 0),
        ("a stale name is refused", [("c", base, {("K", "-", "m%d" % i) for i in range(6)})], {("K", "a", "b"): "why"}, 1),
        ("an empty render is refused", [("c", set(), set())], {}, 1),
        ("no case is refused", [], {}, 1),
    ]
    failed = [name for name, pairs, allowed, n in rows if len(judge(pairs, allowed)) != n]
    for name in failed:
        print("::error::self-test: %s" % name)
    print("check-render-overlap self-test: %d of %d cases hold" % (len(rows) - len(failed), len(rows)))
    return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    ap.add_argument("--chart", default=os.path.join(HERE, "..", "..", "chart"))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    import json
    spec = importlib.util.spec_from_file_location("feature_render", os.path.join(HERE, "check-feature-render.py"))
    fr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fr)
    with open(os.path.join(args.chart, "values.schema.json"), encoding="utf-8") as f:
        schema = json.load(f)
    declared = sorted(schema["properties"]["features"].get("properties", {}))
    has_setting = "assistants" in schema["properties"].get("namespaces", {}).get("properties", {})

    work = tempfile.mkdtemp(prefix="render-overlap-")
    try:
        staged = os.path.join(work, "installer")
        shutil.copytree(args.chart, staged)
        cy = os.path.join(staged, "Chart.yaml")
        with open(cy, encoding="utf-8") as f:
            text = f.read()
        with open(cy, "w", encoding="utf-8") as f:
            f.write(text.replace("version: CHART_VERSION", "version: 0.0.0-ci")
                        .replace("appVersion: CHART_VERSION", "appVersion: 0.0.0-ci"))
        dep = subprocess.run(["helm", "dependency", "build", staged], capture_output=True, text=True)
        if dep.returncode != 0:
            print("::error::helm dependency build failed\n" + dep.stderr.strip()[:2000])
            return 1
        pairs = []
        for case, features, extra in cases(declared, floors(args.chart)):
            if case == "assistants namespace" and not has_setting:
                continue
            a, b = (fr.render(staged, features, ["-n", NAMESPACE, "--set", "bootstrap.coreProvider.enabled=" + mode] + extra)
                    for mode in ("true", "false"))
            common = sorted(keyed(a) & keyed(b), key=str)
            print("%s: %d objects in the first-install release, %d in the Installer's, %d in both"
                  % (case, len(a), len(b), len(common)))
            if args.list:
                for o in common:
                    print("  both: %s %s/%s" % tuple(map(str, o)))
            pairs.append((case, a, b))
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if args.list:
        return 0
    bad = judge(pairs, ALLOWED)
    for b in bad:
        print("::error::" + b)
    if not bad:
        print("check-render-overlap: OK, %d object(s) named as deliberately in both" % len(ALLOWED))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
