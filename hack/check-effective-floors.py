#!/usr/bin/env python3
"""Check every chart's `krateo.io/requires-*` floors against a CLUSTER's EFFECTIVE versions.

LOCAL PRE-ROLL INSTRUMENT. It is deliberately NOT a CI gate and has no workflow: it needs an
Installer CR dumped from a cluster, which CI cannot read. It never talks to a cluster itself.

THE GAP. check-chart-requires-floors.py judges the PINS FILE. An Installer CR's
`spec.components[].version` OVERRIDES the pin, and a cluster carries ~94 such overrides, so a floor
can be satisfied by the pins and violated on the cluster, invisibly to CI. floors-against-set.py
judges a proposed set against a current set but has no notion of whether the dependent is emitted.

EFFECTIVE VERSION   effective(c) = CR spec.components[c].version if present, else the pins version.
A component in the CR but not in the pins file (e.g. vcluster) is read from the CR entry.
The chart read for a dependent is the one at ITS effective version.

THREE STATES (and one non-verdict)
  VIOLATED-LIVE    floor violated AND the dependent is emitted on that cluster. Fails the run.
  VIOLATED-LATENT  floor violated but the dependent is NOT emitted (its feature is off). A trap that
                   goes live the moment the feature is enabled. Reported apart; does NOT fail.
  OK               floor satisfied.
  UNKNOWN          could not be evaluated: chart not pullable, a floor's target version not derivable
                   from the CR (core-provider is a Chart.yaml bootstrap dependency: pass --set-version), floor names a component that is in
                   neither the pins nor the CR, unparseable constraint. Never read as "no floors".
                   Does not fail the run unless --strict.

EMITTED mirrors chart/templates/_helpers.tpl inst.compEnabled:
  (feature OR any alsoFeatures OR any fallbackFor.features) AND every requiresFeatures AND NO unlessFeatures,
  featureEnabled(f) = CR spec.features.<f> if set, else values.schema.json default (absent/null = off).
The component's own feature/alsoFeatures/requiresFeatures come from its CR entry when present, else
the pin. NOT MODELLED (so a LIVE verdict may overstate): requiresApiGroups and requiresKinds withholding and `deps`
health, both of which can keep an enabled component from rendering.

Usage:
  check-effective-floors.py --pins P --cr CR.json --charts-cache DIR [--components a,b] [--offline]
                            [--schema S] [--strict]
  check-effective-floors.py --self-test
`--offline` never pulls: a cache miss is UNKNOWN. The cache holds `helm show chart` output, one file
`<name>-<version>.yaml` per dependent chart.
Exit: 0 no VIOLATED-LIVE, 1 any VIOLATED-LIVE (or UNKNOWN with --strict), 2 unreadable input.
"""
import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

import yaml

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import versions  # noqa: E402  -- the repo's one version comparator
_ROOT = os.path.dirname(_HERE)
_spec = importlib.util.spec_from_file_location(
    "check_chart_requires_floors",
    os.path.join(_ROOT, ".github", "scripts", "check-chart-requires-floors.py"))
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)
# Reused, not re-derived: gate.split_requires (floor/-reason classification), gate.correct_floors
# (published-floor corrections), gate.chart_ref. The COMPARISON is local because the gate's has no
# `~` or `^`.

TERM_RE = re.compile(r"^(?P<op>>=|<=|==|!=|~>|>|<|=|~|\^)?\s*v?(?P<ver>\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.-]+)?)$")


def _pad(v):
    """`1.8` -> `1.8.0`, `1` -> `1.0.0`: a constraint term may name a short floor (`>= 1.8`), and
    versions.compare orders only full triples. Pre-release and build suffixes are kept."""
    v = str(v).strip().lstrip("v")
    core, sep, rest = re.split(r"([-+])", v, maxsplit=1) if re.search(r"[-+]", v) else (v, "", "")
    parts = core.split(".")
    if not 1 <= len(parts) <= 3:
        raise ValueError("unparseable version %r" % v)
    return ".".join(parts + ["0"] * (3 - len(parts))) + sep + rest


def cmp_v(a, b):
    """-1 | 0 | 1 by semver 11 precedence, through hack/versions.py. The comparator this replaces
    was packaging.Version when installed and a pre-release-blind tuple otherwise, so its verdict
    depended on the runner and read `+build` as a version ABOVE the release."""
    return versions.compare(_pad(a), _pad(b))


