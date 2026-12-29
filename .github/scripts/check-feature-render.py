#!/usr/bin/env python3
"""CI guard (installer#523): turning a feature OFF must remove exactly that feature's components
from the render, and nothing else.

check-feature-keys.py asserts the STATIC mapping (pins' `feature:` values exist in the schema).
Nothing asserted the DYNAMIC one: that flipping a flag actually changes what the chart declares.
That gap is why #523 exists — five components on krateo-057 are gated on features that have been
unset at every retained revision, so the live cluster cannot answer the question either.

WHAT THE OTHER LAYER COVERS, so this one is not mistaken for the whole proof:
plumbing#52/#54 proves helm DELETES what a chart stopped declaring, per-PR against a real cluster.
This proves the chart STOPS DECLARING it. Neither implies the other and both are needed.

LIMITATION, stated rather than discovered: `helm template` DISABLES `lookup`, so every
lookup-gated object renders empty. compositions.yaml gates on inst.crdExists (a lookup), so
Compositions NEVER appear here and this guard covers the CompositionDefinition layer only. A CD is
what owns a component's generated CRD and its per-version controller, so it is the layer where a
stranded object does the damage — but this is not a Composition-level assertion and must not be
quoted as one.

NON-VACUITY: every feature that gates components must have at least one of them present in the
baseline, and turning it off must remove at least one object. A guard that inspects nothing passes
identically to one that found nothing wrong, so both directions are asserted per feature.
"""
import json, os, subprocess, sys, tempfile, shutil, collections
import yaml

CHART = "chart"

# COMPANION OBJECTS — hand-written templates that belong to a component but are not NAMED after one.
# Every such object must be declared here against the component it serves, because that relationship
# is otherwise invisible: the template names a feature literally and nothing ties it to the pin.
#
# THIS MAP IS THE #526 DETECTOR. hyperdx-admin-creds was gated on `specialistAgents` while its
# component alert-provider had been moved to `portal` by #482, so a portal-only install deployed
# alert-provider with no credentials and wedged for 43 minutes. With the component declared here,
# BOTH directions fail: disabling `portal` removes alert-provider without its companion, and
# disabling `specialistAgents` removes a companion whose component is still rendered.
#
# An undeclared hand-written object fails this guard on purpose. Declare it rather than loosening
# the rule — the declaration is the only place this coupling is written down.
COMPANIONS = {
    ("Secret", "hyperdx-admin-creds"): "alert-provider",
    ("Secret", "authn-jwt-signing-key"): "authn",
    ("ConfigMap", "krateo-installed-versions"): "repo-mcp-server",
    # definitions.yaml emits it with features.openstack: the chart puts a Role and a RoleBinding into it. It carries
    # helm.sh/resource-policy: keep, so on a cluster it stays when the feature goes off; only the render drops it.
    ("Namespace", "openstack-system"): "openstack-capabilities",
    # assistants-namespace-guard.yaml: where kagent is, recorded while kagent is on.
    ("ConfigMap", "krateo-kagent-namespace"): "kagent",
}

# Objects that belong to the umbrella itself rather than to any component, so no feature gates them.
UMBRELLA = {("Job", "installer-ordered-teardown")}
KUBE_VERSION = "1.36.0"  # the chart declares kubeVersion >= 1.36.0-0; helm's default 1.34 fails

def render(chart_dir, features, extra=()):
    args = ["helm", "template", "ci", chart_dir, "--kube-version", KUBE_VERSION]
    for k, v in sorted(features.items()):
        args += ["--set", f"features.{k}={'true' if v else 'false'}"]
    # features.externalDns ships policy sync, and the chart REFUSES that render without an owner id and a
    # zone (templates/feature-dependencies.yaml, #729). These are not features, so they cannot come from the
    # sweep; supply them for every render so the ON half of the externalDns case is still producible. They
    # change nothing the sweep compares: they only fill values the external-dns component already carries.
    args += ["--set", "externalDns.txtOwnerId=ci-render", "--set", "externalDns.domainFilters[0]=ci.example.test"]
    # features.breakGlass refuses the render without componentValues['break-glass'].scopes (no installer default: the chart's own offers
    # cluster-admin). Placeholder choice, supplied for every render so the ON half of the breakGlass case is producible; with the feature
    # off it is unread. The two source leaves (certGroupPrefix, credentialsNamespace) are NOT supplied here any more: they come from
    # values.yaml, which is what a fresh install gets. Supplying them by hand is what hid the fresh-install refusal for so long.
    args += ["--set", "componentValues.break-glass.scopes[0].name=ci-render", "--set", "componentValues.break-glass.scopes[0].clusterRole=view"]
    # features.otelExport is REFUSED without a destination (templates/feature-dependencies.yaml): the otel-collector-export chart has no
    # `enabled` key and fails on an empty list. Same reasoning as externalDns above: not a feature, so it cannot come from the sweep;
    # supplied for every render so the ON half is producible. With the feature off it sets only a componentValues leaf nothing reads.
    args += ["--set", "componentValues.otel-collector-export.destinations[0].name=ci-render",
             "--set", "componentValues.otel-collector-export.destinations[0].endpoint=https://otlp.example.invalid:4318"]
    # features.certificateProbe is REFUSED without componentValues['krateo-certificate-probe'].networkPolicy.apiServerPorts
    # (templates/feature-dependencies.yaml): the port of the Kubernetes API server differs per cluster and has no default. Same
    # reasoning as otelExport above. With the feature off it is an unread leaf.
    args += ["--set", "componentValues.krateo-certificate-probe.networkPolicy.apiServerPorts[0]=6443"]
    # Same for features.postgresBackupCheck (krateo-postgres-backup-check): refused without its networkPolicy.apiServerCidrs.
    args += ["--set", "componentValues.krateo-postgres-backup-check.networkPolicy.apiServerCidrs[0]=203.0.113.10/32"]
    args += list(extra)
    p = subprocess.run(args, capture_output=True, text=True)
    if p.returncode != 0:
        print(f"::error::render failed for features={features}")
        print(p.stderr.strip()[:2000])
        sys.exit(1)
    ids = set()
    for d in yaml.safe_load_all(p.stdout):
        if not isinstance(d, dict) or "kind" not in d:
            continue
        m = d.get("metadata") or {}
        ids.add((d["kind"], m.get("namespace") or "-", m.get("name")))
    return ids

