#!/usr/bin/env python3
"""A componentValues schema default that differs from the pinned chart's own default must reach the CR.

WHY IT EXISTS. A `default:` in chart/values.schema.json reaches the Installer CR only when chart/values.yaml
has the same key (core-provider builds the composition CRD from values.yaml, core-provider#686). When the schema
default equals the component chart's own default, nothing is lost. When it DIFFERS, the schema is the platform's
choice (showback's ClickHouse address, agentiko's knowledge files off) and an install without an explicit value
silently gets the chart's one. So: a schema default for componentValues.<component>.<path> that differs from the
default of the chart pinned for <component> and that values.yaml does not carry is an error. The fix is the key in
values.yaml, or removing the schema default (it then promises something that does not happen).

Compared leaf by leaf (an object default is split into its leaves). A leaf the chart's values.yaml does not have is
not a difference: the chart does not default it, so it takes whatever the template does with an unset value.
Charts are read at the PINNED version on every run; a chart that cannot be pulled is an INSTRUMENT failure, never a
pass. Private charts need a registry login (see the workflow).

Usage:
  check-schema-defaults-match-the-chart.py              check against the pinned charts
  check-schema-defaults-match-the-chart.py --self-test  no registry
"""
import importlib.util
import json
import os
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
CHART = "chart"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(HERE, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def leaves(prefix, v):
    if isinstance(v, dict) and v:
        for k, x in v.items():
            yield from leaves(prefix + [k], x)
    else:
        yield prefix, v


def dig(d, path):
    cur = d
    for k in path:
        if not isinstance(cur, dict) or k not in cur:
            return False, None
        cur = cur[k]
    return True, cur


def evaluate(dropped, pins, get_values):
    """-> list of (kind, message); kind FAIL or INSTRUMENT."""
    out, cache = [], {}
    for path in sorted(dropped):
        parts = path.split(".")
        if parts[0] != "componentValues" or len(parts) < 3:
            continue
        comp, rest = parts[1], parts[2:]
        pin = pins.get(comp)
        if pin is None:
            continue  # not a pinned component (a pin-less key): there is no chart to compare with
        if comp not in cache:
            cache[comp] = get_values(pin)
        vals, err = cache[comp]
        if vals is None:
            out.append(("INSTRUMENT", "%s: could not read the %s chart at %s: %s" % (path, comp, pin["version"], err)))
            continue
        for lp, lv in leaves(rest, dropped[path]):
            found, cv = dig(vals, lp)
            if found and cv != lv:
                # the chart's own value is NOT printed: some pinned charts are private, and a CI log is public
                out.append(("FAIL", "componentValues.%s.%s: the schema default is %r, which differs from the default of the chart "
                            "pinned for %s, and values.yaml does not carry the key, so an install without an explicit "
                            "value gets the chart's. Add the key to chart/values.yaml, or remove the schema default."
                            % (comp, ".".join(lp), lv, comp)))
    return out


def self_test():
    pins = {"c": {"name": "c", "version": "1.0"}}
    gv = lambda v: (lambda pin: (v, None))
    cases = [
        ("equal leaf passes", {"componentValues.c.a": "x"}, gv({"a": "x"}), None),
        ("differing leaf fails, naming the path and the schema value", {"componentValues.c.a": "x"}, gv({"a": "y"}), "FAIL"),
        ("object default is compared leaf by leaf", {"componentValues.c.o": {"p": 1, "q": 2}}, gv({"o": {"p": 1, "q": 3}}), "FAIL"),
        ("a leaf the chart lacks is not a difference", {"componentValues.c.a": "x"}, gv({}), None),
        ("an unreadable chart is an instrument failure", {"componentValues.c.a": "x"}, lambda p: (None, "401"), "INSTRUMENT"),
        ("a non-componentValues path is ignored", {"features.f": False}, gv({"f": True}), None),
    ]
    bad = 0
    for label, d, g, want in cases:
        res = evaluate(d, pins, g)
        kinds = {k for k, _ in res}
        ok = (not res) if want is None else kinds == {want}
        if want == "FAIL":
            blob = "\n".join(m for _, m in res)
            ok = ok and ("'x'" in blob or "'q'" in blob or ".o.q" in blob) and "'y'" not in blob  # the chart value is never printed
        print("  %s %s" % ("ok  " if ok else "FAIL", label))
        bad += 0 if ok else 1
    print("%d self-test cases, %d failed" % (len(cases), bad))
    return 1 if bad else 0


def main(argv):
    if "--self-test" in argv:
        return self_test()
    cr = load("check-schema-defaults-reach-the-cr")
    mirrors = load("check-chart-default-mirrors")
    pins = mirrors.load_pins()
    dropped = {p: v for p, v in cr.dropped_defaults(CHART).items() if p.startswith("componentValues.")}
    res = evaluate(dropped, pins, mirrors.read_chart_values)
    for kind, msg in res:
        print("::error::check-schema-defaults-match-the-chart %s: %s" % (kind, msg))
    if res:
        return 1
    print("check-schema-defaults-match-the-chart: OK (%d componentValues defaults not in values.yaml, none differs from its pinned chart)" % len(dropped))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