def _core(ver):
    p = [int(x) for x in re.split(r"[-+]", ver, maxsplit=1)[0].split(".")]
    return p + [0] * (3 - len(p)), len(re.split(r"[-+]", ver, maxsplit=1)[0].split("."))


def expand(op, ver):
    """[(op, version)] primitive terms for one constraint term."""
    if op in (None, "="):
        return [("==", ver)]
    if op == "~>":
        op = "~"
    if op not in ("~", "^"):
        return [(op, ver)]
    (ma, mi, pa), n = _core(ver)
    lo = "%d.%d.%d" % (ma, mi, pa)
    if op == "~":   # ~1 -> <2 ; ~1.8 / ~1.8.2 -> <1.9
        hi = "%d.0.0" % (ma + 1) if n == 1 else "%d.%d.0" % (ma, mi + 1)
    elif ma > 0:    # ^1.2.3 -> <2
        hi = "%d.0.0" % (ma + 1)
    elif mi > 0:    # ^0.2.3 -> <0.3
        hi = "0.%d.0" % (mi + 1)
    else:           # ^0.0.3 -> <0.0.4
        hi = "0.0.%d" % (pa + 1)
    return [(">=", lo), ("<", hi)]


def satisfies(version, constraint):
    """True/False; ValueError if the constraint or version cannot be evaluated (-> UNKNOWN)."""
    terms = [t.strip() for t in str(constraint).split(",") if t.strip()]
    if not terms:
        raise ValueError("empty constraint")
    for t in terms:
        m = TERM_RE.match(t)
        if not m:
            raise ValueError("unparseable constraint term %r" % t)
        for op, ver in expand(m.group("op"), m.group("ver")):
            c = cmp_v(version, ver)
            if not {">=": c >= 0, ">": c > 0, "<=": c <= 0, "<": c < 0,
                    "==": c == 0, "!=": c != 0}[op]:
                return False
    return True


def load_cr(path):
    d = json.load(open(path))
    if isinstance(d, dict) and d.get("kind") == "List" or (isinstance(d, dict) and "items" in d):
        if len(d["items"]) != 1:
            raise ValueError("%s: expected exactly 1 Installer in the List, found %d"
                             % (path, len(d["items"])))
        d = d["items"][0]
    spec = d.get("spec")
    if not isinstance(spec, dict) or not isinstance(spec.get("components"), list):
        raise ValueError("%s: no spec.components list" % path)
    return spec


def load_universe(pins_path, spec, extra=None, deps=None):
    """{name: entry} with entry = pin overlaid by CR entry; plus the pin-version and source labels."""
    pins = {c["name"]: c for c in yaml.safe_load(open(pins_path))["components"]}
    cr = {c["name"]: c for c in spec["components"]}
    uni = {}
    for n in sorted(set(pins) | set(cr)):
        e = dict(pins.get(n, {}))
        e.update(cr.get(n, {}))
        e["_pin"] = pins[n]["version"] if n in pins else None
        crv = cr[n].get("version") if n in cr else None
        if crv is None:
            e["_src"] = "pins" if n in pins else "CR, no version"
        else:
            e["_src"] = "CR" if n not in pins or str(crv) != str(pins[n]["version"]) else "CR=pin"
        e["version"] = str(e["version"]) if e.get("version") else None
        uni[n] = e
    for n, v in (extra or {}).items():
        e = dict(uni.get(n) or {"name": n, "feature": None})
        e.update(version=str(v), _pin=e.get("_pin"), _src="--set-version")
        uni[n] = e
    for n, d in (deps or {}).items():
        if n not in uni:   # bootstrap subchart: its live version is NOT in the CR
            uni[n] = {"name": n, "feature": None, "version": None, "_pin": None, "_src": "Chart.yaml dep",
                      "_hint": d["version"]}
    return uni


def load_defaults(schema_path):
    p = json.load(open(schema_path))["properties"]["features"]["properties"]
    return {k: bool(v.get("default")) for k, v in p.items()}


def feature_on(f, features, defaults):
    if not f:
        return True
    if f in features and features[f] is not None:
        return bool(features[f])
    return defaults.get(f, False)


