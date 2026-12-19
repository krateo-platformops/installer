#!/usr/bin/env python3
"""CI guard: a pinned chart whose values.yaml defaults a top-level `namespace` must ship a template
that creates that namespace.

WHY. On a first install every component converged except access-requests-page, whose Role create
failed `namespaces "krateo-access-requests" not found` (installer#1394). Its values.yaml defaults
`namespace: krateo-access-requests` and installs its page objects there, and the chart ships no
Namespace template. Every long-lived cluster already had the namespace from earlier, so only a first
install -- and every new tenant child, which runs the same chart set -- showed it. The sibling page
charts create theirs (builders-page ships templates/namespace.yaml); this chart was the one that did
not. The installer is not meant to create namespaces for its components, so the defect belongs to the
chart and this gate catches the class where it can be seen, before a cluster does.

THE RULE. For each pinned chart, read values.yaml. If it has a top-level string `namespace` (other
than the platform namespace), EXACTLY ONE of these must hold:

  a. some template contains a `kind: Namespace` document naming it (the literal default, or
     `.Values.namespace`) -- the chart owns the namespace; or
  b. the namespace has an OWNER that the installer co-enables. The owner is read from TWO independent
     places: Chart.yaml `krateo.io/namespace-owner: <component>`, and the pins file's own coupling (the
     components whose `feature` is in this pin's `requiresFeatures`, which is ALL-of). With the
     annotation present, the owner must be pinned and agree with the pins file (be coupled, or share
     this pin's feature); a disagreement is a failure in its own right. With no annotation, the pins
     coupling alone is accepted and reported as such, so the gate does not wait on a chart release.

(a) together with an annotation is refused: two releases cannot own one namespace, and emitting it from
both breaks every existing cluster on an ownership mismatch. Presence of any Namespace is not enough: a
chart creating some OTHER namespace leaves its own default missing. Template comments are stripped
first, so a Namespace mentioned only in prose does not count.

Why (b) exists: on a fresh cluster with features.portal on and features.identityLifecycle off,
access-requests-page was emitted without the release that owns its namespace (installer#1394). The
fix was a feature gate in the pins file, `requiresFeatures: [identityLifecycle]`; this gate keeps
every such chart from being emitted without its owner.

NOT COVERED, stated rather than discovered: a chart that reads another values key for its
namespace (e.g. `.Values.global.namespace`); a Namespace behind a conditional is counted as present
(the gate checks the chart can create it, not that the default render does).

FAILS CLOSED. A chart that cannot be pulled is reported UNKNOWN and fails the run: an unread chart
has not been checked, and calling it a pass is how this defect shipped. registerOnly pins install
nothing from the umbrella and are not swept (the count is printed).

Read-only over the pulled charts. `--self-test` needs no registry.
"""
import concurrent.futures, os, re, shutil, subprocess, sys, tempfile
import yaml

PINS = "chart/files/component-pins.yaml"
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"
COMMENT_RE = re.compile(r"\{\{-?\s*/\*.*?\*/\s*-?\}\}", re.S)
KIND_NS_RE = re.compile(r"^kind:\s*Namespace\s*$", re.M)
NAME_RE = re.compile(r"^\s{2}name:\s*(.+?)\s*$", re.M)

OK, OWNER, NA, MISSING = "ok", "owner", "n/a", "missing"


