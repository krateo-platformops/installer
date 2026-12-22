#!/usr/bin/env python3
"""CI guard: no pin may point at a chart version listed in .github/do-not-pin.yaml.

This is a CONSUMER-SIDE REFUSAL and deliberately NOT part of check-retracted-versions.py. That
gate treats each publisher as the sole authority for its own charts and fails an entry that
speaks for another team. This list makes no authority claim at all; folding it in there would
put two different kinds of statement in one code path.

It is offline and reads only files in the checkout, so it cannot be skipped by a missing token.
Fails closed: an unreadable or malformed list, or an entry without a `reason`, is an error.
"""
import re
import sys
from pathlib import Path

import yaml

LIST = Path(".github/do-not-pin.yaml")
PINS = Path("chart/files/component-pins.yaml")
CHART = Path("chart/Chart.yaml")


def parse_list(text):
    """-> (entries {(chart, version): reason}, errors)."""
    errs, out = [], {}
    try:
        d = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return {}, ["do-not-pin list is not valid YAML: %s" % str(e).replace("\n", " ")]
    if d is None:
        return {}, []
    if not isinstance(d, dict):
        return {}, ["do-not-pin list must be a mapping of chart -> version -> {reason}"]
    for chart, vers in d.items():
        if not isinstance(vers, dict) or not vers:
            errs.append("%s: must map versions to {reason}" % chart)
            continue
        for ver, body in vers.items():
            reason = body.get("reason") if isinstance(body, dict) else None
            if not isinstance(ver, str):
                errs.append("%s: version %r must be a quoted string" % (chart, ver))
            elif not isinstance(reason, str) or not reason.strip():
                errs.append("%s %s: has no `reason`" % (chart, ver))
            else:
                out[(str(chart), ver)] = reason
    return out, errs


def pinned(pins_text, chart_text):
    """-> list of (source, chart, version). Chart is the `chart:` field, else the name."""
    res = []
    d = yaml.safe_load(pins_text) or {}
    comps = d.get("components") if isinstance(d, dict) else d
    for c in comps or []:
        if isinstance(c, dict) and c.get("version") is not None:
            res.append(("component %s" % c.get("name"), str(c.get("chart") or c.get("name")),
                        str(c["version"])))
    cd = yaml.safe_load(chart_text) or {}
    for dep in (cd.get("dependencies") if isinstance(cd, dict) else None) or []:
        if isinstance(dep, dict) and dep.get("version") is not None:
            res.append(("Chart.yaml dependency %s" % dep.get("name"), str(dep.get("name")),
                        str(dep["version"])))
    return res


# EXPIRING DEFAULTS. A default this repo's own chart/values.yaml sets on a component that the component's
# chart later replaces with a better default of its own. Each entry names the pin whose version ends the
# default, the dotted path the file must then no longer set, and what to do. The gate refuses a pin at or
# above `from` while the path is still set, so the default cannot outlive the reason for it.
EXPIRING = [
    {"component": "alert-provider", "from": "0.2.105",
     "path": ("componentValues", "alert-provider", "observer", "apiGroups"),
     "todo": "alert-provider %(v)s ships its own default for the analysis's read list. Remove componentValues.alert-provider.observer.apiGroups from chart/values.yaml (the whole list) so the chart's default applies; if a platform still needs a narrower list it sets it on its own Installer object."},
]
VALUES = Path("chart/values.yaml")