def emitted(entry, features, defaults):
    on = feature_on(entry.get("feature"), features, defaults)
    if not on:
        on = any(feature_on(f, features, defaults) for f in entry.get("alsoFeatures") or [])
    if not on:
        # fallbackFor.features enable the component too; whether it is then EMITTED (the cluster may already serve
        # the group from another installation, inst.steppedAside) depends on live state and is NOT MODELLED here.
        on = any(feature_on(f, features, defaults) for f in (entry.get("fallbackFor") or {}).get("features") or [])
    return (on
            and all(feature_on(f, features, defaults) for f in entry.get("requiresFeatures") or [])
            and not any(feature_on(f, features, defaults) for f in entry.get("unlessFeatures") or []))


def read_annotations(entry, cache, offline, runner=None):
    """(annotations|None, error|None, how). Cached by <name>-<version>."""
    os.makedirs(cache, exist_ok=True)
    path = os.path.join(cache, "%s-%s.yaml" % (entry["name"], entry["version"]))
    if not os.path.exists(path):
        if offline:
            return None, "not in cache and --offline", "miss"
        if runner is not None:
            out, rc, err = runner(entry)
        else:
            out, rc, err = gate.sh("helm", "show", "chart", gate.chart_ref(entry),
                                   "--version", entry["version"])
        if rc != 0:
            return None, (err or "").strip().replace("\n", " ")[:200] or "helm show chart failed", "pull-failed"
        tmp = path + ".tmp"
        open(tmp, "w").write(out)
        os.replace(tmp, path)
        how = "pulled"
    else:
        how = "cached"
    try:
        meta = yaml.safe_load(open(path)) or {}
    except yaml.YAMLError as e:
        return None, "unparseable Chart.yaml: %s" % e, how
    if not isinstance(meta, dict) or "name" not in meta:
        return None, "cache file is not a Chart.yaml", how
    return (meta.get("annotations") or {}), None, how


def evaluate(uni, features, defaults, cache, offline, components=None, runner=None):
    """-> list of result dicts and a stats dict."""
    results, stats = [], {"read": 0, "cached": 0, "pulled": 0, "floors": 0, "charts": 0}
    names = sorted(components if components else uni)
    for name in names:
        e = uni.get(name)
        if e is None:
            results.append(dict(state="UNKNOWN", dependent=name, why="component not in pins or CR"))
            continue
        stats["charts"] += 1
        if not e.get("version"):
            results.append(dict(state="UNKNOWN", dependent=name,
                                why="no effective version (not in the CR with a version, nor in the pins)"))
            continue
        ann, err, how = read_annotations(e, cache, offline, runner)
        if ann is None:
            results.append(dict(state="UNKNOWN", dependent=name, dver=e["version"],
                                why="could not read chart: %s" % err))
            continue
        stats["read"] += 1
        stats["cached" if how == "cached" else "pulled"] += 1
        floors, reasons, ambiguous, _n = gate.split_requires(ann, known=set(uni))
        floors, reasons = gate.correct_floors(name, e["version"], floors, reasons)
        for base, comp in ambiguous:
            results.append(dict(state="UNKNOWN", dependent=name, dver=e["version"],
                                why="ambiguous -reason key %s/%s" % (base, comp)))
        live = emitted(e, features, defaults)
        for dep in sorted(floors):
            stats["floors"] += 1
            r = dict(dependent=name, dver=e["version"], dsrc=e["_src"], dep=dep, floor=floors[dep],
                     reason=reasons.get(dep), live=live)
            d = uni.get(dep)
            if d is None:
                r.update(state="UNKNOWN", why="annotation names %r, which is in neither the pins "
                                              "nor the CR (name mismatch?)" % dep)
            elif not d.get("version"):
                r.update(state="UNKNOWN", why="effective version of %r is not derivable from the CR (%s%s); "
                         "supply it with --set-version %s=<live version>"
                         % (dep, d["_src"], ", installer chart carries %s" % d["_hint"] if d.get("_hint") else "",
                            dep))
            else:
                r.update(eff=d["version"], src=d["_src"], pin=d["_pin"],
                         dep_emitted=emitted(d, features, defaults))
                try:
                    ok = satisfies(d["version"], floors[dep])
                    r["state"] = "OK" if ok else ("VIOLATED-LIVE" if live else "VIOLATED-LATENT")
                except ValueError as ex:
                    r.update(state="UNKNOWN", why="cannot evaluate %r: %s" % (floors[dep], ex))
            results.append(r)
    return results, stats


ORDER = ["VIOLATED-LIVE", "VIOLATED-LATENT", "UNKNOWN", "OK"]


