#!/usr/bin/env python3
"""Compare each installer literal that MIRRORS a pinned chart's default with that default.

WHY IT EXISTS. Some installer templates carry a copy of a value that a pinned chart defaults. The
identity-lifecycle derivation in chart/templates/_helpers.tpl (inst.idlConfigRefs) supplies
`keycloak-admin` as the Configuration name when componentValues does not set one; that literal
is the krateo-keycloak-realm chart's own `configuration.name` default. No other gate compares an
installer literal with a pinned chart's default, so a realm release that changed the default would
leave the installer deriving a reference to an object that is never rendered, with every check
green. This gate reads the default from the chart at the PINNED version on every run (not only
when the pin moved: a republished chart changes it without touching the pin) and compares.

THE TABLE IS THE CONTRACT. Each MIRRORS entry names the component, the dotted path in the chart's
values.yaml, the literal, the installer define that holds it, and a reason. Two comparisons:
  1. the chart's default at `values_path` equals `literal`;
  2. the quoted literal appears inside the named define block of `mirrored_in`
     (so editing the installer side without the table is refused too).

IT FAILS CLOSED. A chart that cannot be pulled, a values path that is absent, a component that is
not a pin, a blank reason and an unreadable installer file are INSTRUMENT FAILURES, never passes.

Usage:
  check-chart-default-mirrors.py              check every MIRRORS entry against the pinned charts
  check-chart-default-mirrors.py --self-test  six cases, no registry
"""
import io
import re
import subprocess
import sys

import yaml

PINS = "chart/files/component-pins.yaml"
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"

MIRRORS = [
    {
        "component": "krateo-keycloak-realm",
        "values_path": "configuration.name",
        "literal": "keycloak-admin",
        "mirrored_in": "chart/templates/_helpers.tpl (inst.idlConfigRefs)",
        "reason": "The identity-lifecycle configurationRef.name is derived from the realm "
                  "component, which renders its Keycloak*Configuration objects under this default name.",
    },
]


def sh(*argv, timeout=300):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.stdout, p.returncode, p.stderr
    except subprocess.TimeoutExpired:
        return "", 124, "timeout"


def load_pins(path=PINS):
    d = yaml.safe_load(io.open(path, encoding="utf-8"))
    return {c["name"]: c for c in d["components"]}


def chart_ref(pin):
    repo = (pin.get("repo") or DEFAULT_REPO).rstrip("/")
    return "%s/%s" % (repo, pin.get("chart") or pin["name"])


def read_chart_values(pin):
    """(values dict, None) or (None, error) from `helm show values` at the pinned version."""
    out, rc, err = sh("helm", "show", "values", chart_ref(pin), "--version", pin["version"])
    if rc != 0:
        return None, "helm show values %s --version %s failed (rc=%s): %s" % (
            chart_ref(pin), pin["version"], rc, (err or "").strip().replace("\n", " ")[:300])
    try:
        return (yaml.safe_load(out) or {}), None
    except yaml.YAMLError as e:
        return None, "unparseable values.yaml: %s" % e


def read_text(path):
    try:
        return io.open(path, encoding="utf-8").read(), None
    except OSError as e:
        return None, "cannot read %s: %s" % (path, e)


def dig(d, dotted):
    cur = d
    for k in dotted.split("."):
        if not isinstance(cur, dict) or k not in cur:
            return False, None
        cur = cur[k]
    return True, cur


DEFINE_RE = re.compile(r'\{\{-?\s*define\s+"([^"]+)"')
SOURCE_RE = re.compile(r"^(?P<file>\S+)\s+\((?P<define>[^()\s]+)\)$")


def define_block(text, name):
    """Text of `{{ define "name" }}` up to the next define (or EOF); None if absent."""
    marks = [(m.start(), m.group(1)) for m in DEFINE_RE.finditer(text)]
    for i, (pos, n) in enumerate(marks):
        if n == name:
            return text[pos:(marks[i + 1][0] if i + 1 < len(marks) else len(text))]
    return None