def vkey(v):
    """Numeric x.y.z -> tuple; anything else (a pre-release, a suffix) -> None, which the caller refuses."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(v))
    return tuple(int(x) for x in m.groups()) if m else None


def expired(rules, pins, values_text):
    errs = []
    vals = yaml.safe_load(values_text) or {}
    for r in rules:
        found = [(src, ver) for src, ch, ver in pins if ch == r["component"] and src.startswith("component ")]
        if not found:
            errs.append("expiring default for %s: no such pin (a rename must update the table, not silently stop checking)" % r["component"])
            continue
        node = vals
        for k in r["path"]:
            node = node.get(k) if isinstance(node, dict) else None
        for src, ver in found:
            if vkey(ver) is None or vkey(r["from"]) is None:
                errs.append("%s: version %r is not x.y.z, cannot compare. FAILING CLOSED." % (src, ver))
            elif vkey(ver) >= vkey(r["from"]) and node is not None:
                errs.append("%s is pinned at %s and chart/values.yaml still sets %s: %s" % (src, ver, ".".join(r["path"]), r["todo"] % {"v": ver}))
    return errs


def evaluate(entries, pins):
    return ["%s pins chart %s at %s, which this repo refuses: %s" % (src, ch, v, entries[(ch, v)])
            for src, ch, v in pins if (ch, v) in entries]


def main(argv=()):
    # --pins FILE overrides the default pins path, for verifying this gate by hand against a
    # purpose-built file. It used to be ACCEPTED AND IGNORED: main() read the module constants and
    # never looked at argv, so `--pins probe.yaml` silently checked the real tree instead. That is
    # worse than no flag -- it reports "none refused" about a file it never opened, and a positive
    # control built that way can never fire. Measured 2026-12-16: a one-component probe file pinning
    # a listed version printed "120 pin(s) checked ... none refused" and exited 0.
    # An UNKNOWN flag now fails loudly for the same reason: a silently-swallowed typo is a gate that
    # proves nothing while looking green.
    pins_path = PINS
    values_path = VALUES
    rest = list(argv)
    while rest:
        a = rest.pop(0)
        if a == "--pins":
            if not rest:
                print("::error::--pins needs a FILE argument. FAILING CLOSED.")
                return 1
            pins_path = Path(rest.pop(0))
        elif a == "--values":
            if not rest:
                print("::error::--values needs a FILE argument. FAILING CLOSED.")
                return 1
            values_path = Path(rest.pop(0))
        elif a == "--all":
            pass  # accepted for compatibility; this gate always checks every pin
        else:
            print("::error::unknown argument %r. FAILING CLOSED rather than ignoring it." % a)
            return 1
    for p in (LIST, pins_path, CHART, values_path):
        if not p.is_file():
            print("::error::%s not found -- run from the repo root. FAILING CLOSED." % p)
            return 1
    entries, errs = parse_list(LIST.read_text())
    if errs:
        for e in errs:
            print("::error::do-not-pin: %s" % e)
        return 1
    pins = pinned(pins_path.read_text(), CHART.read_text())
    if not pins:
        print("::error::do-not-pin: read 0 pins -- FAILING CLOSED, a gate that read nothing proves nothing.")
        return 1
    bad = evaluate(entries, pins) + expired(EXPIRING, pins, values_path.read_text())
    if bad:
        for b in bad:
            print("::error::do-not-pin: " + b)
        return 1
    print("do-not-pin: %d pin(s) checked against %d entr%s and %d expiring default(s), none refused"
          % (len(pins), len(entries), "y" if len(entries) == 1 else "ies", len(EXPIRING)))
    return 0


def self_test():
    total = bad = 0

    def check(label, ok):
        nonlocal total, bad
        total += 1
        bad += 0 if ok else 1
        print("  %-4s %s" % ("ok" if ok else "FAIL", label))

    good = 'showback:\n  "0.12.4":\n    reason: "r"\n'
    e, er = parse_list(good)
    check("valid list parses to one entry, no errors", e == {("showback", "0.12.4"): "r"} and not er)
    check("entry without reason refused", bool(parse_list('a:\n  "1":\n    x: y\n')[1]))
    check("entry with empty reason refused", bool(parse_list('a:\n  "1":\n    reason: "  "\n')[1]))
    check("entry that is a bare string refused", bool(parse_list('a:\n  "1": oops\n')[1]))
    check("unquoted (float) version refused", bool(parse_list('a:\n  1.5:\n    reason: r\n')[1]))
    check("chart with no versions refused", bool(parse_list('a: {}\n')[1]))
    check("invalid YAML refused", bool(parse_list('a: [\n')[1]))
    check("empty list is valid (no entries)", parse_list('')[0] == {} and not parse_list('')[1])

    pins_y = ("components:\n- name: showback\n  version: 0.12.4\n"
              "- name: frontend-crd\n  chart: frontend-crds\n  version: 1.0.0\n")
    chart_y = "dependencies:\n- name: core-provider\n  version: 9.9.9\n"
    p = pinned(pins_y, chart_y)
    check("pins read: 2 components + 1 dependency", len(p) == 3)
    check("chart field wins over component name",
          ("component frontend-crd", "frontend-crds", "1.0.0") in p)
    hit = evaluate(e, p)
    check("FIRES: showback 0.12.4 pinned -> refused, names chart and version",
          len(hit) == 1 and "showback" in hit[0] and "0.12.4" in hit[0])
    check("same version, different chart -> not refused",
          not evaluate(e, [("c", "other", "0.12.4")]))
    check("same chart, different version -> not refused",
          not evaluate(e, [("c", "showback", "0.12.5")]))
    ent2, _ = parse_list('frontend-crds:\n  "1.0.0":\n    reason: r\n')
    check("entry keyed on the CHART matches a renamed component", len(evaluate(ent2, p)) == 1)
    ent3, _ = parse_list('frontend-crd:\n  "1.0.0":\n    reason: r\n')
    check("entry keyed on the COMPONENT name does not match (documented)", not evaluate(ent3, p))
    ent4, _ = parse_list('core-provider:\n  "9.9.9":\n    reason: r\n')
    check("Chart.yaml dependency is checked", len(evaluate(ent4, p)) == 1)

    rule = [{"component": "x", "from": "0.2.105", "path": ("a", "b"), "todo": "remove it (%(v)s)"}]
    vset, vunset = "a:\n  b:\n  - one\n", "a:\n  c: 1\n"
    pn = lambda v: [("component x", "x", v)]
    check("expiry FIRES at the boundary version with the key still set, message says what to do",
          len(expired(rule, pn("0.2.105"), vset)) == 1 and "remove it" in expired(rule, pn("0.2.105"), vset)[0])
    check("expiry FIRES above the boundary (0.3.0, 0.10.0 compared numerically)",
          len(expired(rule, pn("0.3.0"), vset)) == 1 and len(expired(rule, pn("0.2.1000"), vset)) == 1)
    check("expiry quiet below the boundary (0.2.104, and 0.2.99 not read as a string)",
          not expired(rule, pn("0.2.104"), vset) and not expired(rule, pn("0.2.99"), vset))
    check("expiry quiet at the boundary once the key is gone", not expired(rule, pn("0.2.105"), vunset))
    check("expiry refuses a pin it cannot find (fail closed)", len(expired(rule, [("component y", "y", "1.0.0")], vset)) == 1)
    check("expiry refuses a non-x.y.z version (fail closed)", len(expired(rule, pn("0.2.105-rc1"), vset)) == 1)
    check("the real table's component is pinned in the real pins file",
          not any("no such pin" in e for e in expired(EXPIRING, pinned(PINS.read_text(), CHART.read_text()), VALUES.read_text())))

    for pth in (LIST, PINS, CHART):
        if not pth.is_file():
            check("repo file %s present" % pth, False)
            print("self-test: %d case(s), %d failure(s)" % (total, bad))
            return 1
    real, rerr = parse_list(LIST.read_text())
    check("the real list parses with no errors", not rerr)
    rp = pinned(PINS.read_text(), CHART.read_text())
    check("the real pins file yields pins (>=40)", len(rp) >= 40)
    check("every real entry can fire (matches a synthetic pin of its own chart+version)",
          all(evaluate(real, [("s", c, v)]) for c, v in real))
    print("self-test: %d case(s), %d failure(s)" % (total, bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(self_test() if "--self-test" in sys.argv else main(sys.argv[1:]))
