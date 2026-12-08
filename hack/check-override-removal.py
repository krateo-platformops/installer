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
SCHEMA = 1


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
    snap = {"schema": SCHEMA, "context": args.context, "namespace": args.namespace, "crName": args.cr_name,
            "component": args.component, "taken": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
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
    return 0


def load_snapshot(path, args):
    try:
        with open(path) as fh:
            s = json.load(fh)
        assert s["schema"] == SCHEMA
        for k in ("context", "namespace", "crName", "component", "cr", "chart", "release"):
            assert k in s, k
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


def fx(cr=None, kc_gen=2, kc_rev=2, kc_ver="0.4.2", extra_rel=()):
    return {"installer": cr or fx_cr(10, 10),
            "cds": [fx_cd("keycloak", "keycloak", kc_gen), fx_cd("keycloak-operator", "keycloak-operator", 2)],
            "helm": [fx_rel("keycloak", "keycloak", kc_ver, kc_rev),
                     fx_rel("keycloak-operator", "keycloak-operator", "0.4.2", 2),
                     fx_rel("keycloak-config-kog", "keycloak-config-kog", "0.16.0", 2),
                     fx_rel("cnpg", "cloudnative-pg", "0.29.1", 3),
                     fx_rel("twin-a", "twin", "1.0.0", 1), fx_rel("twin-b", "twin", "1.0.0", 1),
                     fx_rel("nochart", "nochart", "2.0.0", 1)] + list(extra_rel)}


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
        got = run(a, FixtureSource(kw["after"]), quiet, sleep=slept.append)
        rows.append((name, expect, got, got == expect))

    def edit(path, fn):
        s = json.load(open(path))
        fn(s)
        json.dump(s, open(path, "w"))

    adv = fx_cr(11, 11)
    # positive controls
    case("echo: clean removal (control)", 0, mode="echo", after=fx(cr=adv))
    case("version-move: clean jump (control)", 0, mode="version-move", expect_version="0.5.0",
         after=fx(cr=adv, kc_gen=3, kc_rev=3, kc_ver="0.5.0"))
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
            ("both: baseline taken mid-reconcile (snapshot)", "keycloak", fx(cr=fx_cr(10, 9)))):
        got = run(mkargs(component=comp, snapshot=os.path.join(tmp, "s%d.json" % len(rows))), FixtureSource(before), quiet)
        rows.append((name, 2, got, got == 2))
    # prefix trap: keycloak must NOT resolve to keycloak-operator / keycloak-config-kog
    c = run(mkargs(snapshot=os.path.join(tmp, "p.json")), FixtureSource(fx()), quiet)
    rel = json.load(open(os.path.join(tmp, "p.json")))["release"]["name"] if c == 0 else None
    rows.append(("both: `keycloak` resolves to release keycloak, not a prefix sibling", "keycloak", rel, rel == "keycloak"))
    # the no-clobber guard
    p = os.path.join(tmp, "g.json")
    run(mkargs(snapshot=p), FixtureSource(fx()), quiet)
    got = run(mkargs(snapshot=p), FixtureSource(fx(cr=fx_cr(50, 50))), quiet)
    kept = json.load(open(p))["cr"]["generation"] == 10
    rows.append(("snapshot: overwrite without --force refused, file untouched", 2, got, got == 2 and kept))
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