def evaluate(mirrors, pins, get_values, get_text):
    """-> list of (kind, message); kind is FAIL (drift) or INSTRUMENT (could not check)."""
    out = []
    for m in mirrors:
        tag = "%s %s" % (m.get("component"), m.get("values_path"))
        if not (m.get("reason") or "").strip():
            out.append(("FAIL", "%s: the table entry has a blank `reason`; say why the literal is a copy." % tag))
            continue
        pin = pins.get(m["component"])
        if pin is None:
            out.append(("INSTRUMENT", "%s: component %r is not a pin in %s; nothing to read the default from."
                        % (tag, m["component"], PINS)))
            continue
        vals, err = get_values(pin)
        if vals is None:
            out.append(("INSTRUMENT", "%s: could not read the chart at %s: %s" % (tag, pin["version"], err)))
            continue
        found, cur = dig(vals, m["values_path"])
        if not found:
            out.append(("INSTRUMENT", "%s: path %r is absent from the %s values.yaml at %s."
                        % (tag, m["values_path"], m["component"], pin["version"])))
            continue
        if cur != m["literal"]:
            out.append(("FAIL", "%s: the chart's default at %s is %r but the installer mirrors %r (%s)."
                        % (tag, pin["version"], cur, m["literal"], m["mirrored_in"])))
        sm = SOURCE_RE.match(m["mirrored_in"])
        if not sm:
            out.append(("INSTRUMENT", "%s: mirrored_in %r is not '<file> (<define>)'." % (tag, m["mirrored_in"])))
            continue
        text, err = get_text(sm.group("file"))
        if text is None:
            out.append(("INSTRUMENT", "%s: %s" % (tag, err)))
            continue
        block = define_block(text, sm.group("define"))
        if block is None:
            out.append(("INSTRUMENT", "%s: define %r not found in %s." % (tag, sm.group("define"), sm.group("file"))))
        elif '"%s"' % m["literal"] not in block:
            out.append(("FAIL", "%s: the quoted literal %r does not appear in define %s of %s; the installer "
                        "side changed without this table." % (tag, m["literal"], sm.group("define"), sm.group("file"))))
    return out


def self_test():
    pins = {"c": {"name": "c", "version": "1.0.0"}}
    base = {"component": "c", "values_path": "a.b", "literal": "x", "mirrored_in": "f (d)", "reason": "r"}
    vals = lambda v: (lambda pin: (v, None))
    text = lambda t: (lambda p: (t, None))
    good_tpl = '{{- define "d" -}}\n{{- $n := "x" -}}\n{{- end -}}\n{{- define "e" -}}"zzz"{{- end -}}'
    cases = [
        ("equal passes", base, vals({"a": {"b": "x"}}), text(good_tpl), None, ""),
        ("chart default differs: fails naming both", base, vals({"a": {"b": "y"}}), text(good_tpl), "FAIL", "'y'"),
        ("absent path is an instrument failure", base, vals({"a": {}}), text(good_tpl), "INSTRUMENT", "absent"),
        ("literal missing from the define fails", base, vals({"a": {"b": "x"}}),
         text('{{- define "d" -}}no{{- end -}}{{- define "e" -}}"x"{{- end -}}'), "FAIL", "does not appear"),
        ("component that is not a pin fails", dict(base, component="nope"), vals({"a": {"b": "x"}}),
         text(good_tpl), "INSTRUMENT", "not a pin"),
        ("blank reason fails", dict(base, reason="  "), vals({"a": {"b": "x"}}), text(good_tpl), "FAIL", "blank"),
    ]
    bad = 0
    for label, entry, gv, gt, want, needle in cases:
        res = evaluate([entry], pins, gv, gt)
        kinds = {k for k, _ in res}
        blob = "\n".join(m for _, m in res)
        ok = (not res) if want is None else (kinds == {want} and needle in blob and (want != "FAIL" or "'x'" in blob or "blank" in blob or "does not appear" in blob))
        if label.startswith("chart default differs"):
            ok = ok and "'y'" in blob and "'x'" in blob
        print("  %s %-48s %s" % ("ok  " if ok else "FAIL", label, ",".join(sorted(kinds)) or "accepted"))
        bad += 0 if ok else 1
    print("%d self-test cases, %d failed" % (len(cases), bad))
    return 1 if bad else 0


def main(argv):
    if "--self-test" in argv:
        return self_test()
    pins = load_pins()
    res = evaluate(MIRRORS, pins, read_chart_values, read_text)
    for m in MIRRORS:
        p = pins.get(m["component"])
        print("checked %s %s @ %s against %s" % (m["component"], m["values_path"],
                                                  p["version"] if p else "?", m["mirrored_in"]))
    for kind, msg in res:
        print("::error::check-chart-default-mirrors %s: %s" % (kind, msg))
    if res:
        return 1
    print("check-chart-default-mirrors: %d mirror(s) match the pinned charts" % len(MIRRORS))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