def judge(chart_dir, exempt=frozenset(), pin=None, pins=None):
    """(verdict, detail) for one UNTARRED chart directory. Pure over the filesystem.

    `exempt` are namespaces the platform itself provides (the release namespace, namespaces.krateo):
    a chart defaulting to one of those has nothing to create."""
    vpath = os.path.join(chart_dir, "values.yaml")
    try:
        values = yaml.safe_load(open(vpath, encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as e:
        return "unknown", "values.yaml unreadable: %s" % e
    default = values.get("namespace") if isinstance(values, dict) else None
    if not isinstance(default, str) or not default.strip():
        return NA, "no top-level string `namespace` default"
    if default.strip() in exempt:
        return NA, "defaults the platform's own namespace %r" % default
    owned = _creates(chart_dir, default)
    annotated = _owner(chart_dir)
    pins = pins or {}
    pin = pin or {}
    # SECOND, INDEPENDENT SOURCE: the pins file's own coupling. `requiresFeatures` is ALL-of, so the
    # components whose `feature` is listed there are always enabled whenever this chart is. `deps` is
    # deliberately NOT read: it is ordering-only across features (inst.depsReady skips a dep whose
    # feature is off), so a dep proves nothing about co-enablement.
    required = set(pin.get("requiresFeatures") or [])
    coupled = sorted(n for n, c in pins.items() if n != pin.get("name") and c.get("feature") in required)
    if owned and annotated:
        return MISSING, ("creates namespace %r AND declares krateo.io/namespace-owner %s: two releases "
                         "cannot own one namespace" % (default, annotated))
    if owned:
        return OK, "creates it in templates/%s" % owned
    if annotated:
        if annotated not in pins:
            return MISSING, "declares namespace-owner %s, which is not a pinned component" % annotated
        # The annotation's owner must be co-enabled: via requiresFeatures, or by sharing this pin's feature.
        if annotated in coupled or pins[annotated].get("feature") == pin.get("feature"):
            return OWNER, "namespace owned by %s (annotation); the pins file agrees" % annotated
        return MISSING, ("the two declarations DISAGREE or the pins file declares none: Chart.yaml names owner "
                         "%s (feature %s) but the pin's requiresFeatures=%s couples %s. The chart can be "
                         "emitted without its owner, and then namespace %r does not exist"
                         % (annotated, pins[annotated].get("feature"), sorted(required), coupled or "nothing", default))
    if coupled:
        return OWNER, ("no Namespace template and no annotation, but the pin requires feature(s) %s, enabled by %s: "
                       "treated as owned by one of them (pins only; the chart does not declare it)"
                       % (sorted(required), coupled))
    return MISSING, ("defaults namespace %r, ships no template creating it, declares no krateo.io/namespace-owner "
                     "and its pin requires no other feature" % default)


def _creates(chart_dir, default):
    """Relative template path that creates `default`, or None."""
    tdir = os.path.join(chart_dir, "templates")
    for root, _d, files in os.walk(tdir):
        for f in sorted(files):
            if not f.endswith((".yaml", ".yml", ".tpl")):
                continue
            text = COMMENT_RE.sub("", open(os.path.join(root, f), encoding="utf-8").read())
            for doc in re.split(r"^---\s*$", text, flags=re.M):
                if not KIND_NS_RE.search(doc):
                    continue
                m = NAME_RE.search(doc)
                if m and (".Values.namespace" in m.group(1) or m.group(1).strip("'\"") == default):
                    return os.path.relpath(os.path.join(root, f), tdir)
    return None


def _owner(chart_dir):
    try:
        meta = yaml.safe_load(open(os.path.join(chart_dir, "Chart.yaml"), encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    v = (meta.get("annotations") or {}).get("krateo.io/namespace-owner")
    return str(v).strip() or None if v else None


def pull(pin, dest):
    """Untar the pinned chart into dest; (path, None) or (None, why)."""
    repo = (pin.get("repo") or DEFAULT_REPO).rstrip("/")
    ref = "%s/%s" % (repo, pin.get("chart") or pin["name"])
    p = subprocess.run(["helm", "pull", ref, "--version", str(pin["version"]), "--untar",
                        "--untardir", dest], capture_output=True, text=True, timeout=300)
    if p.returncode != 0:
        return None, (p.stderr or "").strip().replace("\n", " ")[:160]
    subs = [d for d in os.listdir(dest) if os.path.isdir(os.path.join(dest, d))]
    return (os.path.join(dest, subs[0]), None) if len(subs) == 1 else (None, "unexpected archive layout")


def _write(root, files):
    for rel, body in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write(body)


def self_test():
    """Both controls plus the decoys that would make a weaker rule pass."""
    owned = {"values.yaml": "namespace: ns-a\n", "templates/role.yaml": "kind: Role\n",
             "Chart.yaml": "name: page\nversion: 1.0.0\nannotations:\n  krateo.io/namespace-owner: il\n"}
    plain = {"values.yaml": "namespace: ns-a\n", "templates/role.yaml": "kind: Role\n"}
    OWNER_PINS = {"il": {"name": "il", "feature": "ilF"}}
    cases = [
        ("PLANTED BAD: declares a namespace, ships no Namespace template",
         {"values.yaml": "namespace: ns-a\n", "templates/role.yaml": "kind: Role\n"}, MISSING),
        ("PLANTED GOOD: declares a namespace and ships the template (by .Values.namespace)",
         {"values.yaml": "namespace: ns-a\n",
          "templates/ns.yaml": "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: {{ .Values.namespace }}\n"}, OK),
        ("good: Namespace named by the literal default, in a multi-document file",
         {"values.yaml": "namespace: ns-a\n",
          "templates/all.yaml": "kind: Role\n---\napiVersion: v1\nkind: Namespace\nmetadata:\n  name: ns-a\n"}, OK),
        ("DECOY: Namespace mentioned only inside a template comment still FAILS",
         {"values.yaml": "namespace: ns-a\n",
          "templates/c.yaml": "{{/* the page needs\nkind: Namespace\n  name: {{ .Values.namespace }}\n*/}}\nkind: Role\n"}, MISSING),
        ("DECOY: a Namespace for a DIFFERENT name does not satisfy the default",
         {"values.yaml": "namespace: ns-a\n",
          "templates/ns.yaml": "kind: Namespace\nmetadata:\n  name: something-else\n"}, MISSING),
        ("exempt: a chart defaulting to the platform's own namespace has nothing to create",
         {"values.yaml": "namespace: platform-ns\n", "templates/role.yaml": "kind: Role\n"}, NA,
         {"exempt": frozenset({"platform-ns"})}),
        ("not applicable: no namespace default at all",
         {"values.yaml": "replicas: 1\n", "templates/role.yaml": "kind: Role\n"}, NA),
        # --- owner (rule b). Synthetic fixtures: no published chart carries the annotation yet.
        ("OWNER (annotation + pins agree): the annotation's owner is coupled via requiresFeatures",
         owned, OWNER, {"pin": {"name": "page", "feature": "portal", "requiresFeatures": ["ilF"]}, "pins": OWNER_PINS}),
        ("OWNER (annotation): the owner's feature is the chart's own feature",
         owned, OWNER, {"pin": {"name": "page", "feature": "ilF"}, "pins": OWNER_PINS}),
        ("OWNER (pins only): no template, NO annotation, but requiresFeatures couples an owner",
         plain, OWNER, {"pin": {"name": "page", "feature": "portal", "requiresFeatures": ["ilF"]}, "pins": OWNER_PINS}),
        ("FAIL (the shipped bug): no template, no annotation, and the pin requires nothing",
         plain, MISSING, {"pin": {"name": "page", "feature": "portal"}, "pins": OWNER_PINS}),
        ("FAIL: requiresFeatures names a feature no other component carries (couples nothing)",
         plain, MISSING, {"pin": {"name": "page", "feature": "portal", "requiresFeatures": ["nobodyF"]}, "pins": OWNER_PINS}),
        ("FAIL (disagree): the annotation names an owner the pins file does NOT couple",
         owned, MISSING, {"pin": {"name": "page", "feature": "portal"}, "pins": OWNER_PINS}),
        ("FAIL (disagree): requiresFeatures couples a DIFFERENT component than the annotation names",
         owned, MISSING, {"pin": {"name": "page", "feature": "portal", "requiresFeatures": ["otherF"]},
                          "pins": dict(OWNER_PINS, other={"name": "other", "feature": "otherF"})}),
        ("FAIL: the annotation's owner is not a pinned component at all",
         owned, MISSING, {"pin": {"name": "page", "feature": "portal", "requiresFeatures": ["ilF"]}, "pins": {}}),
        ("FAIL (XOR): annotation AND a Namespace template",
         dict(owned, **{"templates/ns.yaml": "kind: Namespace\nmetadata:\n  name: {{ .Values.namespace }}\n"}), MISSING,
         {"pin": {"name": "page", "feature": "portal", "requiresFeatures": ["ilF"]}, "pins": OWNER_PINS}),
        ("OK: a pin that requires other features is NOT penalised when the chart ships its Namespace",
         {"values.yaml": "namespace: ns-a\n", "templates/ns.yaml": "kind: Namespace\nmetadata:\n  name: {{ .Values.namespace }}\n"},
         OK, {"pin": {"name": "page", "feature": "portal", "requiresFeatures": ["ilF"]}, "pins": OWNER_PINS}),
    ]
    bad = 0
    for label, files, want, *kw in cases:
        kw = kw[0] if kw else {}
        d = tempfile.mkdtemp(prefix="ns-selftest-")
        try:
            _write(d, files)
            got = judge(d, **kw)[0]
        finally:
            shutil.rmtree(d, ignore_errors=True)
        ok = got == want
        bad += 0 if ok else 1
        print("  %-4s %s (got %s)" % ("ok" if ok else "FAIL", label, got))
    print("check-chart-owns-namespace self-test: %d case(s), %d failure(s)" % (len(cases), bad))
    return 1 if bad else 0


def main():
    if "--self-test" in sys.argv:
        return self_test()
    if self_test():
        print("::error::self-test failed; the rule is broken so a sweep would prove nothing")
        return 1
    comps = yaml.safe_load(open(PINS, encoding="utf-8"))["components"]
    exempt = frozenset([str((yaml.safe_load(open("chart/values.yaml")) or {})["namespaces"]["krateo"])])
    print("platform namespace(s) exempt: %s" % ", ".join(sorted(exempt)))
    pins_by_name = {c["name"]: c for c in comps}
    pins = [c for c in comps if not c.get("registerOnly")]
    print("sweeping %d pinned chart(s) (%d registerOnly skipped)" % (len(pins), len(comps) - len(pins)))
    if len(pins) < 10:
        print("::error::too few pins to mean anything")
        return 1
    work = tempfile.mkdtemp(prefix="chart-owns-ns-")
    results = {}
    try:
        def one(pin):
            dest = os.path.join(work, pin["name"])
            os.makedirs(dest)
            path, why = pull(pin, dest)
            return pin, ("unknown", "could not pull: %s" % why) if path is None else judge(path, exempt, pin, pins_by_name)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for pin, res in ex.map(one, pins):
                results[pin["name"]] = (pin, res)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    by = {}
    for name, (pin, (v, d)) in sorted(results.items()):
        by.setdefault(v, []).append((name, pin["version"], d))
    for v in (OK, OWNER, NA):
        print("  %-8s %d" % (v, len(by.get(v, []))))
    for name, ver, d in by.get(OWNER, []):
        print("    owner-declared: %s %s -- %s" % (name, ver, d))
    rc = 0
    if not by.get(OK):
        print("::error::no chart was seen creating its namespace, so the rule found nothing to check against")
        rc = 1
    for name, ver, d in by.get(MISSING, []):
        print("::error::%s %s %s. A first install fails with `namespaces ... not found` (installer#1394). "
              "Fix the chart; the installer does not create namespaces for its components." % (name, ver, d))
        rc = 1
    for name, ver, d in by.get("unknown", []):
        print("::error::UNKNOWN %s %s: %s. Not checked, and not a pass." % (name, ver, d))
        rc = 1
    if rc == 0:
        print("check-chart-owns-namespace: OK")
    return rc


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-chart-owns-namespace.py", allow_abbrev=False,
                                 description='chart-owns-namespace gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _parse_args(sys.argv[1:])
    sys.exit(main())
