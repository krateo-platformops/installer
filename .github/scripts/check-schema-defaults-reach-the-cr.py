#!/usr/bin/env python3
"""CI guard: a `default:` in chart/values.schema.json that does not reach the Installer CR must not change what
this chart renders.

THE FAULT THIS CATCHES. core-provider builds the composition CRD from values.yaml, not from the schema
(core-provider#686, since 2.13.137): a schema `default:` reaches the Installer object ONLY when values.yaml has
the same key. 126 of the schema's defaults therefore never arrive. For nearly all of them that is harmless,
because the component's own chart carries the same default. It is dangerous where one of OUR templates reads
the leaf from .Values: componentValues.break-glass.certGroupPrefix and .credentialsNamespace are read by
inst.breakGlass, which REFUSES the render when they are empty, and the only place that gave them a value was
the schema. Every fresh install with features.breakGlass was refused, and nothing in CI saw it, because the
render gate supplied both leaves by hand ("helm applies no schema default, an apiserver does"; the apiserver
does not either).

WHAT THIS DOES. It renders the chart in composition mode (bootstrap.coreProvider.enabled=false) with every
pinned component live (a CRD and a Ready Composition for each, built from component-pins.min.yaml) and every
feature on, under three exposure shapes (LoadBalancer, Gateway host, Gateway path with the edge), twice:
  NODEF  exactly what a fresh install carries: values.yaml, plus the inputs an operator MUST supply (the
         installer refuses without them on purpose: break-glass scopes, external-dns owner, otel destinations,
         the internalTls namespaces);
  ALLDEF the same, plus every schema default values.yaml does not carry.
The two must be the same. A refusal in NODEF, or any object that differs once the injected leaves are removed
from their own component's spec, means a template reads a default that never arrives. Each feature is also
switched on ALONE, in NODEF, and must render. On failure the path is named, with the template lines that
mention its leaf.

WHAT IT CANNOT SEE, stated rather than discovered: a read in a branch none of the three shapes exercises; a
read whose result is identical for the absent and the injected value (that is the point: a template WITH a
fallback equal to the schema default is correct, and is not flagged); and the Installer CR's upgrade path,
which patches from the live CR instead of building one. Secrets are skipped (their data is random).

FIX, when it fires: put the key in values.yaml with the schema's value, unless a template asks "is it set?"
about that leaf (hasKey, `if not`), in which case a value in values.yaml changes the question being asked:
then give the template its own fallback instead.

--self-test runs two falsifiers on a scratch copy and requires both to be found:
  A. values.yaml without the two break-glass leaves  -> the break-glass refusal, both paths named;
  B. a template patched to read a dropped default silently -> the difference, the path named.
"""
import copy
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

KUBE = "1.36.0"
SKIP_TEMPLATES = {"ordered-teardown.yaml", "post-delete-cleanup.yaml", "bootstrap-teardown.yaml"}

# Inputs the installer REFUSES to default (an operator must choose them). Present in every case.
OPERATOR_INPUTS = {
    "componentValues.break-glass.scopes": [{"name": "viewer", "clusterRole": "view"}],
    "componentValues.external-dns.external-dns.txtOwnerId": "krateo-ci",
    "componentValues.external-dns.external-dns.domainFilters": ["example.test"],
    "componentValues.otel-collector-export.destinations": [{"name": "primary", "endpoint": "https://otlp.example.com:4318"}],
    # the probe's network policy needs the API server's address, which differs per cluster: no fallback exists (feature-dependencies.yaml)
    "componentValues.krateo-certificate-probe.networkPolicy.apiServerCidrs": ["203.0.113.10/32"],
    # same for the postgres backup check: it reads the Cluster objects from the API server (feature-dependencies.yaml, features.postgresBackupCheck)
    "componentValues.krateo-postgres-backup-check.networkPolicy.apiServerCidrs": ["203.0.113.10/32"],
    "internalTls.certManagerNamespace": "cert-manager",
    "componentValues.internal-ca-bundle.target.namespaces": ["krateo-system"],
}
GW = {"exposure.type": "Gateway", "exposure.baseDomain": "cmp.krateo.dev", "exposure.gatewayRef.name": "krateo-gateway"}
EDGE = {"exposure.edge.enabled": True, "exposure.edge.gatewayClassName": "agentgateway",
        "exposure.edge.certificate.issuerRef.name": "letsencrypt"}