# THE VERDICT, EXTRACTED 2026-11-17 SO IT CAN BE TESTED. Until now this file had `def main()`
# only: every rule below was exercised ONLY against whatever the live chart happened to render.
# That is not coverage, it is a sample of one -- and on 2026-11-17 I CHANGED one of these rules
# (the #526 assertion, made namespace-agnostic) with nothing but the live chart to tell me whether
# the new version still caught anything. A rule that no longer detects reports a protection that
# does not exist, which is worse than having no rule.
#
# PURE ON PURPOSE: it takes the two rendered object sets rather than calling render() itself, so a
# test can hand it constructed sets. main() keeps the rendering.
def verdict(feat, comps, base, off, steps_in=frozenset()):
    """Failures for one feature's on/off pair. Object tuples are (kind, namespace, name).

    `off` is None when the OFF render could not be produced; that is a failure in itself and
    never a pass.

    `steps_in` names components that are DESIGNED to appear when `feat` goes off: a pin carrying
    `unlessFeatures: [feat]` is disabled while feat is on and installs when it is off (the
    standalone gateway-api-crds when agentGateway goes off, installer#1623). Their objects are
    exempt from the "turning it OFF ADDED objects" rule, and only theirs.
    """
    failures = []
    present = {n for (_k, _ns, n) in base if n in comps}
    if not present:
        failures.append(
            f"{feat}: none of its {len(comps)} components appear in the baseline render "
            f"({sorted(comps)}) \u2014 the toggle cannot be proven either way")
        return failures
    if off is None:
        failures.append(f"{feat}: the OFF render could not be produced, so nothing is proven")
        return failures

    removed = base - off
    added = {o for o in (off - base) if o[2] not in steps_in}
    if added:
        failures.append(f"{feat}: turning it OFF ADDED objects: {sorted(added)}")
    if not removed:
        failures.append(
            f"{feat}: turning it OFF removed NOTHING, but {sorted(present)} "
            f"is gated on it and rendered in the baseline")
        return failures

    stray, undeclared = [], []
    for (k, ns, n) in sorted(removed):
        if n in comps:
            continue
        owner = COMPANIONS.get((k, n))
        if owner is None:
            if (k, n) in UMBRELLA:
                stray.append((k, ns, n))
            else:
                undeclared.append((k, ns, n))
        elif owner not in comps:
            stray.append((k, ns, n))
    if undeclared:
        failures.append(
            f"{feat}: removed hand-written object(s) not declared in COMPANIONS: "
            f"{undeclared} \u2014 add each one against the component it serves")
    if stray:
        failures.append(
            f"{feat}: turning it OFF removed objects NOT gated on it: {stray}")

    # THE #526 ASSERTION, matched WITHOUT the namespace. It read (k, "krateo-system", n) until
    # 2026-11-17, correct only while every component rendered into namespaces.krateo. A pinned
    # component may now declare its own `namespace`, and a companion rendered elsewhere would not
    # match the hardcoded tuple even when it HAD been removed -- reporting a correctly-removed
    # companion as having SURVIVED. A false positive on this assertion is the direction that
    # teaches an operator to ignore the gate.
    removed_kn = {(k, n) for (k, _ns, n) in removed}
    orphaned = sorted(
        (k, n) for (k, n), owner in COMPANIONS.items()
        if owner in present and (k, n) not in removed_kn
        and any(n2 == n for (_k2, _ns2, n2) in base)
    )
    if orphaned:
        failures.append(
            f"{feat}: component(s) removed but their companion object(s) SURVIVED: "
            f"{orphaned} \u2014 the companion's gate does not follow its component "
            f"(this is the installer#526 defect)")
    return failures


