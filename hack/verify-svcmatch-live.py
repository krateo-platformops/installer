#!/usr/bin/env python3
"""verify-svcmatch-live.py -- check every pin's `svcMatch` against the LIVE Services on a cluster.

BY HAND, NOT CI. This needs a live cluster, so it lives in hack/ and is deliberately NOT a
.github/scripts gate: a gate that needs a cluster fails closed (or is skipped) in an environment
that has none. `helm template` disables `lookup`, so no render-time gate can see live Services.
check-platform-routes.py and check-intake-route.py take svcMatch as FIXTURE input and assert on
the rendered routes; they prove the derivation works GIVEN a value, never that the value names a
Service that exists. This tool asks that question. Only --self-test is cluster-free.

READ-ONLY. The only cluster call is `kubectl get services -n <ns> -o json`. No apply, patch,
edit, label, delete. The context is a required argument; nothing is hardcoded, and
current-context is never read or changed.

WHY CLASSIFY. chart/templates/_helpers.tpl `inst.svcname` takes an EXACT name match first and
otherwise the FIRST Service (API order, i.e. alphabetical) whose name CONTAINS the svcMatch
string (sprig `contains`, not starts-with). So a svcMatch whose exact Service is missing silently
resolves to a different Service -- e.g. identity-lifecycle-intake -> identity-lifecycle-intake-metrics
(port 9090): a 200 from the wrong handler, worse than a 404. Classes:

  EXACT      a Service of exactly that name exists, no other Service name contains it   ok
  AMBIGUOUS  exact exists AND other Services' names contain it: correct today, becomes
             PREFIX the moment the exact Service is deleted/renamed                       WARN
  PREFIX     no exact, >=1 Service name contains it: the chart would silently bind the
             first one                                                                    ERROR
  ABSENT     neither                                                                      ERROR

Candidates are every OTHER Service whose name contains the svcMatch, labelled `prefix` (name
starts with it) or `infix`, with type and ports; a port 9090 or a port named *metrics* is
flagged. The Service the chart would pick if the exact one vanished is marked WINNER.

EXACT WINS. inst.svcname returns the exact Service whenever it exists, so AMBIGUOUS is NOT a live
fault: it is correct today and one deletion from silently wrong. The marker
WOULD-BIND-IF-EXACT-GONE names what the chart would bind AFTER that deletion, not what it binds now.

METRICS-SIBLING HAZARD, WHERE IT CAN AND CANNOT BITE. For identity-lifecycle the hazard
(identity-lifecycle-intake-metrics, 9090, bound to a browser route) is THEORETICAL: its chart
renders `<name>-intake` (80) and `<name>-intake-metrics` (9090) under ONE guard
(`.enabled && .intake.enabled`), so -metrics cannot exist without the exact Service and the
fallback can never fire.
PROVENANCE: this chart fact is RELAYED, not measured in this repo -- a per-document parse of the
pulled identity-lifecycle charts 0.6.3 and 0.6.4 (templates/intake.yaml; 0.6.3 -> 0.6.4 changed
Chart.yaml and values.yaml only), relayed 2026-12-05. The relayer had earlier misread this same
file via a truncated grep, so re-verify before relying on it. ABSENT there means only that the intake is disabled. The METRICS PORT
flag is real for a component whose exact and sibling Services can diverge (separately guarded or
hand-created); read it as "could bite if they diverge", not "is biting".

Namespace: a component's own `namespace` pin key if it declares one, else --namespace (default
krateo-system = values.yaml namespaces.krateo, which is where inst.svcname looks).

A component whose `feature` is off on the cluster legitimately has no Service and reads ABSENT;
the feature is printed so you can tell. Read the row, not just the exit code.

POSITIVE CONTROL. Every namespace queried must return >=1 Service (the count is printed). An
empty list or a failed kubectl call is exit 2 WITHHELD, never "0 problems".

EXIT  0 no ABSENT/PREFIX (AMBIGUOUS reported; --strict makes it exit 3)
      2 WITHHELD: kubectl failed / zero Services / no svcMatch pins found (nothing compared)
      3 an ABSENT or PREFIX (or AMBIGUOUS with --strict)

USAGE
  verify-svcmatch-live.py --context <ctx> [--pins chart/files/component-pins.yaml]
                          [--namespace krateo-system] [--strict] [--json]
  verify-svcmatch-live.py --self-test
"""
import argparse
import json
import subprocess
import sys