def report(results, stats, out=print):
    counts = {s: sum(1 for r in results if r["state"] == s) for s in ORDER}
    for s in ORDER:
        rows = [r for r in results if r["state"] == s]
        if not rows:
            continue
        out("== %s (%d)" % (s, len(rows)))
        for r in rows:
            if "dep" not in r or "eff" not in r:
                out("  %s %s: %s" % (r["dependent"], r.get("dver", ""), r.get("why", "")))
                continue
            line = "  %-28s %-8s requires %-24s %-12s effective %-8s (%s%s)" % (
                r["dependent"], r["dver"], r["dep"], r["floor"], r["eff"], r["src"],
                "; pin %s" % r["pin"] if r["pin"] and r["pin"] != r["eff"] else "")
            if s.startswith("VIOLATED"):
                line += " dependent %s" % ("EMITTED" if r["live"] else "NOT emitted (feature off)")
                if r["dsrc"] == "pins":
                    line += "; dependent is NOT in the CR yet (arrives at its pin version on the next roll)"
                if not r["dep_emitted"]:
                    line += "; target itself not emitted"
            out(line)
            if s.startswith("VIOLATED") and r.get("reason"):
                out("      reason: %s" % r["reason"])
            if s == "UNKNOWN":
                out("      %s" % r.get("why", ""))
    out("summary: %d chart(s) read (%d cached, %d pulled), %d floor(s) discovered"
        % (stats["read"], stats["cached"], stats["pulled"], stats["floors"]))
    out("summary: VIOLATED-LIVE=%d VIOLATED-LATENT=%d UNKNOWN=%d OK=%d"
        % tuple(counts[s] for s in ORDER))
    return counts


def run(args, out=print, runner=None):
    try:
        spec = load_cr(args.cr)
        extra = dict(kv.split("=", 1) for kv in (args.set_version or []))
        uni = load_universe(args.pins, spec, extra, gate.load_chart_deps(os.path.join(_ROOT, gate.CHART)))
        defaults = load_defaults(args.schema)
    except (OSError, ValueError, KeyError, yaml.YAMLError, json.JSONDecodeError) as e:
        out("check-effective-floors: cannot read input: %s" % e)
        return 2
    comps = [c for c in (args.components or "").split(",") if c] or None
    results, stats = evaluate(uni, spec.get("features") or {}, defaults, args.charts_cache,
                              args.offline, comps, runner)
    counts = report(results, stats, out)
    if stats["floors"] == 0:
        out("check-effective-floors: FAIL -- 0 floors discovered. That is a broken run (nothing "
            "read, or --components excluded every declaring chart), not a clean cluster.")
        return 1
    if counts["VIOLATED-LIVE"] or (args.strict and counts["UNKNOWN"]):
        out("check-effective-floors: FAIL")
        return 1
    out("check-effective-floors: no VIOLATED-LIVE floor")
    return 0


