#!/usr/bin/env python3
"""CI guard: no pin may use a component NAME listed in .github/never-pin-components.yaml.

Matches on NAME ONLY, never on version -- the sibling gate check-do-not-pin.py refuses specific
chart versions; this one refuses the name at any version. Why a name matters: a name absent from
the pins file lets a consumer chart append its own entry whole; a name present turns that entry
into a whitelist-filtered override and silently drops fields such as statusDataTemplate.

Three surfaces are checked, because a name can arrive by any of them:
  chart/files/component-pins.yaml      the commented source of truth
  chart/files/component-pins.min.yaml  the stripped copy the chart renders from
  chart/Chart.yaml `dependencies:`     a name added as a chart dependency rather than a pin

Offline, reads only the checkout. Fails closed: a missing or unparseable list or pins file, an
entry without `name`, `reason` or `owner`, or a non-mapping entry is an error, never a pass.
"""
import sys
from pathlib import Path

import yaml

LIST = Path(".github/never-pin-components.yaml")
PINS = Path("chart/files/component-pins.yaml")
PINS_MIN = Path("chart/files/component-pins.min.yaml")
CHART = Path("chart/Chart.yaml")


def parse_list(text):
    """-> (entries {name: (owner, reason)}, errors)."""
    try:
        d = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return {}, ["list is not valid YAML: %s" % str(e).replace("\n", " ")]
    if d is None:
        return {}, []
    if not isinstance(d, list):
        return {}, ["list must be a YAML list of {name, owner, reason} mappings"]
    out, errs = {}, []
    for i, e in enumerate(d):
        if not isinstance(e, dict):
            errs.append("entry %d is not a mapping: %r" % (i, e))
            continue
        name, owner, reason = e.get("name"), e.get("owner"), e.get("reason")
        label = name if isinstance(name, str) and name.strip() else "entry %d" % i
        ok = True
        for field, val in (("name", name), ("owner", owner), ("reason", reason)):
            if not isinstance(val, str) or not val.strip():
                errs.append("%s: has no `%s`" % (label, field))
                ok = False
        if ok:
            if name in out:
                errs.append("%s: listed twice" % name)
            else:
                out[name] = (owner, reason)
    return out, errs


def pinned(pins_text, chart_text, pins_label="component-pins.yaml", min_text=None):
    """-> list of (source, name). Reads components[].name and Chart.yaml dependencies[].name."""
    res = []
    for label, text in ((pins_label, pins_text), ("component-pins.min.yaml", min_text)):
        if text is None:
            continue
        d = yaml.safe_load(text) or {}
        comps = d.get("components") if isinstance(d, dict) else d
        for c in comps or []:
            if isinstance(c, dict) and c.get("name") is not None:
                res.append((label, str(c["name"])))
    cd = yaml.safe_load(chart_text) or {}
    for dep in (cd.get("dependencies") if isinstance(cd, dict) else None) or []:
        if isinstance(dep, dict) and dep.get("name") is not None:
            res.append(("Chart.yaml dependencies", str(dep["name"])))
    return res


def evaluate(entries, pins):
    return ["%s contains component %s, which this repo must never pin. owner: %s. reason: %s"
            % (src, name, entries[name][0], entries[name][1])
            for src, name in pins if name in entries]


def main():
    for p in (LIST, PINS, PINS_MIN, CHART):
        if not p.is_file():
            print("::error::%s not found -- run from the repo root. FAILING CLOSED." % p)
            return 1
    entries, errs = parse_list(LIST.read_text())
    if errs:
        for e in errs:
            print("::error::never-pin-components: %s" % e)
        return 1
    try:
        pins = pinned(PINS.read_text(), CHART.read_text(), PINS.name, PINS_MIN.read_text())
    except yaml.YAMLError as e:
        print("::error::never-pin-components: pins/Chart.yaml unparseable: %s. FAILING CLOSED."
              % str(e).replace("\n", " "))
        return 1
    if not pins:
        print("::error::never-pin-components: read 0 pins -- FAILING CLOSED, a gate that read nothing proves nothing.")
        return 1
    bad = evaluate(entries, pins)
    if bad:
        for b in bad:
            print("::error::never-pin-components: " + b)
        return 1
    print("never-pin-components: %d pin(s) checked against %d entr%s, none refused"
          % (len(pins), len(entries), "y" if len(entries) == 1 else "ies"))
    return 0