# A feature that cannot render without another one, because the installer refuses the combination on purpose:
# identity-lifecycle needs the keycloak realm component that renders the Configuration it points at.
COMPANIONS = {"identityLifecycle": ["keycloak"]}
VARIANTS = {
    "lb": {},
    "gwhost": dict(GW),
    "gwpath": {**GW, "exposure.gatewayMode": "path", **EDGE},
}


class NoAlias(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def say(m):
    print(m, flush=True)


# ---------------------------------------------------------------- which schema defaults do not arrive
def dropped_defaults(chart):
    """Maximal paths (no ancestor in the list) whose schema default values.yaml does not carry.
    Same rule as cp-helpers/schema-defaults.py: a key absent from values.yaml is dropped; list items and
    additionalProperties are skipped (a default inside a list never materialises either way)."""
    schema = json.load(open(chart + "/values.schema.json"))
    values = yaml.safe_load(open(chart + "/values.yaml")) or {}
    MISSING = object()
    out = {}

    def deref(n):
        seen = set()
        while isinstance(n, dict) and "$ref" in n and n["$ref"].startswith("#/") and n["$ref"] not in seen:
            seen.add(n["$ref"])
            t = schema
            for p in n["$ref"][2:].split("/"):
                t = t[p.replace("~1", "/").replace("~0", "~")]
            n = {**t, **{k: x for k, x in n.items() if k != "$ref"}}
        return n

    def walk(n, val, path, depth=0):
        n = deref(n)
        if not isinstance(n, dict) or depth > 40:
            return
        if val is None:
            val = MISSING
        if "default" in n and path and val is MISSING:
            out[path] = n["default"]
        for k, c in (n.get("properties") or {}).items():
            walk(c, val.get(k, MISSING) if isinstance(val, dict) else MISSING, (path + "." if path else "") + k, depth + 1)

    walk(schema, values, "")
    # keep maximal paths only: a parent's default object already carries its children's
    keep = {p: d for p, d in out.items() if not any(p != q and p.startswith(q + ".") for q in out)}
    return keep


# ---------------------------------------------------------------- the all-live fixture
def fixture(chart):
    pins = yaml.safe_load(open(chart + "/files/component-pins.min.yaml"))["components"]
    groups = sorted({g for c in pins for g in (c.get("requiresApiGroups") or [])})
    scheme = {"apiextensions.k8s.io/v1/CustomResourceDefinition": {
        "gvr": {"version": "v1", "group": "apiextensions.k8s.io", "resource": "customresourcedefinitions"}}}
    objs = []
    for k, r, ns in (("Service", "services", True), ("Secret", "secrets", True), ("ConfigMap", "configmaps", True),
                     ("Namespace", "namespaces", False), ("Node", "nodes", False)):
        scheme["v1/" + k] = {"gvr": {"version": "v1", "resource": r}, "namespaced": ns}
        m = {"name": "zz-dummy"}
        if ns:
            m["namespace"] = "krateo-system"
        objs.append({"apiVersion": "v1", "kind": k, "metadata": m})
    for c in pins:
        ver = "v" + str(c["version"]).replace(".", "-")
        kind = c["kind"]
        plural = kind.lower() + "s"
        scheme["composition.krateo.io/%s/%s" % (ver, kind)] = {
            "gvr": {"group": "composition.krateo.io", "version": ver, "resource": plural}, "namespaced": True}
        objs.append({"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
                     "metadata": {"name": plural + ".composition.krateo.io"},
                     "spec": {"group": "composition.krateo.io", "names": {"kind": kind},
                              "versions": [{"name": ver, "served": True}]}})
        objs.append({"apiVersion": "composition.krateo.io/" + ver, "kind": kind,
                     "metadata": {"name": c["name"], "namespace": c.get("namespace") or "krateo-system"},
                     "status": {"conditions": [{"type": "Ready", "status": "True"}]}})
    for i, g in enumerate(groups):
        objs.append({"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
                     "metadata": {"name": "zzfake%d.%s" % (i, g)},
                     "spec": {"group": g, "names": {"kind": "Zz%d" % i}, "versions": [{"name": "v1", "served": True}]}})
    return {"scheme": scheme, "objects": objs}


def setpath(d, path, val):
    k = path.split(".")
    for x in k[:-1]:
        if not isinstance(d.get(x), dict):
            d[x] = {}
        d = d[x]
    d[k[-1]] = val


def case(name, sets, defaults, fx):
    """One helm-unittest case. defaults are laid down first, so an explicit set always wins."""
    tree = {}
    for p, v in sorted(defaults.items()):
        setpath(tree, p, copy.deepcopy(v))
    for p, v in sorted(sets.items()):
        setpath(tree, p, copy.deepcopy(v))
    return {"it": name, "set": tree, "kubernetesProvider": fx, "asserts": [{"matchSnapshot": {}}]}


def feature_names(chart):
    v = yaml.safe_load(open(chart + "/values.yaml"))
    return [f for f in v["features"] if f != "coreProvider"]


# ---------------------------------------------------------------- run helm-unittest, read the snapshots
def run_cases(work, cases, tag):
    chart = os.path.join(work, "chart")
    tmpl = sorted("templates/" + os.path.basename(f) for f in glob.glob(chart + "/templates/*.yaml")
                  if os.path.basename(f) not in SKIP_TEMPLATES)
    testfile = os.path.join(chart, "tests", "zz_%s_test.yaml" % tag)
    snapdir = os.path.join(chart, "tests", "__snapshot__")
    snap = os.path.join(snapdir, "zz_%s_test.yaml.snap" % tag)
    if os.path.exists(snap):
        os.remove(snap)
    results = {}
    # one case per run is the only way to keep a refusal from hiding the others, but a run per case is
    # slow: cases go in one suite, and a suite that fails is re-run case by case ONLY to find which failed.
    suite = {"suite": "zz " + tag, "templates": tmpl, "tests": cases}
    # no anchors: helm-unittest's YAML reader refuses a document with many aliases ("excessive aliasing"),
    # which a fixture shared by 100+ cases would be
    with open(testfile, "w") as fh:
        yaml.dump(suite, fh, Dumper=NoAlias, width=1000000)
    r = subprocess.run(["helm", "unittest", "-f", "tests/zz_%s_test.yaml" % tag, "chart"], cwd=work,
                       capture_output=True, text=True)
    out = (r.stdout or "") + (r.stderr or "")
    docs = {}
    if os.path.exists(snap):
        d = yaml.safe_load(open(snap)) or {}
        for k, v in d.items():
            items = v.items() if isinstance(v, dict) else enumerate(v)
            docs[k] = [yaml.safe_load(s) if isinstance(s, str) else s for _i, s in items]
    # per-case verdict: helm-unittest prints a block per failed case with the render error
    errors = {}
    cur = None
    for line in out.split("\n"):
        m = re.match(r"^\t- (.*)$", line)
        if m:
            cur = m.group(1).strip()
            continue
        if cur is not None and ("Error:" in line):
            errors.setdefault(cur, []).append(line.strip()[:400])
        if cur is not None and line.startswith("\t\t- asserts"):
            errors.setdefault(cur, []).append(line.strip()[:400])
    for c in cases:
        n = c["it"]
        if n in docs:
            results[n] = ("ok", docs[n])
        else:
            results[n] = ("fail", " | ".join(errors.get(n, ["no snapshot and no error captured"]))[:600])
    # helm-unittest prints a `Tests:` summary line whether cases passed or failed; its absence means it did not run
    if not re.search(r"^Tests:\s+.*\d+ total", out, flags=re.M):
        raise SystemExit("::error::helm-unittest produced no result:\n" + out[-1500:])
    return results


def strip_leaves(docs, dropped):
    rel = {}
    for p in dropped:
        if p.startswith("componentValues."):
            parts = p.split(".", 2)
            if len(parts) == 3:
                rel.setdefault(parts[1], []).append(parts[2].split("."))
    out = []
    for doc in copy.deepcopy(docs):
        if isinstance(doc, dict) and isinstance(doc.get("spec"), dict):
            sp = doc["spec"]
            for path in rel.get((doc.get("metadata") or {}).get("name"), []):
                d = sp
                for x in path[:-1]:
                    d = d.get(x) if isinstance(d, dict) else None
                    if d is None:
                        break
                if isinstance(d, dict):
                    d.pop(path[-1], None)

            def prune(x):
                if isinstance(x, dict):
                    for k in list(x):
                        prune(x[k])
                        if x[k] == {}:
                            x.pop(k)
            prune(sp)
        out.append(doc)
    return out


def doc_id(d):
    return (d.get("kind"), (d.get("metadata") or {}).get("name"), (d.get("metadata") or {}).get("namespace"))


def differences(a, b):
    """Object ids that differ between two renders, ignoring Secrets (random data)."""
    ia = {doc_id(d): d for d in a if isinstance(d, dict) and d.get("kind") != "Secret"}
    ib = {doc_id(d): d for d in b if isinstance(d, dict) and d.get("kind") != "Secret"}
    diff = []
    for k in sorted(set(ia) | set(ib), key=str):
        if ia.get(k) != ib.get(k):
            diff.append(k)
    return diff


def template_lines(chart, path):
    """Candidate template lines: those that mention the leaf as a quoted string or a .field and, when the
    path has a component, sit near the component's name. Printed to point a human, not as proof."""
    leaf = path.split(".")[-1]
    parent = path.split(".")[-2] if len(path.split(".")) > 1 else ""
    pat = re.compile(r'("%s"|\.%s\b)' % (re.escape(leaf), re.escape(leaf)))
    hits = []
    for f in sorted(glob.glob(chart + "/templates/*")):
        lines = open(f).read().split("\n")
        for i, l in enumerate(lines, 1):
            s = l.strip()
            if not pat.search(l) or s.startswith(("#", "{{/*", "{{- /*", "*")):
                continue
            ctx = " ".join(lines[max(0, i - 40):i + 3])
            if parent and ('"%s"' % parent not in ctx and ".%s" % parent not in ctx and "'%s'" % parent not in ctx):
                continue
            hits.append("%s:%d" % (os.path.relpath(f, chart), i))
    return hits[:4]


# ---------------------------------------------------------------- the check
def check(work, label, quick=False):
    """quick: ONE shape (lb) and no feature-alone cases. For the self-test's falsifiers only; the real run is never quick."""
    shapes = {"lb": VARIANTS["lb"]} if quick else VARIANTS
    chart = os.path.join(work, "chart")
    dropped = dropped_defaults(chart)
    fx = fixture(chart)
    feats = feature_names(chart)
    say("  %s: %d schema default(s) do not reach the CR (values.yaml lacks the key)" % (label, len(dropped)))

    def on(v):
        return {"features." + f: v for f in feats}

    cases = []
    for vn, vset in shapes.items():
        base = {**on(True), **OPERATOR_INPUTS, "bootstrap.coreProvider.enabled": False, **vset}
        cases.append(case("nodef-" + vn, base, {}, fx))
        cases.append(case("alldef-" + vn, base, dropped, fx))
    def alone_set(f):
        s = {**on(False), **OPERATOR_INPUTS, "bootstrap.coreProvider.enabled": False, "features." + f: True}
        for comp in COMPANIONS.get(f, []):
            s["features." + comp] = True
        return s

    for f in ([] if quick else feats):
        cases.append(case("alone-" + f, alone_set(f), {}, fx))
    res = run_cases(work, cases, "main")

    problems = []
    for vn in shapes:
        base = {**on(True), **OPERATOR_INPUTS, "bootstrap.coreProvider.enabled": False, **shapes[vn]}
        n, a = res["nodef-" + vn], res["alldef-" + vn]
        if a[0] != "ok":
            problems.append(("alldef-%s does not render, so this check cannot judge that shape: %s" % (vn, a[1]), None, base))
            continue
        if n[0] != "ok":
            problems.append(("REFUSED without the schema defaults (shape %s): %s" % (vn, n[1]), "refused", base))
            continue
        d = differences(strip_leaves(n[1], dropped), strip_leaves(a[1], dropped))
        if d:
            problems.append(("RENDERS DIFFERENTLY without the schema defaults (shape %s): %s" % (vn, d[:6]), "differs", base))
    for f in ([] if quick else feats):
        if res["alone-" + f][0] != "ok":
            problems.append(("features.%s alone does not render without the schema defaults: %s" % (f, res["alone-" + f][1]),
                             "refused", alone_set(f)))

    if not problems:
        say("  %s: no template reads a default that does not arrive (%d shapes, %d features alone)"
            % (label, len(shapes), 0 if quick else len(feats)))
        return [], set()

    # name the paths, by group testing so that it costs a handful of renders and not one per path.
    # A refusal: a default is NECESSARY if ALLDEF without it is refused; split the set in halves and keep
    # the halves whose removal brings the refusal back, down to single paths.
    # A silent difference: a default is GUILTY if injecting it alone changes NODEF; same halving.
    implicated = set()
    for i, (_m, kind_, base) in enumerate(problems):
        if kind_ not in ("refused", "differs"):
            continue
        paths = sorted(dropped)
        if kind_ == "refused":
            ref = run_cases(work, [case("all", base, dropped, fx)], "g%dall" % i)["all"]
            if ref[0] != "ok":
                continue  # the refusal stays with every default injected: not a default problem
            frontier = [paths]
            found = set()
            level = 0
            while frontier:
                tests, owners = [], []
                nxt = []
                for chunk in frontier:
                    if len(chunk) == 1:
                        found.add(chunk[0])
                        continue
                    h = len(chunk) // 2
                    for half in (chunk[:h], chunk[h:]):
                        tests.append(case("m%d" % len(tests), base, {q: v for q, v in dropped.items() if q not in half}, fx))
                        owners.append(half)
                if not tests:
                    break
                r2 = run_cases(work, tests, "g%dm%d" % (i, level))
                for t, half in zip(tests, owners):
                    if r2[t["it"]][0] != "ok":
                        nxt.append(half)
                frontier = nxt
                level += 1
            implicated |= found
        else:
            ref = run_cases(work, [case("none", base, {}, fx)], "g%dnone" % i)["none"]
            if ref[0] != "ok":
                continue
            frontier = [paths]
            found = set()
            level = 0
            while frontier:
                tests, owners, nxt = [], [], []
                for chunk in frontier:
                    if len(chunk) == 1:
                        found.add(chunk[0])
                        continue
                    h = len(chunk) // 2
                    for half in (chunk[:h], chunk[h:]):
                        tests.append(case("o%d" % len(tests), base, {q: dropped[q] for q in half}, fx))
                        owners.append(half)
                if not tests:
                    break
                r2 = run_cases(work, tests, "g%do%d" % (i, level))
                for t, half in zip(tests, owners):
                    got = r2[t["it"]]
                    if got[0] != "ok" or differences(strip_leaves(ref[1], {q: 1 for q in half}), strip_leaves(got[1], {q: 1 for q in half})):
                        nxt.append(half)
                frontier = nxt
                level += 1
            implicated |= found
    return problems, implicated


def report(chart, problems, implicated):
    for m, _k, _b in problems:
        say("::error::" + m)
    for p in sorted(implicated):
        say("::error::  schema default that never arrives and is read by a template: %s   (candidate template lines: %s)"
            % (p, ", ".join(template_lines(chart, p)) or "none found by name"))
    if problems:
        say("::error::Fix: add the key to chart/values.yaml with the schema's value. If a template asks whether it is SET "
            "(hasKey, `if not`), name the case instead: a value in values.yaml changes the question.")


def scratch(src):
    work = tempfile.mkdtemp(prefix="schema-defaults-")
    dest = os.path.join(work, "chart")
    shutil.copytree(src, dest)
    cy = os.path.join(dest, "Chart.yaml")
    t = open(cy).read()
    open(cy, "w").write(re.sub(r"^version: CHART_VERSION$", "version: 0.0.0", t, flags=re.M))
    return work


def have_plugin():
    r = subprocess.run(["helm", "plugin", "list"], capture_output=True, text=True)
    return "unittest" in (r.stdout or "")


def main():
    if not os.path.isfile("chart/Chart.yaml"):
        say("::error::run from the repo root")
        return 1
    if not have_plugin():
        say("::error::helm-unittest is not installed, so this check CANNOT run. FAILING rather than skipping.")
        return 1
    selftest = "--self-test" in sys.argv
    work = scratch("chart")
    try:
        problems, implicated = ([], set()) if selftest else check(work, "chart")
        if not selftest:
            report(os.path.join(work, "chart"), problems, implicated)
            if problems:
                return 1
            say("check-schema-defaults-reach-the-cr: OK")
            return 0
        # NOT run here: the clean full check, which the real run that follows in the workflow is. A self-test that
        # repeated it would double the time of every PR for no information. The falsifiers use ONE shape (quick).
        pass
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # ---- falsifier A: values.yaml without the break-glass leaves must be found, both paths named
    work = scratch("chart")
    try:
        vp = os.path.join(work, "chart", "values.yaml")
        v = yaml.safe_load(open(vp))
        removed = v["componentValues"].pop("break-glass", None)
        if removed is None:
            say("::error::self-test A: values.yaml has no componentValues.break-glass to remove, so the falsifier "
                "cannot be built (the fix was reverted, or the leaves moved)")
            return 1
        text = open(vp).read()
        # remove the block textually so comments stay valid; fall back to a dump
        new = re.sub(r"(?ms)^  break-glass:\n(?:    .*\n)+", "", text)
        open(vp, "w").write(new if new != text else yaml.safe_dump(v))
        problems, implicated = check(work, "falsifier A (no break-glass leaves)", quick=True)
        want = {"componentValues.break-glass.certGroupPrefix", "componentValues.break-glass.credentialsNamespace"}
        if not problems or not want <= implicated:
            say("::error::self-test A FAILED: expected the break-glass refusal with %s named; got problems=%d implicated=%s"
                % (sorted(want), len(problems), sorted(implicated)))
            return 1
        say("  falsifier A found: %s" % sorted(implicated))
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # ---- falsifier B: a template that silently reads a dropped default must be found
    work = scratch("chart")
    try:
        cp = os.path.join(work, "chart", "templates", "compositions.yaml")
        t = open(cp).read()
        anchor = '{{- if (eq $c.name "agentgateway-policies") }}\n{{- if not (hasKey $spec "subAgents") }}'
        probe = ('{{- if eq $c.name "portal" }}{{- $_ := set $spec "zzProbe" (toString (dig "portal" "enableAdminUser" "ABSENT" '
                 '(default dict $top.Values.componentValues))) }}{{- end }}\n')
        if anchor not in t:
            say("::error::self-test B: the anchor in compositions.yaml moved, so the falsifier cannot be built; update it")
            return 1
        open(cp, "w").write(t.replace(anchor, probe + anchor, 1))
        dropped = dropped_defaults(os.path.join(work, "chart"))
        if "componentValues.portal.enableAdminUser" not in dropped:
            say("::error::self-test B: componentValues.portal.enableAdminUser is no longer a dropped default; pick another probe")
            return 1
        problems, implicated = check(work, "falsifier B (silent read of portal.enableAdminUser)", quick=True)
        if "componentValues.portal.enableAdminUser" not in implicated:
            say("::error::self-test B FAILED: the silent read was not found; problems=%d implicated=%s"
                % (len(problems), sorted(implicated)))
            return 1
        say("  falsifier B found: %s" % sorted(implicated))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    say("check-schema-defaults-reach-the-cr --self-test: OK (both falsifiers found; the clean chart is the real run)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