def components_by_feature(pins):
    """feature -> names of the components a toggle of that feature removes. Pure, so the
    self-test can hand it constructed pin lists (the same reason verdict() was extracted)."""
    by_feature = collections.defaultdict(set)
    for c in pins:
        if isinstance(c, dict) and c.get("feature"):
            by_feature[c["feature"]].add(str(c.get("name")))
            # requiresFeatures is ALL-of (inst.compEnabled ANDs every entry), so each listed
            # feature genuinely gates the component: turning ANY of them off removes it, and the
            # gate must expect that removal against that feature too (installer#1277 shipped the
            # key, installer#1287 is the first pin to use it). alsoFeatures is deliberately NOT
            # read here: it is ANY-of, so with the other feature still on -- as in every
            # `{**all_on, feat: False}` render -- the component stays rendered and nothing is removed.
            for rf in c.get("requiresFeatures") or []:
                by_feature[rf].add(str(c.get("name")))
    return by_feature


def steps_in_by_feature(pins):
    """feature -> names of the components that INSTALL when that feature goes off, i.e. the pins
    naming it in `unlessFeatures` (NONE-of, inst.compEnabled). Pure, like components_by_feature."""
    out = collections.defaultdict(set)
    for c in pins:
        if isinstance(c, dict):
            for uf in c.get("unlessFeatures") or []:
                out[uf].add(str(c.get("name")))
    return out


def main():
    schema = json.load(open(f"{CHART}/values.schema.json"))
    declared = sorted(schema["properties"]["features"].get("properties", {}))
    pins = yaml.safe_load(open(f"{CHART}/files/component-pins.yaml"))["components"]

    by_feature = components_by_feature(pins)
    steps_in = steps_in_by_feature(pins)

    gating = sorted(f for f in by_feature if f in declared)
    if not gating:
        print("::error::no declared feature gates any component pin — this guard would inspect nothing")
        sys.exit(1)

    # Stage a copy: Chart.yaml ships version/appVersion as the CHART_VERSION placeholder, which
    # `helm dependency build` rejects ("chart.metadata.version \"CHART_VERSION\" is invalid").
    work = tempfile.mkdtemp(prefix="feature-render-")
    try:
        staged = os.path.join(work, "installer")
        shutil.copytree(CHART, staged)
        cy = os.path.join(staged, "Chart.yaml")
        txt = open(cy).read()
        txt = txt.replace("version: CHART_VERSION", "version: 0.0.0-ci")
        txt = txt.replace("appVersion: CHART_VERSION", "appVersion: 0.0.0-ci")
        open(cy, "w").write(txt)
        dep = subprocess.run(["helm", "dependency", "build", staged], capture_output=True, text=True)
        if dep.returncode != 0:
            print("::error::helm dependency build failed")
            print(dep.stderr.strip()[:2000])
            sys.exit(1)

        # features.ingress and features.agentGateway now render together (installer#1623: the
        # standalone gateway-api-crds component steps aside via `unlessFeatures`), so there is ONE
        # baseline: every feature on.
        all_on = {f: True for f in declared}
        base = render(staged, all_on)
        print(f"baseline: {len(base)} objects with {len(declared)} of {len(declared)} features on")
        if len(base) < 10:
            print("::error::baseline render produced too few objects \u2014 this comparison means nothing")
            sys.exit(1)
        baselines = [(all_on, base)]

        failures = []
        for feat in gating:
            comps = by_feature[feat]
            judged = False
            vacuous = []
            for flags, base in baselines:
                if not flags.get(feat):
                    continue
                present = {n for (_k, _ns, n) in base if n in comps}
                if not present:
                    vacuous.append(verdict(feat, comps, base, None))
                    continue
                off = render(staged, {**flags, feat: False})
                judged = True
                fs = verdict(feat, comps, base, off, steps_in.get(feat, frozenset()))
                failures.extend(fs)
                if not fs:
                    removed = base - off
                    print(f"  {feat:18s} off -> -{len(removed):2d} objects, all attributable")
                break
            if not judged:
                failures.extend(vacuous[0] if vacuous else [f"{feat}: no baseline has it on"])

        if failures:
            print("::error::feature-render: turning a feature off does not cleanly remove its "
                  "components (installer#523):")
            for f in failures:
                print(f"  {f}")
            sys.exit(1)

        print(f"feature-render: OK — {len(gating)} feature(s) gate components "
              f"({', '.join(gating)}); each removes only its own objects when disabled")
    finally:
        shutil.rmtree(work, ignore_errors=True)

if __name__ == "__main__":
    main()
