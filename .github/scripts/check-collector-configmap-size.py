#!/usr/bin/env python3
"""CI guard: the node agent's ConfigMap stays well under the 1 MiB limit.

WHY. otel-collector-daemonset renders its whole collector configuration into ONE ConfigMap. Kubernetes refuses a ConfigMap
whose data is over 1,048,576 bytes, and the agent is the only way records reach ClickHouse. Measured on 23 December 2026 with
the published 0.1.60: about 857,000 bytes with an empty exactAddress.resources list, about 915,000 with the installer's 40
entries; each further entry adds about 915 bytes (a statement per verb). A pin bump or a longer list that crosses the limit
would fail at the next roll, on every node, not at review time. This gate renders the PINNED chart with the installer's own
defaults for it (chart/values.yaml, componentValues.otel-collector-daemonset), in the node form and in the child form (mode
deployment, no host presets), and fails above LIMIT with the numbers.

It pulls the pinned chart from the registry (the chart is public) and runs `helm template`; unfetched or unrendered is a
FAILURE, not a pass. `--selftest` proves the measurement and the verdict on synthetic input. Unknown arguments are refused.
"""
import copy
import os
import subprocess
import sys
import tempfile

import yaml

PINS = "chart/files/component-pins.yaml"
VALUES = "chart/values.yaml"
NAME = "otel-collector-daemonset"
REPO = "oci://ghcr.io/krateo-platformops/charts"
LIMIT = 950000       # bytes of ConfigMap data we allow ourselves; Kubernetes refuses 1,048,576
HARD = 1048576
CHILD = {"opentelemetry-collector": {"mode": "deployment", "priorityClassName": "", "tolerations": [], "clusterRole": {"rules": []}, "presets": {"hostMetrics": {"enabled": False},
                                                                          "kubeletMetrics": {"enabled": False},
                                                                          "logsCollection": {"enabled": False}}}}


def merge(a, b):
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            merge(a[k], v)
        else:
            a[k] = copy.deepcopy(v)
    return a


def largest_configmap(render):
    """(name, bytes of data) of the largest ConfigMap in a rendered manifest stream, or None when there is none."""
    best = None
    for d in yaml.safe_load_all(render):
        if isinstance(d, dict) and d.get("kind") == "ConfigMap":
            n = sum(len(str(v).encode()) for v in (d.get("data") or {}).values())
            n += sum(len(str(v).encode()) for v in (d.get("binaryData") or {}).values())
            if best is None or n > best[1]:
                best = (d["metadata"]["name"], n)
    return best


def verdict(form, best):
    if best is None:
        return ["%s: the render has no ConfigMap, so nothing was measured" % form]
    if best[1] > LIMIT:
        return ["%s: ConfigMap %s has %s bytes of data, over the %s we allow (Kubernetes refuses %s). The node agent would fail to "
                "roll on every node. Shorten addressMinimisation.audit.exactAddress.resources in chart/values.yaml, or split the "
                "list, before this pin or list moves." % (form, best[0], format(best[1], ","), format(LIMIT, ","), format(HARD, ","))]
    return []


def selftest():
    cm = lambda n: "kind: ConfigMap\nmetadata: {name: c}\ndata: {a: %s}\n" % ("x" * n)
    assert largest_configmap(cm(10)) == ("c", 10)
    assert largest_configmap("kind: Service\nmetadata: {name: s}\n") is None
    two = cm(5) + "---\n" + cm(50).replace("name: c", "name: big")
    assert largest_configmap(two) == ("big", 50)
    assert verdict("node", ("c", LIMIT)) == []
    assert verdict("node", ("c", LIMIT + 1)), "the gate did NOT fail above the limit"
    assert verdict("node", None), "the gate did NOT fail on an empty measurement"
    print("check-collector-configmap-size self-test: OK -- measures, passes at the limit, fails above it and on nothing")


def main(argv):
    if argv in (["--help"], ["-h"]):
        print("usage: check-collector-configmap-size.py [--selftest]")
        return 0
    if argv == ["--selftest"]:
        selftest()
        return 0
    if argv:
        print("usage: check-collector-configmap-size.py [--selftest]  (unknown argument: %s)" % " ".join(argv), file=sys.stderr)
        return 2
    selftest()
    pins = {c["name"]: c for c in yaml.safe_load(open(PINS))["components"]}
    version = str(pins[NAME]["version"])
    base = yaml.safe_load(open(VALUES))["componentValues"][NAME]
    errs, lines = [], []
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run(["helm", "pull", "%s/%s" % (REPO, NAME), "--version", version, "-d", tmp, "--untar"], capture_output=True, text=True)
        if r.returncode != 0:
            print("::error::could not pull %s %s: %s. Unfetched is a refusal, not a pass." % (NAME, version, r.stderr.strip()[:300]))
            return 1
        for form, extra in (("node (daemonset)", {}), ("child (mode deployment)", CHILD)):
            vals = merge(copy.deepcopy(base), extra)
            vf = os.path.join(tmp, "v.yaml")
            yaml.safe_dump(vals, open(vf, "w"))
            r = subprocess.run(["helm", "template", "t", os.path.join(tmp, NAME), "-f", vf, "--namespace", "krateo-system"], capture_output=True, text=True)
            if r.returncode != 0:
                errs.append("%s: helm template failed: %s" % (form, r.stderr.strip()[:300]))
                continue
            best = largest_configmap(r.stdout)
            errs += verdict(form, best)
            if best:
                lines.append("%s: largest ConfigMap %s, %s bytes of data (limit %s, Kubernetes %s)" % (form, best[0], format(best[1], ","), format(LIMIT, ","), format(HARD, ",")))
    for ln in lines:
        print(ln)
    if errs:
        for e in errs:
            print("::error::" + e)
        return 1
    print("check-collector-configmap-size: OK -- %s %s" % (NAME, version))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