def self_test():
    total = bad = 0

    def check(label, ok):
        nonlocal total, bad
        total += 1
        bad += 0 if ok else 1
        print("  %-4s %s" % ("ok" if ok else "FAIL", label))

    good = '- name: widget\n  owner: some-chart\n  reason: "r"\n'
    ent, er = parse_list(good)
    check("valid list parses to one entry, no errors", ent == {"widget": ("some-chart", "r")} and not er)
    check("entry missing reason fails to parse", bool(parse_list('- name: w\n  owner: o\n')[1]))
    check("entry missing owner fails to parse", bool(parse_list('- name: w\n  reason: r\n')[1]))
    check("entry missing name fails to parse", bool(parse_list('- owner: o\n  reason: r\n')[1]))
    check("entry with blank reason fails to parse", bool(parse_list('- name: w\n  owner: o\n  reason: " "\n')[1]))
    check("non-mapping entry fails to parse", bool(parse_list('- just-a-string\n')[1]))
    check("non-list file fails to parse", bool(parse_list('a: b\n')[1]))
    check("invalid YAML fails to parse", bool(parse_list('- [\n')[1]))
    check("duplicate name fails to parse", bool(parse_list(good + good)[1]))
    e0, er0 = parse_list('')
    check("empty list file is accepted and reports zero entries", e0 == {} and not er0 and len(e0) == 0)

    pins_y = "components:\n# comment\n- name: showback\n  version: 0.12.5\n"
    min_y = "components:\n- name: showback\n  version: 0.12.5\n"
    chart_y = "dependencies:\n- name: core-provider\n  version: 9.9.9\n"
    clean = pinned(pins_y, chart_y, min_text=min_y)
    check("clean tree: 3 pins read, none refused", len(clean) == 3 and not evaluate(ent, clean))

    hit = evaluate(ent, pinned(pins_y + "- name: widget\n  version: 1\n", chart_y, min_text=min_y))
    check("name in the commented pins file fails, naming file, component, owner and reason",
          len(hit) == 1 and "component-pins.yaml" in hit[0] and "widget" in hit[0]
          and "some-chart" in hit[0] and '"r"' not in hit[0] and "reason: r" in hit[0])
    hit = evaluate(ent, pinned(pins_y, chart_y, min_text=min_y + "- name: widget\n  version: 1\n"))
    check("name in the .min file fails", len(hit) == 1 and "component-pins.min.yaml" in hit[0])
    hit = evaluate(ent, pinned(pins_y, chart_y + "- name: widget\n  version: 1\n", min_text=min_y))
    check("name as a Chart.yaml dependency fails", len(hit) == 1 and "Chart.yaml" in hit[0])
    check("a different name containing the listed name is not refused",
          not evaluate(ent, [("f", "widget-capabilities")]))
    check("matches at any version (version is ignored)",
          len(evaluate(ent, pinned("components:\n- name: widget\n  version: 99.0.0\n", chart_y))) == 1)

    for pth in (LIST, PINS, PINS_MIN, CHART):
        if not pth.is_file():
            check("repo file %s present" % pth, False)
            print("self-test: %d case(s), %d failure(s)" % (total, bad))
            return 1
    real, rerr = parse_list(LIST.read_text())
    check("the real list parses with no errors", not rerr)
    rp = pinned(PINS.read_text(), CHART.read_text(), PINS.name, PINS_MIN.read_text())
    check("the real tree yields pins (>=40)", len(rp) >= 40)
    check("the real tree passes the real list", not evaluate(real, rp))
    # Liveness arm: a gate whose entries can never match is indistinguishable from a pass.
    for n in real:
        for label, text in (("pins file", "components:\n- name: %s\n  version: 1\n" % n),):
            check("LIVENESS: real entry %r fires when synthesised as a pin" % n,
                  len(evaluate(real, pinned(text, "dependencies: []\n"))) == 1)
        check("LIVENESS: real entry %r fires as a .min pin" % n,
              len(evaluate(real, pinned("components: []\n", "dependencies: []\n",
                                        min_text="components:\n- name: %s\n" % n))) == 1)
        check("LIVENESS: real entry %r fires as a Chart.yaml dependency" % n,
              len(evaluate(real, pinned("components: []\n", "dependencies:\n- name: %s\n" % n))) == 1)
    print("self-test: %d case(s), %d failure(s)" % (total, bad))
    return 1 if bad else 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-never-pin-components.py", allow_abbrev=False,
                                 description='never-pin components gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _args = _parse_args(sys.argv[1:])
    sys.exit(self_test() if _args.self_test else main())
