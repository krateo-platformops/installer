#!/usr/bin/env python3
"""check-override-removal.py -- did removing a spec.components `version` override LAND and TAKE EFFECT?

READ-ONLY. Every cluster call is `kubectl get` / `helm list`, each with an explicit --kube-context.

IT IS A BEFORE/AFTER INSTRUMENT. `generation` advancing only means something against the number it
advanced from, so a post-hoc run cannot work. Run --snapshot BEFORE the edit, --verify AFTER:

  check-override-removal.py --context CTX --component NAME --snapshot before.json
  ... edit the Installer CR ...
  check-override-removal.py --context CTX --component NAME --verify before.json \
      --mode echo                                   # override value EQUALS the pin
  check-override-removal.py --context CTX --component NAME --verify before.json \
      --mode version-move --expect-version 1.2.3    # override was BELOW the pin

--mode echo (nothing should re-render)
  MUST ADVANCE   Installer CR metadata.generation
  MUST REACH     Installer CR status.observedGeneration == the new generation
  MUST NOT MOVE  the component's CompositionDefinition metadata.generation
  MUST NOT MOVE  the component's helm release revision
  MUST NOT MOVE  the component's helm release chart version
  plus, for keycloak components (see KEYCLOAK ARMS), arms A and B below
--mode version-move (the component jumps to the pin)
  MUST ADVANCE   Installer CR metadata.generation
  MUST REACH     Installer CR status.observedGeneration == the new generation
  MUST ADVANCE   the component's CompositionDefinition metadata.generation
  MUST BE +1     the component's helm release revision, exactly one higher
  MUST BECOME    the component's helm release chart version == --expect-version

RESOLUTION. A component's name is not always its chart or release name. The chart is the CR entry's
`chart` (else its `name`); the helm release is the ONE release whose chart NAME (version suffix
stripped, so `keycloak` never matches `keycloak-operator-0.4.2`) equals it; the CompositionDefinition
is the ONE whose spec.chart.url basename equals it. Zero or several releases/CDs-with-ambiguity ->
REFUSE, never pick. A component with no CompositionDefinition (an upstream chart) has no CD arm:
that arm is NOT EXERCISED (3).

KEYCLOAK ARMS (echo mode only). A re-render that changes nothing in Helm can still restart pods,
because an annotation (checksum, restartedAt) can move without a Helm revision, so the helm arms
alone do not prove nothing happened. Active when the component name contains "keycloak" (override
with --keycloak-arms / --no-keycloak-arms; the SNAPSHOT records the choice and verify follows it).
  A  the operator Deployment (--operator-deployment, default keycloak-operator) did not roll:
       MUST NOT MOVE  its metadata.generation
       MUST NOT MOVE  its pod template hash (sha256 of spec.template AND the pods' pod-template-hash)
       MUST BE ZERO   pod restarts since the snapshot, read from the PODS (a replaced pod, whose
                      counter reset to 0, is a failure too -- it is a restart the counter hides)
  B  Keycloak itself did not restart (StatefulSets owned by a Keycloak CR):
       MUST NOT MOVE  every Keycloak CR's metadata.generation (set of CRs too)
       MUST BE EQUAL  each StatefulSet's status.updateRevision == status.currentRevision
       MUST BE UNCHANGED both revisions, against the snapshot
If an arm's objects are absent at the SNAPSHOT, that arm is NOT EXERCISED (3), never a pass.
A Deployment/pod/CR/StatefulSet list that cannot be read is a REFUSAL (2).

REFUSALS (2): unparsable snapshot; snapshot naming another cluster / CR uid / component; overwrite of
an existing snapshot without --force; a snapshot taken while the CR was mid-reconcile; unresolvable or
ambiguous release; unreachable cluster; observedGeneration lagging generation ("not yet observed,
re-run" -- a lag is NOT a failed removal). observedGeneration is read TWICE >=10s apart and the LATER
read must satisfy the arm. A release not in status `deployed` is a refusal too (mid-upgrade).

EXIT CODES (match the peer scripts): 0 pass, 1 fail, 2 refusal, 3 not-exercised. Precedence 2>1>3>0.
`--self-test` runs every arm against fixtures (no cluster) and exits non-zero unless EVERY case,
including the ones that must fail/refuse, returned the expected code.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

PASS, FAIL, REFUSE, NOTEX = "PASS", "FAIL", "REFUSE", "NOT-EXERCISED"
CODE = {PASS: 0, FAIL: 1, REFUSE: 2, NOTEX: 3}
MIN_SETTLE = 10
SCHEMA = 2


class Refusal(Exception):
    pass


def final_code(statuses):
    """Precedence 2 > 1 > 3 > 0."""
    codes = {CODE[s] for s in statuses}
    for c in (2, 1, 3):
        if c in codes:
            return c
    return 0


# ---------------------------------------------------------------- sources
class LiveSource:
    def __init__(self, ctx, ns, cr):
        self.ctx, self.ns, self.cr = ctx, ns, cr

    def _run(self, argv):
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Refusal("cannot run %s: %s" % (argv[0], e))
        if p.returncode != 0:
            raise Refusal("%s failed (rc %d): %s" % (" ".join(argv[:4]), p.returncode, p.stderr.strip()[:300]))
        try:
            return json.loads(p.stdout)
        except ValueError as e:
            raise Refusal("%s returned non-JSON: %s" % (argv[0], e))

    def _k(self, *a):
        return self._run(["kubectl", "--context", self.ctx, "--request-timeout=30s"] + list(a))

    def installer(self):
        return self._k("-n", self.ns, "get", "installer", self.cr, "-o", "json")

    def cds(self):
        return self._k("get", "compositiondefinitions.core.krateo.io", "-A", "-o", "json").get("items", [])

    def helm(self):
        return self._run(["helm", "--kube-context", self.ctx, "list", "-A", "--max", "1000", "-o", "json"])

    def _items(self, kind):
        return self._k("-n", self.ns, "get", kind, "-o", "json").get("items", [])

    def deployments(self):
        return self._items("deployments.apps")

    def pods(self):
        return self._items("pods")

    def statefulsets(self):
        return self._items("statefulsets.apps")

    def keycloaks(self):
        try:
            return self._items("keycloaks.k8s.keycloak.org")
        except Refusal as e:
            if "doesn't have a resource type" in str(e) or "no matches for kind" in str(e):
                return []  # the CRD is not installed: the CRs are genuinely absent
            raise


class FixtureSource:
    """installer: a dict, or a list of reads consumed in order (the last repeats)."""

    def __init__(self, fx):
        self.fx, self.n = fx, 0

    def installer(self):
        v = self.fx["installer"]
        if isinstance(v, list):
            r = v[min(self.n, len(v) - 1)]
            self.n += 1
            return r
        return v

    def cds(self):
        return self.fx["cds"]

    def helm(self):
        return self.fx["helm"]

    def _get(self, key):
        v = self.fx.get(key, [])
        if v == "UNREADABLE":
            raise Refusal("%s: kubectl get failed (fixture)" % key)
        return v

    def deployments(self):
        return self._get("deployments")

    def pods(self):
        return self._get("pods")

    def statefulsets(self):
        return self._get("statefulsets")

    def keycloaks(self):
        return self._get("keycloaks")


# ---------------------------------------------------------------- reading
CHART_RE = re.compile(r"^(?P<n>.+?)-(?P<v>v?\d+\.\d+\.\d+.*)$")


def split_chart(s):
    m = CHART_RE.match(s or "")
    if not m:
        raise Refusal("helm chart string %r has no name-version shape" % s)
    return m.group("n"), m.group("v")


def cr_view(cr):
    try:
        return {
            "uid": cr["metadata"]["uid"],
            "generation": int(cr["metadata"]["generation"]),
            "observedGeneration": int(cr.get("status", {}).get("observedGeneration", -1)),
        }
    except (KeyError, TypeError, ValueError) as e:
        raise Refusal("Installer CR lacks metadata.uid/generation: %r" % e)


def resolve(src, cr, component):
    """Return (chart, cd-or-None, release) or raise Refusal."""
    entries = [c for c in cr.get("spec", {}).get("components", []) if c.get("name") == component]
    if len(entries) != 1:
        raise Refusal("component %r matches %d spec.components entries (need exactly 1)" % (component, len(entries)))
    chart = entries[0].get("chart") or entries[0]["name"]
    rels = []
    for r in src.helm():
        try:
            n, v = split_chart(r["chart"])
        except Refusal:
            continue
        if n == chart:
            rels.append((r, v))
    if len(rels) != 1:
        raise Refusal("component %r -> chart %r resolves to %d helm releases (%s); refusing to pick"
                      % (component, chart, len(rels), ", ".join(r["name"] for r, _ in rels) or "none"))
    r, v = rels[0]
    if r.get("status") != "deployed":
        raise Refusal("release %s is %r, not deployed (mid-upgrade?) -- re-run" % (r["name"], r.get("status")))
    cds = [c for c in src.cds()
           if (c.get("spec", {}).get("chart", {}).get("url") or "").rstrip("/").rsplit("/", 1)[-1] == chart]
    if len(cds) > 1:
        raise Refusal("chart %r matches %d CompositionDefinitions; refusing to pick" % (chart, len(cds)))
    cd = None
    if cds:
        m = cds[0]["metadata"]
        cd = {"name": m["name"], "namespace": m.get("namespace", ""), "uid": m.get("uid", ""),
              "generation": int(m["generation"])}
    rel = {"name": r["name"], "namespace": r["namespace"], "revision": int(r["revision"]),
           "chart": chart, "chartVersion": v}
    return chart, cd, rel


# ---------------------------------------------------------------- keycloak arms
def kc_enabled(args):
    if args.keycloak_arms is not None:
        return args.keycloak_arms
    return "keycloak" in (args.component or "")


def tmpl_hash(dep):
    blob = json.dumps(dep.get("spec", {}).get("template", {}), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def kc_state(src, args):
    """What the keycloak arms compare. Absent objects are recorded as absent, not guessed."""
    deps = [d for d in src.deployments() if d["metadata"]["name"] == args.operator_deployment]
    dep, pods = None, {}
    if deps:
        d = deps[0]
        sel = d.get("spec", {}).get("selector", {}).get("matchLabels") or {}
        if not sel:
            raise Refusal("Deployment %s has no selector.matchLabels; cannot find its pods" % args.operator_deployment)
        hashes = set()
        for p in src.pods():
            lab = p["metadata"].get("labels", {})
            if all(lab.get(k) == v for k, v in sel.items()):
                st = p.get("status", {})
                n = sum(c.get("restartCount", 0) for c in st.get("containerStatuses", []) + st.get("initContainerStatuses", []))
                pods[p["metadata"]["name"]] = {"uid": p["metadata"].get("uid", ""), "restarts": n}
                hashes.add(lab.get("pod-template-hash", ""))
        dep = {"name": d["metadata"]["name"], "generation": int(d["metadata"]["generation"]),
               "templateHash": tmpl_hash(d), "podTemplateHashes": sorted(hashes)}
    crs = {c["metadata"]["name"]: int(c["metadata"]["generation"]) for c in src.keycloaks()}
    sts = {}
    for s in src.statefulsets():
        if any(o.get("kind") == "Keycloak" for o in s["metadata"].get("ownerReferences", [])):
            st = s.get("status", {})
            sts[s["metadata"]["name"]] = {"current": st.get("currentRevision"), "update": st.get("updateRevision")}
    return {"enabled": True, "deployment": dep, "pods": pods, "keycloaks": crs, "statefulsets": sts}


def kc_check_baseline(kc):
    for n, r in kc["statefulsets"].items():
        if not r["current"] or r["current"] != r["update"]:
            raise Refusal("baseline taken mid-restart: StatefulSet %s currentRevision %s != updateRevision %s -- wait and re-run"
                          % (n, r["current"], r["update"]))


def kc_arms(snap, live, arm):
    """Arms A and B. `arm(status, rule, detail)` records and prints."""
    sd, ld = snap["deployment"], live["deployment"]
    if sd is None:
        arm(NOTEX, "ARM A", "operator Deployment absent at the snapshot: not exercised")
    elif ld is None:
        arm(FAIL, "ARM A", "operator Deployment %s VANISHED since the snapshot" % sd["name"])
    else:
        arm(PASS if ld["generation"] == sd["generation"] else FAIL, "MUST NOT MOVE",
            "Deployment %s metadata.generation (%d -> %d)" % (sd["name"], sd["generation"], ld["generation"]))
        same = ld["templateHash"] == sd["templateHash"] and ld["podTemplateHashes"] == sd["podTemplateHashes"]
        arm(PASS if same else FAIL, "MUST NOT MOVE", "Deployment pod template hash (spec %s -> %s; pods %s -> %s)" % (
            sd["templateHash"], ld["templateHash"], ",".join(sd["podTemplateHashes"]), ",".join(ld["podTemplateHashes"])))
        bad = []
        for n, p in snap["pods"].items():
            q = live["pods"].get(n)
            if q is None or q["uid"] != p["uid"]:
                bad.append("%s replaced/gone" % n)
            elif q["restarts"] > p["restarts"]:
                bad.append("%s restarts %d -> %d" % (n, p["restarts"], q["restarts"]))
        bad += ["%s is a NEW pod" % n for n in live["pods"] if n not in snap["pods"]]
        if not snap["pods"]:
            arm(NOTEX, "MUST BE ZERO", "no pods of Deployment %s at the snapshot: restart arm not exercised" % sd["name"])
        else:
            arm(FAIL if bad else PASS, "MUST BE ZERO",
                "pod restarts since snapshot across %d pod(s)%s" % (len(snap["pods"]), (": " + "; ".join(bad)) if bad else ""))
    if not snap["keycloaks"]:
        arm(NOTEX, "ARM B", "no Keycloak CR at the snapshot: CR generation arm not exercised")
    else:
        sk, lk = snap["keycloaks"], live["keycloaks"]
        arm(PASS if sk == lk else FAIL, "MUST NOT MOVE", "Keycloak CR metadata.generation (%s -> %s)" % (
            json.dumps(sk, sort_keys=True), json.dumps(lk, sort_keys=True)))
    if not snap["statefulsets"]:
        arm(NOTEX, "ARM B", "no Keycloak StatefulSet at the snapshot: revision arms not exercised")
    else:
        ss, ls = snap["statefulsets"], live["statefulsets"]
        uneq = ["%s %s != %s" % (n, r["update"], r["current"]) for n, r in sorted(ls.items()) if r["update"] != r["current"] or not r["update"]]
        arm(FAIL if uneq or set(ls) != set(ss) else PASS, "MUST BE EQUAL",
            "StatefulSet updateRevision == currentRevision" + ((": " + "; ".join(uneq)) if uneq else "")
            + ("" if set(ls) == set(ss) else " (StatefulSet set changed: %s -> %s)" % (sorted(ss), sorted(ls))))
        arm(PASS if ss == ls else FAIL, "MUST BE UNCHANGED", "StatefulSet revisions vs snapshot (%s -> %s)" % (
            json.dumps(ss, sort_keys=True), json.dumps(ls, sort_keys=True)))


# ---------------------------------------------------------------- snapshot
def do_snapshot(args, src, out):
    path = args.snapshot
    if os.path.exists(path) and not args.force:
        raise Refusal("%s exists; refusing to overwrite a baseline (pass --force if you mean it)" % path)
    cr = src.installer()
    v = cr_view(cr)
    if v["observedGeneration"] != v["generation"]:
        raise Refusal("baseline taken mid-reconcile: generation %d, observedGeneration %d -- wait and re-run"
                      % (v["generation"], v["observedGeneration"]))
    chart, cd, rel = resolve(src, cr, args.component)
    kc = kc_state(src, args) if kc_enabled(args) else {"enabled": False}
    if kc["enabled"]:
        kc_check_baseline(kc)
    snap = {"schema": SCHEMA, "keycloak": kc, "context": args.context, "namespace": args.namespace, "crName": args.cr_name,
            "component": args.component, "entryVersion": [c for c in cr["spec"]["components"] if c.get("name") == args.component][0].get("version", "<absent>"),
            "taken": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cr": v, "chart": chart, "compositionDefinition": cd, "release": rel}
    body = json.dumps(snap, indent=2, sort_keys=True) + "\n"
    try:
        with open(path, "w" if args.force else "x") as fh:
            fh.write(body)
    except OSError as e:
        raise Refusal("cannot write %s: %s" % (path, e))
    out("snapshot written: %s" % path)
    out("  cluster %s  CR %s/%s uid %s  generation %d (observed %d)" % (
        args.context, args.namespace, args.cr_name, v["uid"], v["generation"], v["observedGeneration"]))
    out("  component %s -> chart %s" % (args.component, chart))
    out("  release %s/%s revision %d chart %s-%s" % (rel["namespace"], rel["name"], rel["revision"], chart, rel["chartVersion"]))
    out("  CompositionDefinition %s" % (("%s generation %d" % (cd["name"], cd["generation"])) if cd else "none (no CD arm)"))
    if kc["enabled"]:
        d = kc["deployment"]
        out("  keycloak arms ON: Deployment %s; %d pod(s) %s; Keycloak CRs %s; StatefulSets %s" % (
            ("%s generation %d" % (d["name"], d["generation"])) if d else "ABSENT (arm A not exercised)",
            len(kc["pods"]), json.dumps(kc["pods"], sort_keys=True), json.dumps(kc["keycloaks"], sort_keys=True),
            json.dumps(kc["statefulsets"], sort_keys=True) or "{}"))
    else:
        out("  keycloak arms OFF for this component")
    return 0


def load_snapshot(path, args):
    try:
        with open(path) as fh:
            s = json.load(fh)
        assert s["schema"] == SCHEMA
        for k in ("context", "namespace", "crName", "component", "cr", "chart", "release", "keycloak"):
            assert k in s, k
        if s["keycloak"]["enabled"]:
            for k in ("deployment", "pods", "keycloaks", "statefulsets"):
                assert k in s["keycloak"], k
        s["cr"]["uid"], int(s["cr"]["generation"]), int(s["release"]["revision"]), s["release"]["chartVersion"]
        if s.get("compositionDefinition") is not None:
            int(s["compositionDefinition"]["generation"])
    except (OSError, ValueError, KeyError, TypeError, AssertionError) as e:
        raise Refusal("snapshot %s does not parse as a v%d snapshot (%s: %s)" % (path, SCHEMA, type(e).__name__, e))
    for k, live in (("context", args.context), ("namespace", args.namespace),
                    ("crName", args.cr_name), ("component", args.component)):
        if s[k] != live:
            raise Refusal("snapshot %s is %r but this run is %r -- wrong baseline" % (k, s[k], live))
    return s


# ---------------------------------------------------------------- verify
def do_verify(args, src, out, sleep):
    snap = load_snapshot(args.verify, args)
    if args.mode == "version-move" and not args.expect_version:
        raise Refusal("--mode version-move needs --expect-version")
    if args.settle < MIN_SETTLE:
        raise Refusal("--settle %s < %ds: one read cannot tell 'not yet' from 'never'" % (args.settle, MIN_SETTLE))
    if args.mode == "version-move" and args.expect_version == snap["release"]["chartVersion"]:
        raise Refusal("--expect-version equals the baseline chart version; that is an echo, not a move")

    first = cr_view(src.installer())
    sleep(args.settle)
    cr = src.installer()
    later = cr_view(cr)
    if later["uid"] != snap["cr"]["uid"] or first["uid"] != snap["cr"]["uid"]:
        raise Refusal("Installer CR uid %s != baseline %s: a different CR object" % (later["uid"], snap["cr"]["uid"]))
    out("observedGeneration reads: %d then %d (generation %d, %ds apart)"
        % (first["observedGeneration"], later["observedGeneration"], later["generation"], args.settle))
    g0, g1, og = snap["cr"]["generation"], later["generation"], later["observedGeneration"]
    if g1 < g0:
        raise Refusal("generation went BACKWARDS %d -> %d: CR was recreated or the baseline is wrong" % (g0, g1))
    if og < g1:
        raise Refusal("not yet observed: observedGeneration %d < generation %d on the later read -- re-run in a minute" % (og, g1))
    if og > g1:
        raise Refusal("observedGeneration %d > generation %d: inconsistent read" % (og, g1))

    chart, cd, rel = resolve(src, cr, args.component)
    arms = []

    def arm(status, rule, detail):
        arms.append(status)
        out("%-14s %-13s %s" % (status, rule, detail))

    arm(PASS if g1 > g0 else FAIL, "MUST ADVANCE", "Installer CR metadata.generation (%d -> %d)" % (g0, g1))
    if g1 == g0:
        # State cannot tell "ran before the edit" from "the edit never landed": both read N -> N.
        ent = [c for c in cr.get("spec", {}).get("components", []) if c.get("name") == args.component]
        v = ent[0].get("version", "<absent>") if ent else "?"
        out("  NOTE: generation did not move since the snapshot (taken %s). The CR is byte-for-byte what it was, so this tool"
            % snap.get("taken", "?"))
        out("  NOTE: cannot tell 'verify ran BEFORE the edit was applied' from 'the edit never landed'. Check the edit was actually")
        out("  NOTE: applied (live spec.components[%s].version is %r; the baseline entry was %r) before concluding the removal failed."
            % (args.component, v, snap.get("entryVersion", "?")))
    arm(PASS, "MUST REACH", "status.observedGeneration == generation (%d, on the later read)" % og)

    s_cd, s_rel = snap["compositionDefinition"], snap["release"]
    if s_cd is None and cd is None:
        arm(NOTEX, "CD GENERATION", "component has no CompositionDefinition (upstream chart): no CD arm")
    elif s_cd is None or cd is None:
        raise Refusal("CompositionDefinition existence changed between baseline (%s) and now (%s)"
                      % ("yes" if s_cd else "no", "yes" if cd else "no"))
    else:
        if cd["uid"] != s_cd["uid"]:
            raise Refusal("CompositionDefinition %s uid changed: recreated, not re-rendered" % cd["name"])
        moved = cd["generation"] > s_cd["generation"]
        d = "CompositionDefinition %s generation (%d -> %d)" % (cd["name"], s_cd["generation"], cd["generation"])
        if args.mode == "echo":
            arm(FAIL if cd["generation"] != s_cd["generation"] else PASS, "MUST NOT MOVE", d)
        else:
            arm(PASS if moved else FAIL, "MUST ADVANCE", d)

    d = "release %s revision (%d -> %d)" % (rel["name"], s_rel["revision"], rel["revision"])
    if rel["name"] != s_rel["name"]:
        raise Refusal("release resolved to %s, baseline had %s" % (rel["name"], s_rel["name"]))
    if args.mode == "echo":
        arm(PASS if rel["revision"] == s_rel["revision"] else FAIL, "MUST NOT MOVE", d)
        arm(PASS if rel["chartVersion"] == s_rel["chartVersion"] else FAIL, "MUST NOT MOVE",
            "release chart version (%s -> %s)" % (s_rel["chartVersion"], rel["chartVersion"]))
        if snap["keycloak"]["enabled"]:
            kc_arms(snap["keycloak"], kc_state(src, args), arm)
    else:
        arm(PASS if rel["revision"] == s_rel["revision"] + 1 else FAIL, "MUST BE +1", d)
        arm(PASS if rel["chartVersion"] == args.expect_version else FAIL, "MUST BECOME",
            "release chart version (%s -> %s, expected %s)" % (s_rel["chartVersion"], rel["chartVersion"], args.expect_version))
    return final_code(arms)


# ---------------------------------------------------------------- driver
WORDS = {0: "pass", 1: "fail", 2: "refusal", 3: "not-exercised"}


def run(args, src, out=print, sleep=time.sleep):
    try:
        if args.snapshot:
            code = do_snapshot(args, src, out)
        else:
            code = do_verify(args, src, out, sleep)
    except Refusal as e:
        out("REFUSED: %s" % e)
        code = 2
    out("RESULT: %s (exit %d)" % (WORDS[code], code))
    return code


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--context")
    p.add_argument("--component")
    p.add_argument("--namespace", default="krateo-system")
    p.add_argument("--cr-name", default="installer")
    p.add_argument("--snapshot", metavar="FILE")
    p.add_argument("--force", action="store_true", help="allow --snapshot to overwrite an existing baseline")
    p.add_argument("--verify", metavar="FILE")
    p.add_argument("--mode", choices=("echo", "version-move"))
    p.add_argument("--expect-version")
    p.add_argument("--settle", type=int, default=MIN_SETTLE, help="seconds between the two observedGeneration reads (min 10)")
    p.add_argument("--keycloak-arms", action=argparse.BooleanOptionalAction, default=None,
                   help="echo-mode arms A/B (default: on when the component name contains 'keycloak')")
    p.add_argument("--operator-deployment", default="keycloak-operator")
    p.add_argument("--self-test", action="store_true")
    return p


# ---------------------------------------------------------------- self-test
CTX = "fixture-ctx"


def fx_cr(gen, obs, uid="U1", extra=()):
    comps = [{"name": "keycloak", "chart": "keycloak", "version": "0.4.2"},
             {"name": "keycloak-operator", "chart": "keycloak-operator", "version": "0.4.2"},
             {"name": "cloudnative-pg", "chart": "cloudnative-pg", "version": "0.29.1"},
             {"name": "ghost", "chart": "ghost", "version": "1.0.0"},
             {"name": "twin", "chart": "twin", "version": "1.0.0"},
             {"name": "nochart", "version": "2.0.0"}]
    return {"metadata": {"generation": gen, "uid": uid}, "status": {"observedGeneration": obs}, "spec": {"components": comps}}


def fx_cd(name, chart, gen):
    return {"metadata": {"name": name, "namespace": "krateo-system", "uid": "cd-" + name, "generation": gen},
            "spec": {"chart": {"url": "oci://ghcr.io/x/charts/" + chart}}}


def fx_rel(name, chart, ver, rev, status="deployed"):
    return {"name": name, "namespace": "krateo-system", "revision": str(rev), "chart": "%s-%s" % (chart, ver), "status": status}


def fx_kc(dep_gen=2, tmpl="t1", pod_hash="h1", restarts=0, pod_uid="p1", cr_gen=1, cur="rev1", upd="rev1",
          sts=True, deploy=True, unreadable=False, with_pods=True, crs=True, nosel=False):
    d = {"deployments": [], "pods": [], "keycloaks": [{"metadata": {"name": "keycloak", "generation": cr_gen}}],
         "statefulsets": []}
    if deploy:
        d["deployments"] = [{"metadata": {"name": "keycloak-operator", "generation": dep_gen},
                             "spec": {"selector": {"matchLabels": {"app": "kop"}}, "template": {"metadata": {"annotations": {"x": tmpl}}}}}]
        d["pods"] = [{"metadata": {"name": "kop-1", "uid": pod_uid, "labels": {"app": "kop", "pod-template-hash": pod_hash}},
                      "status": {"containerStatuses": [{"restartCount": restarts}]}},
                     {"metadata": {"name": "other", "uid": "o", "labels": {"app": "other"}},
                      "status": {"containerStatuses": [{"restartCount": 99}]}}]
    if sts:
        d["statefulsets"] = [{"metadata": {"name": "keycloak", "ownerReferences": [{"kind": "Keycloak"}]},
                              "status": {"currentRevision": cur, "updateRevision": upd}},
                             {"metadata": {"name": "pg", "ownerReferences": [{"kind": "Cluster"}]},
                              "status": {"currentRevision": "z", "updateRevision": "y"}}]
    if nosel and d["deployments"]:
        d["deployments"][0]["spec"]["selector"] = {}
    if not with_pods:
        d["pods"] = []
    if not crs:
        d["keycloaks"] = []
    if unreadable:
        d["deployments"] = "UNREADABLE"
    return d


def fx(cr=None, kc_gen=2, kc_rev=2, kc_ver="0.4.2", extra_rel=(), **kcargs):
    return dict(fx_kc(**kcargs), **{"installer": cr or fx_cr(10, 10),
            "cds": [fx_cd("keycloak", "keycloak", kc_gen), fx_cd("keycloak-operator", "keycloak-operator", 2)],
            "helm": [fx_rel("keycloak", "keycloak", kc_ver, kc_rev),
                     fx_rel("keycloak-operator", "keycloak-operator", "0.4.2", 2),
                     fx_rel("keycloak-config-kog", "keycloak-config-kog", "0.16.0", 2),
                     fx_rel("cnpg", "cloudnative-pg", "0.29.1", 3),
                     fx_rel("twin-a", "twin", "1.0.0", 1), fx_rel("twin-b", "twin", "1.0.0", 1),
                     fx_rel("nochart", "nochart", "2.0.0", 1)] + list(extra_rel)})


def self_test():
    rows, tmp = [], tempfile.mkdtemp(prefix="ovverify-selftest-")
    slept = []

    def mkargs(**kw):
        a = build_parser().parse_args([])
        a.context, a.component = CTX, "keycloak"
        for k, v in kw.items():
            setattr(a, k, v)
        return a

    def quiet(_):
        pass

    def seen(l, m):
        return l.startswith(m[0]) and m[1] in l and m[2] in l

    def judge(name, expect, got, lines):
        """EVERY non-passing case must declare, in SEE, the arm line(s) it targets. The exit code alone
        cannot tell which arm spoke, so two arms covering one fault would hide a dead one. Any other
        non-PASS line is COLLATERAL and also fails the case: declare an overlap instead of ignoring it."""
        want = SEE.get(name)
        if expect != 0 and not want:
            return (name + " [no arm assertion declared]", expect, got, False)
        want = want or []
        missing = [m for m in want if not any(seen(l, m) for l in lines)]
        loud = [l for l in lines if l.split(" ")[0] in (FAIL, NOTEX, "REFUSED:")]
        extra = [l.strip()[:70] for l in loud if not any(seen(l, m) for m in want)]
        tag = ("" if not missing else " [arm line missing: %s]" % (missing,)) + ("" if not extra else " [collateral: %s]" % (extra,))
        return (name + tag, expect, got, got == expect and not missing and not extra)

    def case(name, expect, **kw):
        """kw: before/after fixtures, mode, expect_version, component, snapfile mutator."""
        comp = kw.get("component", "keycloak")
        path = os.path.join(tmp, "c%d.json" % len(rows))
        before = kw.get("before", fx())
        c = run(mkargs(component=comp, snapshot=path), FixtureSource(before), quiet)
        if c != 0:
            rows.append((name, expect, "snapshot step exit %d" % c, False))
            return
        if "tamper" in kw:
            kw["tamper"](path)
        vctx = kw.get("verify_context", CTX)
        a = mkargs(component=comp, verify=path, mode=kw.get("mode", "echo"), settle=kw.get("settle", MIN_SETTLE),
                   expect_version=kw.get("expect_version"), context=vctx)
        lines = []
        got = run(a, FixtureSource(kw["after"]), lines.append, sleep=slept.append)
        rows.append(judge(name, expect, got, lines))

    def edit(path, fn):
        s = json.load(open(path))
        fn(s)
        json.dump(s, open(path, "w"))

    def F(rule, sub):
        return (FAIL, rule, sub)

    def N(sub):
        return (NOTEX, "", sub)

    def R(sub):
        return ("REFUSED:", "", sub)

    SEE = {
        "echo A: operator Deployment generation moved": [F("MUST NOT MOVE", "Deployment keycloak-operator metadata.generation")],
        "echo A: pod template hash changed (spec)": [F("MUST NOT MOVE", "pod template hash")],
        "echo A: pod template hash changed (pod label)": [F("MUST NOT MOVE", "pod template hash")],
        "echo A: pod restart count increased": [F("MUST BE ZERO", "restarts 0 -> 1")],
        "echo A: pod replaced (counter reset hides the restart)": [F("MUST BE ZERO", "replaced")],
        "echo B: Keycloak CR generation moved": [F("MUST NOT MOVE", "Keycloak CR metadata.generation")],
        # a DECLARED overlap: once the snapshot guard refuses update != current, EQUAL can only fire together with UNCHANGED
        "echo B: updateRevision != currentRevision": [F("MUST BE EQUAL", "rev2 != rev1"), F("MUST BE UNCHANGED", "vs snapshot")],
        "echo B: updateRevision changed vs the snapshot": [F("MUST BE UNCHANGED", "vs snapshot"), (PASS, "MUST BE EQUAL", "")],
        "echo B: StatefulSet absent from the snapshot": [N("no Keycloak StatefulSet")],
        "echo A: Deployment absent from the snapshot": [N("operator Deployment absent")],
        "echo A: Deployment unreadable now": [R("deployments")],
        "echo A/B: absent at snapshot AND a real failure elsewhere -> 1 beats 3": [F("MUST NOT MOVE", "release keycloak revision"), N("no Keycloak StatefulSet")],
        "echo A: Deployment has no pods at the snapshot": [N("no pods of Deployment")],
        "echo B: no Keycloak CR at the snapshot": [N("no Keycloak CR")],
        "both: CR without metadata.uid": [R("lacks metadata.uid")],
        "both: observedGeneration ahead of generation": [R("inconsistent read")],
        "both: CompositionDefinition appeared/vanished between snapshot and now": [R("existence changed")],
        "both: CompositionDefinition uid changed (recreated)": [R("uid changed")],
        "both: release now resolves to a different release name": [R("resolved to")],
        "both: two CompositionDefinitions for one chart (snapshot)": [R("CompositionDefinitions")],
        "echo A: Deployment without selector.matchLabels (snapshot)": [R("selector.matchLabels")],
        "snapshot: cannot write the file": [R("cannot write")],
        "live: command cannot be run": [R("cannot run")],
        "live: command exits non-zero": [R("failed (rc")],
        "live: command prints non-JSON": [R("non-JSON")],
        "echo A: operator Deployment vanished": [F("ARM A", "VANISHED")],
        "echo: CD generation DID move": [F("MUST NOT MOVE", "CompositionDefinition keycloak generation")],
        "echo: Installer observedGeneration lags": [R("not yet observed")],
        "echo: helm revision moved": [F("MUST NOT MOVE", "release keycloak revision")],
        "echo: helm chart version moved": [F("MUST NOT MOVE", "release chart version")],
        "echo: CR generation did not advance (edit never landed)": [F("MUST ADVANCE", "Installer CR metadata.generation"),
                                                                    ("  NOTE", "BEFORE the edit", "")],
        "echo: no CD for component (upstream chart)": [N("no CompositionDefinition")],
        "echo: caught up on first read, lag on LATER read": [R("not yet observed")],
        "version-move: CD generation did NOT move": [F("MUST ADVANCE", "CompositionDefinition")],
        "version-move: helm revision +2 instead of +1": [F("MUST BE +1", "release keycloak revision")],
        "version-move: chart version did not change": [F("MUST BECOME", "release chart version")],
        "version-move: chart moved to the wrong version": [F("MUST BECOME", "0.4.9")],
        "version-move: revision did not move at all": [F("MUST BE +1", "(2 -> 2)")],
        "version-move: no --expect-version": [R("--expect-version")],
        "version-move: --expect-version equals baseline": [R("echo, not a move")],
        "both: snapshot names a different cluster": [R("snapshot context")],
        "both: snapshot does not parse (garbage)": [R("does not parse")],
        "both: snapshot parses but is not a snapshot": [R("does not parse")],
        "both: snapshot names a different component": [R("snapshot component")],
        "both: different Installer CR (uid) than the baseline": [R("uid")],
        "both: --context differs from the snapshot's": [R("snapshot context")],
        "both: --settle below 10s": [R("--settle")],
        "both: generation went backwards": [R("BACKWARDS")],
        "both: release mid-upgrade": [R("not deployed")],
        "both: component with no resolvable release (snapshot)": [R("0 helm releases")],
        "both: component matching TWO releases (snapshot)": [R("2 helm releases")],
        "both: component absent from spec.components (snapshot)": [R("0 spec.components entries")],
        "both: baseline taken mid-reconcile (snapshot)": [R("mid-reconcile")],
        "echo B: baseline taken mid-restart, update != current (snapshot)": [R("mid-restart")],
        "echo A: Deployment unreadable at the snapshot": [R("deployments")],
        "snapshot: overwrite without --force refused, file untouched": [R("refusing to overwrite")],
    }
    adv = fx_cr(11, 11)
    # positive controls
    case("echo: clean removal (control)", 0, mode="echo", after=fx(cr=adv))
    case("version-move: clean jump (control)", 0, mode="version-move", expect_version="0.5.0",
         after=fx(cr=adv, kc_gen=3, kc_rev=3, kc_ver="0.5.0"))
    # keycloak arms A and B (echo only)
    case("echo A: operator Deployment generation moved", 1, mode="echo", after=fx(cr=adv, dep_gen=3))
    case("echo A: pod template hash changed (spec)", 1, mode="echo", after=fx(cr=adv, tmpl="t2"))
    case("echo A: pod template hash changed (pod label)", 1, mode="echo", after=fx(cr=adv, pod_hash="h2"))
    case("echo A: pod restart count increased", 1, mode="echo", after=fx(cr=adv, restarts=1))
    case("echo A: pod replaced (counter reset hides the restart)", 1, mode="echo", after=fx(cr=adv, pod_uid="p2"))
    case("echo A: an unrelated pod with 99 restarts is ignored (selector)", 0, mode="echo", after=fx(cr=adv))
    case("echo B: Keycloak CR generation moved", 1, mode="echo", after=fx(cr=adv, cr_gen=2))
    case("echo B: updateRevision != currentRevision", 1, mode="echo", after=fx(cr=adv, cur="rev1", upd="rev2"))
    case("echo B: updateRevision changed vs the snapshot", 1, mode="echo", after=fx(cr=adv, cur="rev2", upd="rev2"))
    case("echo B: StatefulSet absent from the snapshot", 3, mode="echo", before=fx(sts=False), after=fx(cr=adv))
    case("echo A: Deployment absent from the snapshot", 3, mode="echo", before=fx(deploy=False), after=fx(cr=adv, deploy=False))
    case("echo A: Deployment unreadable now", 2, mode="echo", after=fx(cr=adv, unreadable=True))
    case("echo A/B: absent at snapshot AND a real failure elsewhere -> 1 beats 3", 1, mode="echo",
         before=fx(sts=False), after=fx(cr=adv, kc_rev=3))
    case("echo A: Deployment has no pods at the snapshot", 3, mode="echo", before=fx(with_pods=False),
         after=fx(cr=adv, with_pods=False))
    case("echo B: no Keycloak CR at the snapshot", 3, mode="echo", before=fx(crs=False), after=fx(cr=adv, crs=False))
    case("echo A: operator Deployment vanished", 1, mode="echo", after=fx(cr=adv, deploy=False))
    case("version-move: keycloak arms do not apply (a restart is expected)", 0, after=fx(
        cr=adv, kc_gen=3, kc_rev=3, kc_ver="0.5.0", dep_gen=3, tmpl="t9", restarts=2, cur="a", upd="b"),
        mode="version-move", expect_version="0.5.0")
    # guards found UNMUTATED by the Refusal mutation run
    nocd = [c for c in fx()["cds"] if c["metadata"]["name"] != "keycloak"]
    recd = [dict(c, metadata=dict(c["metadata"], uid="other")) if c["metadata"]["name"] == "keycloak" else c for c in fx()["cds"]]
    case("both: a release whose chart string has no semver is ignored, not fatal", 0, mode="echo",
         before=fx(extra_rel=[fx_rel("w", "weird", "x", 1)]), after=fx(cr=adv, extra_rel=[fx_rel("w", "weird", "x", 1)]))
    nouid = fx_cr(11, 11)
    del nouid["metadata"]["uid"]
    case("both: CR without metadata.uid", 2, mode="echo", after=fx(cr=nouid))
    case("both: observedGeneration ahead of generation", 2, mode="echo", after=fx(cr=fx_cr(11, 12)))
    case("both: CompositionDefinition appeared/vanished between snapshot and now", 2, mode="echo", after=dict(fx(cr=adv), cds=nocd))
    case("both: CompositionDefinition uid changed (recreated)", 2, mode="echo", after=dict(fx(cr=adv), cds=recd))
    case("both: release now resolves to a different release name", 2, mode="echo",
         after=dict(fx(cr=adv), helm=[fx_rel("keycloak-renamed", "keycloak", "0.4.2", 2)] + fx()["helm"][1:]))
    # echo detection arms
    case("echo: CD generation DID move", 1, mode="echo", after=fx(cr=adv, kc_gen=3))
    case("echo: Installer observedGeneration lags", 2, mode="echo", after=fx(cr=fx_cr(11, 10)))
    case("echo: helm revision moved", 1, mode="echo", after=fx(cr=adv, kc_rev=3))
    case("echo: helm chart version moved", 1, mode="echo", after=fx(cr=adv, kc_ver="0.5.0"))
    case("echo: CR generation did not advance (edit never landed)", 1, mode="echo", after=fx())
    case("echo: no CD for component (upstream chart)", 3, mode="echo", component="cloudnative-pg", after=fx(cr=adv))
    case("echo: lag on first read only, caught up on later read", 0, mode="echo",
         after=dict(fx(), installer=[fx_cr(11, 10), fx_cr(11, 11)]))
    case("echo: caught up on first read, lag on LATER read", 2, mode="echo",
         after=dict(fx(), installer=[fx_cr(11, 11), fx_cr(11, 10)]))
    # version-move detection arms
    vm = dict(mode="version-move", expect_version="0.5.0")
    case("version-move: CD generation did NOT move", 1, after=fx(cr=adv, kc_gen=2, kc_rev=3, kc_ver="0.5.0"), **vm)
    case("version-move: helm revision +2 instead of +1", 1, after=fx(cr=adv, kc_gen=3, kc_rev=4, kc_ver="0.5.0"), **vm)
    case("version-move: chart version did not change", 1, after=fx(cr=adv, kc_gen=3, kc_rev=3), **vm)
    case("version-move: chart moved to the wrong version", 1, after=fx(cr=adv, kc_gen=3, kc_rev=3, kc_ver="0.4.9"), **vm)
    case("version-move: revision did not move at all", 1, after=fx(cr=adv, kc_gen=3, kc_rev=2, kc_ver="0.5.0"), **vm)
    case("version-move: no --expect-version", 2, after=fx(cr=adv), mode="version-move")
    case("version-move: --expect-version equals baseline", 2, after=fx(cr=adv), mode="version-move", expect_version="0.4.2")
    # both modes
    case("both: snapshot names a different cluster", 2, after=fx(cr=adv),
         tamper=lambda p: edit(p, lambda s: s.update(context="other-cluster")))
    case("both: snapshot does not parse (garbage)", 2, after=fx(cr=adv),
         tamper=lambda p: open(p, "w").write("{not json"))
    case("both: snapshot parses but is not a snapshot", 2, after=fx(cr=adv),
         tamper=lambda p: open(p, "w").write('{"hello": 1}'))
    case("both: snapshot names a different component", 2, after=fx(cr=adv),
         tamper=lambda p: edit(p, lambda s: s.update(component="keycloak-operator")))
    case("both: different Installer CR (uid) than the baseline", 2, after=fx(cr=fx_cr(11, 11, uid="U2")))
    case("both: --context differs from the snapshot's", 2, after=fx(cr=adv), verify_context="another")
    case("both: --settle below 10s", 2, after=fx(cr=adv), settle=2)
    case("both: generation went backwards", 2, after=fx(cr=fx_cr(9, 9)))
    case("both: release mid-upgrade", 2, after=dict(fx(cr=adv), helm=[fx_rel("keycloak", "keycloak", "0.4.2", 3, "pending-upgrade")]
                                                  + fx()["helm"][1:]))
    # snapshot-time refusals (expected code is the SNAPSHOT's exit, checked directly)
    for name, comp, before in (
            ("both: component with no resolvable release (snapshot)", "ghost", fx()),
            ("both: component matching TWO releases (snapshot)", "twin", fx()),
            ("both: component absent from spec.components (snapshot)", "nope", fx()),
            ("both: baseline taken mid-reconcile (snapshot)", "keycloak", fx(cr=fx_cr(10, 9))),
            ("echo B: baseline taken mid-restart, update != current (snapshot)", "keycloak", fx(cur="r1", upd="r2")),
            ("echo A: Deployment unreadable at the snapshot", "keycloak", fx(unreadable=True)),
            ("both: two CompositionDefinitions for one chart (snapshot)", "keycloak",
             dict(fx(), cds=fx()["cds"] + [fx_cd("keycloak-dup", "keycloak", 1)])),
            ("echo A: Deployment without selector.matchLabels (snapshot)", "keycloak", fx(nosel=True))):
        lines = []
        got = run(mkargs(component=comp, snapshot=os.path.join(tmp, "s%d.json" % len(rows))), FixtureSource(before), lines.append)
        rows.append(judge(name, 2, got, lines))
    lines = []
    got = run(mkargs(snapshot=os.path.join(tmp, "no", "such", "dir", "x.json")), FixtureSource(fx()), lines.append)
    rows.append(judge("snapshot: cannot write the file", 2, got, lines))
    live = LiveSource(CTX, "ns", "cr")
    for name, argv in (("live: command cannot be run", ["/nonexistent/binary-xyz"]), ("live: command exits non-zero", ["false"]),
                       ("live: command prints non-JSON", ["echo", "notjson"])):
        try:
            live._run(argv)
            msg = "no refusal"
        except Refusal as e:
            msg = "REFUSED: %s" % e
        rows.append(judge(name, 2, 2 if msg.startswith("REFUSED") else 0, [msg]))
    # prefix trap: keycloak must NOT resolve to keycloak-operator / keycloak-config-kog
    c = run(mkargs(snapshot=os.path.join(tmp, "p.json")), FixtureSource(fx()), quiet)
    rel = json.load(open(os.path.join(tmp, "p.json")))["release"]["name"] if c == 0 else None
    rows.append(("both: `keycloak` resolves to release keycloak, not a prefix sibling", "keycloak", rel, rel == "keycloak"))
    # the no-clobber guard
    p = os.path.join(tmp, "g.json")
    run(mkargs(snapshot=p), FixtureSource(fx()), quiet)
    lines = []
    got = run(mkargs(snapshot=p), FixtureSource(fx(cr=fx_cr(50, 50))), lines.append)
    kept = json.load(open(p))["cr"]["generation"] == 10
    j = judge("snapshot: overwrite without --force refused, file untouched", 2, got, lines)
    rows.append((j[0], j[1], j[2], j[3] and kept))
    got = run(mkargs(snapshot=p, force=True), FixtureSource(fx(cr=fx_cr(50, 50))), quiet)
    rows.append(("snapshot: --force overwrites", 0, got, got == 0 and json.load(open(p))["cr"]["generation"] == 50))
    # the two reads are really >=10s apart
    rows.append(("verify sleeps >=10s between the two reads", ">=10", min(slept) if slept else None,
                 bool(slept) and min(slept) >= MIN_SETTLE))
    # precedence
    prec = [(final_code([PASS, NOTEX]), 3), (final_code([NOTEX, FAIL]), 1), (final_code([FAIL, REFUSE, NOTEX]), 2),
            (final_code([PASS, PASS]), 0)]
    rows.append(("precedence 2>1>3>0", "ok", "ok" if all(a == b for a, b in prec) else prec, all(a == b for a, b in prec)))

    w = max(len(r[0]) for r in rows)
    print("%-*s  %-8s %-8s %s" % (w, "CASE", "EXPECTED", "ACTUAL", "OK"))
    for n, e, a, ok in rows:
        print("%-*s  %-8s %-8s %s" % (w, n, e, a, "ok" if ok else "WRONG"))
    bad = [r for r in rows if not r[3]]
    print("self-test: %d cases, %d wrong" % (len(rows), len(bad)))
    print("RESULT: %s (exit %d)" % (("self-test red", 1) if bad else ("self-test green", 0)))
    return 1 if bad else 0


def main(argv=None):
    p = build_parser()
    a = p.parse_args(argv)
    if a.self_test:
        return self_test()
    if bool(a.snapshot) == bool(a.verify):
        print("REFUSED: give exactly one of --snapshot FILE or --verify FILE\nRESULT: refusal (exit 2)")
        return 2
    if not a.context or not a.component:
        print("REFUSED: --context and --component are required\nRESULT: refusal (exit 2)")
        return 2
    if a.verify and not a.mode:
        print("REFUSED: --verify needs --mode echo|version-move\nRESULT: refusal (exit 2)")
        return 2
    return run(a, LiveSource(a.context, a.namespace, a.cr_name))


if __name__ == "__main__":
    sys.exit(main())