# ----------------------------------------------------------------------------------------------
def self_test():
    bad = []

    def ok(label, cond):
        print("%s  %s" % ("ok  " if cond else "FAIL", label))
        if not cond:
            bad.append(label)

    ok("1.8.9 < 1.8.172 (numeric, not string)", cmp_v("1.8.9", "1.8.172") < 0
       and satisfies("1.8.172", ">= 1.8.9") and not satisfies("1.8.9", ">= 1.8.172"))
    ok("operators > == ~ ^ and comma-AND",
       satisfies("1.8.10", "> 1.8.9") and not satisfies("1.8.9", "> 1.8.9")
       and satisfies("1.8.9", "== 1.8.9") and satisfies("1.8.30", "~1.8.2")
       and not satisfies("1.9.0", "~1.8.2") and satisfies("1.9.0", "^1.8.2")
       and not satisfies("2.0.0", "^1.8.2") and not satisfies("0.3.0", "^0.2.3")
       and satisfies("0.2.9", "^0.2.3") and satisfies("1.5.0", ">= 1.0.0, != 1.4.0")
       and not satisfies("1.4.0", ">= 1.0.0, != 1.4.0"))
    # Ordering the old comparator (packaging.Version, else a tuple that dropped the pre-release)
    # got WRONG: PEP 440 reads `+build` as a LOCAL version that sorts ABOVE the release, but semver
    # 11 says build metadata is not precedence; and `-alpha` vs `-1` / `-rc.1` vs `-rc.1.1` are not
    # PEP 440 shapes at all. Real-pin pairs are guards: they were always right.
    ok("semver precedence: +build ignored, numeric id < alphanumeric id, longer id list is higher",
       cmp_v("1.8.192+b.5", "1.8.192") == 0              # OLD: 1
       and satisfies("1.8.192+b.5", "<= 1.8.192")        # OLD: False
       and cmp_v("1.0.0-alpha", "1.0.0-1") == 1          # OLD: -1
       and cmp_v("1.0.0-rc.1", "1.0.0-rc.1.1") == -1     # OLD: raised ValueError
       and cmp_v("1.0.0-rc.9", "1.0.0-rc.10") == -1
       and cmp_v("1.8.192-rc.1", "1.8.192") == -1)
    ok("real pin pairs stay numeric: 0.7.4 < 0.7.11, 0.1.9 < 0.1.11, 1.8.9 < 1.8.195; short floors pad",
       cmp_v("0.7.4", "0.7.11") < 0 and cmp_v("0.1.9", "0.1.11") < 0 and cmp_v("1.8.9", "1.8.195") < 0
       and satisfies("1.8.9", ">= 1.8") and satisfies("1.9.0", ">= 1") and not satisfies("0.9.9", ">= 1"))
    try:
        satisfies("1.0.0", "garbage"); unp = False
    except ValueError:
        unp = True
    ok("unparseable constraint raises (-> UNKNOWN, never a pass)", unp)

    def scenario(dep_cr, dep_pin, feat_cr, ann="'>= 1.8.183'", floors_anywhere=True, dep_name="crd"):
        td = tempfile.mkdtemp(prefix="floors-selftest-")
        pins = {"components": [
            {"name": "page", "version": "1.0.0", "feature": "pagefeat", "kind": "P", "tier": "x"},
            {"name": "crd", "version": dep_pin, "feature": "base", "kind": "C", "tier": "x"},
            {"name": "plain", "version": "2.0.0", "feature": "base", "kind": "Q", "tier": "x"}]}
        yaml.safe_dump(pins, open(td + "/pins.yaml", "w"))
        comps = [{"name": "crd", "version": dep_cr}] if dep_cr else []
        json.dump({"kind": "List", "items": [{"spec": {"components": comps, "features": feat_cr}}]},
                  open(td + "/cr.json", "w"))
        json.dump({"properties": {"features": {"properties": {
            "base": {"default": True}, "pagefeat": {"default": False}}}}}, open(td + "/schema.json", "w"))
        os.makedirs(td + "/cache")
        a = ("annotations:\n  krateo.io/requires-%s: %s\n  krateo.io/requires-%s-reason: why it matters\n" % (dep_name, ann, dep_name)
             if floors_anywhere else "")
        open(td + "/cache/page-1.0.0.yaml", "w").write("name: page\nversion: 1.0.0\n" + a)
        open(td + "/cache/plain-2.0.0.yaml", "w").write("name: plain\nversion: 2.0.0\n")  # no annotations
        open(td + "/cache/crd-%s.yaml" % (dep_cr or dep_pin), "w").write("name: crd\nversion: x\n")
        ns = argparse.Namespace(pins=td + "/pins.yaml", cr=td + "/cr.json", schema=td + "/schema.json",
                                charts_cache=td + "/cache", components="page,plain", offline=True,
                                strict=False, set_version=None)
        lines = []
        rc = run(ns, out=lines.append)
        return rc, "\n".join(lines)

    rc, o = scenario(None, "1.8.200", {})
    ok("satisfied floor -> OK, exit 0", rc == 0 and "OK=1" in o and "VIOLATED-LIVE=0" in o)
    rc, o = scenario("1.8.172", "1.8.200", {"pagefeat": False})
    ok("CR override violates while the PIN satisfies it -> VIOLATED (the point)",
       "VIOLATED-LATENT=1" in o and "effective 1.8.172" in o and "pin 1.8.200" in o)
    ok("same, feature off -> VIOLATED-LATENT, exit 0", rc == 0 and "VIOLATED-LIVE=0" in o
       and "reason: why it matters" in o)
    rc, o = scenario("1.8.172", "1.8.200", {})
    ok("feature unset in CR falls to schema default (off) -> LATENT", rc == 0 and "VIOLATED-LATENT=1" in o)
    rc, o = scenario("1.8.172", "1.8.200", {"pagefeat": True})
    ok("same, feature on -> VIOLATED-LIVE, exit non-zero", rc == 1 and "VIOLATED-LIVE=1" in o)
    rc, o = scenario("1.8.9", "1.8.9", {"pagefeat": True}, ann="'>= 1.8.172'")
    ok("1.8.9 vs floor 1.8.172 end to end -> VIOLATED-LIVE", rc == 1 and "VIOLATED-LIVE=1" in o)
    # a chart with no requires-* annotations, next to one that has floors: no error, no UNKNOWN
    rc, o = scenario("1.8.172", "1.8.200", {"pagefeat": True})
    ok("chart with no requires-* annotations (plain) -> not an error, not UNKNOWN",
       "UNKNOWN=0" in o and "2 chart(s) read" in o and "1 floor(s) discovered" in o)
    rc, o = scenario(None, "1.8.200", {}, floors_anywhere=False)
    ok("positive control: 0 floors discovered FAILS the run", rc == 1 and "0 floors discovered" in o)
    rc, o = scenario(None, "1.8.200", {}, ann="'>= 1.0.0'", dep_name="ghost-dep")
    ok("floor naming a component in neither pins nor CR -> UNKNOWN, exit 0, not OK",
       "UNKNOWN=1" in o and "OK=0" in o and rc == 0)
    base = {"a": dict(name="a", version="1.0.0", _pin="1.0.0", _src="pins", feature=None)}
    tdb = tempfile.mkdtemp(prefix="floors-selftest-")
    open(tdb + "/a-1.0.0.yaml", "w").write("name: a\nannotations:\n  krateo.io/requires-boot: '>= 2.0.0'\n")
    u = dict(base, boot={"name": "boot", "version": None, "_pin": None, "_src": "Chart.yaml dep",
                         "_hint": "2.5.0", "feature": None})
    res, _ = evaluate(u, {}, {}, tdb, True)
    ok("target not derivable from the CR (bootstrap dep) -> UNKNOWN naming --set-version, not OK",
       res[0]["state"] == "UNKNOWN" and "--set-version boot=" in res[0]["why"])
    u["boot"] = dict(u["boot"], version="1.9.0", _src="--set-version")
    res, _ = evaluate(u, {}, {}, tdb, True)
    ok("--set-version supplies the live version and is evaluated (1.9.0 < 2.0.0 -> LIVE)",
       res[0]["state"] == "VIOLATED-LIVE")
    td = tempfile.mkdtemp(prefix="floors-selftest-")
    res, st = evaluate({"ghost": dict(name="ghost", version="9.9.9", _pin="9.9.9", _src="pins")},
                       {}, {}, td, True)
    ok("unreadable chart (cache miss, offline) -> UNKNOWN, not a false pass",
       res[0]["state"] == "UNKNOWN" and st["floors"] == 0)
    res, st = evaluate({"ghost": dict(name="ghost", version="9.9.9", _pin="9.9.9", _src="pins")},
                       {}, {}, td, False, runner=lambda e: ("", 1, "pull denied"))
    ok("pull failure is UNKNOWN and is NOT cached as 'no floors'",
       res[0]["state"] == "UNKNOWN" and not os.path.exists(td + "/ghost-9.9.9.yaml"))
    calls = []
    res, st = evaluate({"c": dict(name="c", version="1.0.0", _pin="1.0.0", _src="pins")}, {}, {}, td, False,
                       runner=lambda e: (calls.append(1) or "name: c\nversion: 1.0.0\n", 0, ""))
    evaluate({"c": dict(name="c", version="1.0.0", _pin="1.0.0", _src="pins")}, {}, {}, td, False,
             runner=lambda e: (calls.append(1) or "", 0, ""))
    ok("cache by name-version: second run does not re-pull", len(calls) == 1)
    print("check-effective-floors self-test: %s" % ("OK" if not bad else "FAIL %s" % bad))
    return 1 if bad else 0


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--pins", default=os.path.join(_ROOT, "chart/files/component-pins.yaml"))
    ap.add_argument("--cr")
    ap.add_argument("--charts-cache")
    ap.add_argument("--schema", default=os.path.join(_ROOT, "chart/values.schema.json"))
    ap.add_argument("--components")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--set-version", action="append", metavar="NAME=VERSION",
                    help="live version of a component the CR cannot tell us (e.g. core-provider, a "
                         "Chart.yaml bootstrap dependency); repeatable")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args(argv)
    if a.self_test:
        return self_test()
    if not a.cr or not a.charts_cache:
        ap.error("--cr and --charts-cache are required")
    return run(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