import yaml

METRICS_PORTS = {9090}
# Annotation only (never changes a class): results documented as intended in the chart.
KNOWN_GOOD = {"sse-proxy": "KNOWN-GOOD: resolves via the contains fallback by design (_helpers.tpl "
                           "~L2209, measured on 057); not a finding"}


def classify(svc_match, names):
    """-> (cls, exact_present, candidates). candidates = other names CONTAINING svc_match, sorted
    (API order is alphabetical, so index 0 is the one inst.svcname's contains-branch would bind)."""
    exact = svc_match in names
    cands = sorted(n for n in names if n != svc_match and svc_match in n)
    if exact and cands:
        cls = "AMBIGUOUS"
    elif exact:
        cls = "EXACT"
    elif cands:
        cls = "PREFIX"
    else:
        cls = "ABSENT"
    return cls, exact, cands


def load_svcmatch(pins_path):
    with open(pins_path) as fh:
        comps = yaml.safe_load(fh)["components"]
    return [c for c in comps if c.get("svcMatch")]


def describe(svc):
    ports = [(p.get("name", ""), p.get("port")) for p in svc.get("spec", {}).get("ports", [])]
    flag = any(p in METRICS_PORTS or "metric" in (n or "") for n, p in ports)
    return {"type": svc.get("spec", {}).get("type", ""), "ports": ports, "metrics": flag}


def fetch_services(ctx, ns):
    r = subprocess.run(["kubectl", "--context", ctx, "get", "services", "-n", ns, "-o", "json"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.stderr.write("kubectl failed (rc=%d) for ns %s:\n%s\n" % (r.returncode, ns, r.stderr))
        return None
    return json.loads(r.stdout)["items"]


def fmt_ports(d):
    s = ",".join("%s:%s" % (n or "-", p) for n, p in d["ports"])
    return "%s [%s]%s" % (d["type"], s, "  <-- METRICS PORT" if d["metrics"] else "")


def run(args):
    comps = load_svcmatch(args.pins)
    if not comps:
        print("WITHHELD: no component with svcMatch found in %s" % args.pins)
        return 2
    print("svcMatch pins found in %s: %d" % (args.pins, len(comps)))
    print("rule: inst.svcname = EXACT WINS, else first Service whose name CONTAINS the svcMatch.\n"
          "AMBIGUOUS = correct today, latent; WOULD-BIND-IF-EXACT-GONE is NOT what binds now.")
    cache, rows, bad = {}, [], False
    for c in comps:
        ns = c.get("namespace") or args.namespace
        if ns not in cache:
            items = fetch_services(args.context, ns)
            if not items:
                print("WITHHELD: positive control failed -- namespace %s returned %s Services"
                      % (ns, "no" if items is not None else "an error instead of"))
                return 2
            cache[ns] = {i["metadata"]["name"]: i for i in items}
            print("positive control: namespace %s lists %d Services" % (ns, len(cache[ns])))
        svcs = cache[ns]
        cls, exact, cands = classify(c["svcMatch"], set(svcs))
        rows.append((c, ns, cls, exact, cands, svcs))
    for c, ns, cls, exact, cands, svcs in rows:
        print("\n%-9s %s  (component %s, feature %s, ns %s)" %
              (cls, c["svcMatch"], c["name"], c.get("feature", "-"), ns))
        if exact:
            print("    exact:     %s" % fmt_ports(describe(svcs[c["svcMatch"]])))
        if c["svcMatch"] in KNOWN_GOOD and cls == "PREFIX":
            print("    note:      %s" % KNOWN_GOOD[c["svcMatch"]])
        for i, n in enumerate(cands):
            kind = "prefix" if n.startswith(c["svcMatch"]) else "infix"
            win = " WOULD-BIND-IF-EXACT-GONE" if i == 0 else ""
            print("    candidate: %s (%s)%s %s" % (n, kind, win, fmt_ports(describe(svcs[n]))))
        if cls in ("ABSENT", "PREFIX") or (cls == "AMBIGUOUS" and args.strict):
            bad = True
    tally = {}
    for r in rows:
        tally[r[2]] = tally.get(r[2], 0) + 1
    print("\nSUMMARY: %s  (total %d)" % (", ".join("%s=%d" % kv for kv in sorted(tally.items())), len(rows)))
    if args.json:
        print(json.dumps([{"component": r[0]["name"], "svcMatch": r[0]["svcMatch"], "ns": r[1],
                           "class": r[2], "candidates": r[4]} for r in rows], indent=1))
    return 3 if bad else 0


# ---------------------------------------------------------------- self-test
def _cases():
    # (svcMatch, live names, expected class, expected candidates)
    return [
        ("authn", {"authn", "frontend"}, "EXACT", []),
        ("identity-lifecycle-intake", {"identity-lifecycle-intake", "identity-lifecycle-intake-metrics"},
         "AMBIGUOUS", ["identity-lifecycle-intake-metrics"]),
        ("identity-lifecycle-intake", {"identity-lifecycle-intake-metrics"},
         "PREFIX", ["identity-lifecycle-intake-metrics"]),
        ("snowplow", {"authn", "frontend"}, "ABSENT", []),
        ("keycloak-service", {"my-keycloak-service-x"}, "PREFIX", ["my-keycloak-service-x"]),  # infix
        ("a", {"a", "a1", "a2"}, "AMBIGUOUS", ["a1", "a2"]),
        ("x", set(), "ABSENT", []),
    ]


def _mutants():
    def m_prefix_is_exact(s, names):  # "found something" -> EXACT
        c, e, k = classify(s, names)
        return ("EXACT" if c == "PREFIX" else c), e, k
    def m_ambiguous_is_exact(s, names):
        c, e, k = classify(s, names)
        return ("EXACT" if c == "AMBIGUOUS" else c), e, k
    def m_ignores_exact(s, names):
        c, e, k = classify(s, names)
        return ("PREFIX" if c == "AMBIGUOUS" else c), e, k
    def m_absent_ok(s, names):
        c, e, k = classify(s, names)
        return ("EXACT" if c == "ABSENT" else c), e, k
    def m_startswith_only(s, names):  # drops infix: diverges from inst.svcname's contains
        k = sorted(n for n in names if n != s and n.startswith(s))
        e = s in names
        return ("AMBIGUOUS" if e and k else "EXACT" if e else "PREFIX" if k else "ABSENT"), e, k
    def m_no_exclude_self(s, names):  # exact name counted as its own candidate
        k = sorted(n for n in names if s in n)
        e = s in names
        return ("AMBIGUOUS" if e and k else "EXACT" if e else "PREFIX" if k else "ABSENT"), e, k
    return {"PREFIX->EXACT": m_prefix_is_exact, "AMBIGUOUS->EXACT": m_ambiguous_is_exact,
            "AMBIGUOUS->PREFIX": m_ignores_exact, "ABSENT->EXACT": m_absent_ok,
            "startswith-only (drops infix)": m_startswith_only,
            "self counted as candidate": m_no_exclude_self}


def _check(fn):
    fails = []
    for s, names, cls, cands in _cases():
        got = fn(s, names)
        if got[0] != cls or got[2] != cands:
            fails.append((s, cls, got[0]))
    return fails


def self_test():
    ok = True
    fails = _check(classify)
    print("real classifier: %d/%d cases pass" % (len(_cases()) - len(fails), len(_cases())))
    ok &= not fails
    for name, fn in _mutants().items():
        f = _check(fn)
        print("mutant %-32s caught by %d case(s): %s" % (name, len(f), "OK" if f else "NOT CAUGHT"))
        ok &= bool(f)
    # describe(): the metrics flag must fire on 9090 and not on 8080 (positive + negative)
    d1 = describe({"spec": {"type": "ClusterIP", "ports": [{"name": "http", "port": 9090}]}})
    d2 = describe({"spec": {"type": "ClusterIP", "ports": [{"name": "http", "port": 8080}]}})
    d3 = describe({"spec": {"type": "ClusterIP", "ports": [{"name": "metrics", "port": 8081}]}})
    flag_ok = d1["metrics"] and not d2["metrics"] and d3["metrics"]
    print("metrics-port flag: %s" % ("OK" if flag_ok else "FAIL"))
    ok &= flag_ok
    print("SELF-TEST %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--context")
    ap.add_argument("--pins", default="chart/files/component-pins.yaml")
    ap.add_argument("--namespace", default="krateo-system")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not a.context:
        ap.error("--context is required (never relies on current-context)")
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
