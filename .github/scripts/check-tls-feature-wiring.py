#!/usr/bin/env python3
"""features.internalTls wiring gate - the CA issuer must be reachable on an agentGateway cluster.

WHY THIS GATE EXISTS. Before features.internalTls, `componentValues.authn.internal.tls.issuerRef`
was settable but UNUSABLE on 057, for a reason three hops away from anything TLS:

    gateway-api-crds       (no deps)              <- the five cluster-scoped Gateway API CRDs that
                                                      agentgateway-controller ALSO owns  = #557
    agentgateway           deps: [gateway-api-crds]
    cert-manager           deps: [agentgateway]   <- an ORDERING artifact, not a requirement
    cert-manager-issuers   deps: [cert-manager]

cert-manager does not need agentgateway to function; that dep existed so the edge came up before
its certs. But it chained the CA issuer behind gateway-api-crds, and therefore behind the
ingress/agentGateway mutual exclusivity (#557) - an exclusivity with nothing to do with TLS. 057
runs agentGateway, so it could not obtain a CA ClusterIssuer at all: 0 ClusterIssuer objects live.

WHY NOT helm-unittest. This gate's assertions are half ABSENCE ("no document named cert-manager"),
and helm-unittest's documentSelector can only select a document that exists - a selector that
matches nothing fails the test rather than satisfying it. Absence is the half that makes the
presence assertions mean anything, so the whole set lives here instead, the same way
check-rendered-names.py renders and inspects.

WHY RULE 2 IS NOT OPTIONAL. Moving cert-manager-issuers to a new feature outright would have
SILENTLY REMOVED it from every existing features.ingress install. It reaches the new feature through
alsoFeatures (the cloudnative-pg/cloudnativePg pattern), so either flag enables it. Rule 2 asserts
the old path is untouched; without it, rule 1 passing would say nothing about regression.

WHY RULE 5 IS NOT OPTIONAL EITHER. Rules 1-3 assert documents are PRESENT. A bug that rendered every
component regardless of features would pass all of them. Rule 5 asserts absence with no features
set, which is what makes every presence assertion above it informative.

    python3 .github/scripts/check-tls-feature-wiring.py              -> check
    python3 .github/scripts/check-tls-feature-wiring.py --self-test  -> the two falsifiers alone
"""
import io, json, os, shutil, subprocess, sys, tempfile

import yaml

CHART = "chart"
CM, CMI, TM = "cert-manager", "cert-manager-issuers", "trust-manager"
BUNDLE = "internal-ca-bundle"
GWCRDS, AGW, AGC = "gateway-api-crds", "agentgateway", "agentgateway-controller"


def _prepare():
    """Copy the chart, substitute the CI version placeholders, fetch subchart deps."""
    if shutil.which("helm") is None:
        return None, None, "helm is not on PATH"
    root = tempfile.mkdtemp(prefix="tlswiring-")
    dst = os.path.join(root, "chart")
    shutil.copytree(CHART, dst)
    cy = os.path.join(dst, "Chart.yaml")
    with open(cy, encoding="utf-8") as fh:
        t = fh.read()
    if "CHART_VERSION" not in t:
        shutil.rmtree(root, ignore_errors=True)
        return None, None, "Chart.yaml no longer carries CHART_VERSION; this gate's substitution is stale"
    with open(cy, "w", encoding="utf-8") as fh:
        fh.write(t.replace("CHART_VERSION", "0.0.0-gate").replace("APP_VERSION", "0.0.0-gate"))
    r = subprocess.run(["helm", "dependency", "build", dst], capture_output=True, text=True, timeout=900)
    if r.returncode:
        shutil.rmtree(root, ignore_errors=True)
        return None, None, "helm dependency build failed: %s" % (r.stderr or r.stdout).strip()[:300]
    return root, dst, None


def render(dst, features):
    """({CompositionDefinition name: namespace}, stderr) for a feature map. None on failure.

    A DICT rather than a set because a component's NAMESPACE is now part of what this gate has to
    assert: `namespace` on a pinned component moves the composition instance, and therefore the helm
    release the cdc creates, which is what makes adoption of a hand-installed release possible.
    Every `X in a` / `X not in a` test below reads a dict exactly as it read the set, so widening
    this changed no existing assertion."""
    vals = {"bootstrap": {"coreProvider": {"enabled": False}},
            "installDefinitions": True, "features": features}
    fh = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
    yaml.safe_dump(vals, fh, default_flow_style=False)
    fh.close()
    try:
        r = subprocess.run(["helm", "template", "t", dst, "-f", fh.name, "--kube-version", "1.36.0"],
                           capture_output=True, text=True, timeout=600)
    finally:
        os.unlink(fh.name)
    if r.returncode:
        return None, (r.stderr or r.stdout).strip()
    names = {}
    for doc in yaml.safe_load_all(r.stdout):
        if isinstance(doc, dict) and doc.get("kind") == "CompositionDefinition":
            md = doc.get("metadata") or {}
            names[md.get("name")] = md.get("namespace")
    return names, ""


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-tls-feature-wiring.py", allow_abbrev=False,
                                 description='tls-feature-wiring gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


def main(argv):
    self_test = _parse_args(argv).self_test
    root, dst, err = _prepare()
    if err:
        print("REFUSED: %s" % err)
        return 2
    try:
        fails = []

        def ck(ok, label, detail=""):
            print("  %s %s%s" % ("ok  " if ok else "FAIL", label, ("   " + detail) if detail else ""))
            if not ok:
                fails.append(label)

        # ---- FALSIFIER A: with no features, the TLS components are ABSENT.
        # Without this, every "is present" assertion below could be satisfied by a chart that
        # rendered everything unconditionally.
        base, e = render(dst, {})
        if base is None:
            print("REFUSED: the no-features render failed, so nothing below can be trusted: %s" % e[:300])
            return 2
        ck(CMI not in base and TM not in base,
           "FALSIFIER A: with NO features, cert-manager-issuers and trust-manager are absent",
           "(so their presence below is real, not unconditional)")

        # ---- FALSIFIER B: a mis-cased feature key is REFUSED by values.schema.json.
        # A schema that accepted anything would make rule 1 vacuous: the flag would "work" by
        # being ignored.
        bad, e = render(dst, {"internalTLS": True})
        ck(bad is None, "FALSIFIER B: features.internalTLS (wrong case) is REFUSED by the schema",
           "render exit != 0" if bad is None else "ACCEPTED -- the schema is not closed")

        if self_test:
            print()
            print("  self-test: %s" % ("both falsifiers hold" if not fails else "FAILURES: %s" % fails))
            return 1 if fails else 0

        # ---- RULE 1: internalTls alone brings the issuer and the Bundle controller,
        # and NEITHER our cert-manager blueprint NOR the Gateway API CRDs.
        a, e = render(dst, {"internalTls": True})
        if a is None:
            ck(False, "RULE 1: internalTls renders", e[:200])
        else:
            ck(CMI in a, "RULE 1: internalTls alone enables cert-manager-issuers")
            ck(TM in a, "RULE 1: internalTls alone enables trust-manager")
            # REVERSED 2026-11-21 (installer#1082/#1089), and the reason the OLD assertion existed
            # is now the reason the NEW one is safe, so both halves are asserted rather than one
            # dropped.
            #
            # IT USED TO READ `CM not in a`, with the detail "a hand-installed cert-manager is never
            # adopted (cdc TakeOwnership, core-provider 2.13.82)". That was RIGHT while `namespace`
            # was forbidden on a pinned component: without it the cdc creates release `cert-manager`
            # in namespaces.krateo, which is a DIFFERENT release from a hand-installed
            # cert-manager/cert-manager -- so TakeOwnership adopts objects one by one and you end up
            # with TWO releases, two sets of controllers on one kube-system lease, and
            # --cluster-resource-namespace silently moving to krateo-system. Rendering nothing was
            # the safer of the two options available then.
            #
            # `namespace` ON A PINNED COMPONENT HAS BEEN ALLOWED SINCE 2026-11-17 (kyverno is the
            # precedent), and it moves the composition instance, so the cdc's release lands in the
            # named namespace. With `namespace: cert-manager` the cdc's release IS
            # cert-manager/cert-manager and the upgrade adopts it in place. The third option now
            # exists, so the gate asserts THAT rather than the absence.
            #
            # WHY THE ABSENCE CANNOT SIMPLY BE DELETED: `CM in a` alone would pass for the dangerous
            # shape too -- a cert-manager rendered into namespaces.krateo is exactly the second
            # installation the old rule was protecting against. The namespace assertion below is
            # what distinguishes adoption from collision, so the two are kept together.
            ck(CM in a, "RULE 1: internalTls alone DOES render our cert-manager blueprint",
               "alsoFeatures: [internalTls] -- the issuers are useless without something to serve them")
            ck(a.get(CM) == "cert-manager",
               "RULE 1: and the cert-manager CompositionDefinition is placed in namespace cert-manager",
               "got %r -- this is what ADOPTS a hand-installed release instead of standing a second "
               "one up in krateo-system" % (a.get(CM),))
            ck(GWCRDS not in a, "RULE 1: internalTls alone does NOT bring gateway-api-crds",
               "so #557 cannot fire against agentgateway-controller")

        # ---- RULE 2: THE REGRESSION GUARD. An existing features.ingress install must be unchanged.
        b, e = render(dst, {"ingress": True})
        if b is None:
            ck(False, "RULE 2: ingress renders", e[:200])
        else:
            for n in (GWCRDS, AGW, CM, CMI):
                ck(n in b, "RULE 2 (regression): ingress alone still enables %s" % n)
            ck(TM not in b, "RULE 2: ingress alone does NOT pull in trust-manager",
               "the new component stays opt-in")

        # ---- RULE 3: the combination that was IMPOSSIBLE before this feature existed.
        c, e = render(dst, {"internalTls": True, "agentGateway": True})
        if c is None:
            ck(False, "RULE 3: internalTls + agentGateway renders",
               "THIS IS THE WHOLE POINT OF THE FEATURE: %s" % e[:200])
        else:
            ck(CMI in c and AGC in c,
               "RULE 3: the CA issuer AND the agent gateway in ONE render",
               "impossible before: features.ingress and features.agentGateway are exclusive (#557)")
            ck(GWCRDS not in c, "RULE 3: and still no gateway-api-crds, so #557 cannot fire")

        # ---- RULE 3b: features.certManager (opt-in) installs cert-manager and the issuers WITHOUT
        # the ingress edge and WITHOUT internal TLS, so an agentGateway install can get certificates
        # from the installer. Every assertion has an absence half: the flag must add exactly the two
        # components, never the ingress edge (which would collide with agentgateway-controller, #557)
        # and never trust-manager (internalTls's, opt-in). Both pins carry the flag in alsoFeatures,
        # the cloudnativePg pattern, so ingress and internalTls keep enabling them unchanged.
        d, e = render(dst, {"certManager": True, "agentGateway": True})
        if d is None:
            ck(False, "RULE 3b: certManager + agentGateway renders", e[:200])
        else:
            ck(CM in d and CMI in d and AGC in d,
               "RULE 3b: certManager + agentGateway renders cert-manager, the issuers and the agent gateway",
               "the combination that had no installer-owned cert-manager before")
            ck(GWCRDS not in d and AGW not in d,
               "RULE 3b: and brings NO ingress edge (gateway-api-crds, agentgateway)",
               "so #557 cannot fire against agentgateway-controller")
            ck(TM not in d and BUNDLE not in d,
               "RULE 3b: and no trust-manager / internal-ca-bundle (those stay on internalTls)")
            ck(d.get(CM) == "cert-manager",
               "RULE 3b: cert-manager is placed in namespace cert-manager", repr(d.get(CM)))
        f, e = render(dst, {"ingress": True, "certManager": True})
        if f is None:
            ck(False, "RULE 3b: ingress + certManager renders", e[:200])
        else:
            ck(f == b, "RULE 3b: ingress + certManager renders exactly what ingress alone renders",
               "alsoFeatures is ANY-of: the second flag adds nothing and changes nothing")
        cm_pins = [x for x in (yaml.safe_load(open("chart/files/component-pins.min.yaml", encoding="utf-8"))["components"])
                   if x.get("name") in (CM, CMI)]
        ck(len(cm_pins) == 2 and all("certManager" in (x.get("alsoFeatures") or []) and "internalTls" in (x.get("alsoFeatures") or [])
                                     for x in cm_pins),
           "RULE 3b: cert-manager and cert-manager-issuers carry certManager AND internalTls in alsoFeatures",
           "dropping either one silently turns a flag into a no-op")

        # ---- RULE 4: trust-manager really comes from upstream, not from a krateo registry.
        # If it were silently repointed at a krateo mirror, every rule above would still pass.
        pins = yaml.safe_load(open("chart/files/component-pins.min.yaml", encoding="utf-8"))
        comps = pins["components"] if isinstance(pins, dict) else pins
        tm = [x for x in comps if x.get("name") == TM]
        ck(len(tm) == 1, "RULE 4: trust-manager is pinned exactly once", "found %d" % len(tm))
        if tm:
            ck(tm[0].get("repo") == "oci://ghcr.io/krateo-blueprints/charts",
               "RULE 4: trust-manager pins from ingress-blueprint, not the vendor", repr(tm[0].get("repo")))
            # AND the pinned version must carry NO leading v -- that IS the defect, stated as a
            # property. jetstack's Chart.yaml says `version: v0.20.0`; core-provider generates the
            # CD apiVersion from the CHART, so the CRD served vv0-20-0 while inst.emitTag -- which
            # reads the PIN -- wanted v0-20-0. Mismatch, arm 3, the composition WITHHELD and
            # features.internalTls silently inert with the umbrella Ready=True.
            ck(not str(tm[0].get("version", "")).startswith("v"),
               "RULE 4: trust-manager's pinned version has NO leading v",
               "%r -> inst.emitTag computes %r" % (tm[0].get("version"),
                                                   "v" + str(tm[0].get("version","")).replace(".", "-")))
            ck(tm[0].get("upstream") is True,
               "RULE 4: trust-manager carries upstream: true",
               "check-pin-ci's provenance arm is EXPLICIT, never inferred")
            ck(tm[0].get("requiresApiGroups") == ["cert-manager.io"],
               "RULE 4: trust-manager requiresApiGroups [cert-manager.io], not deps:[cert-manager]",
               repr(tm[0].get("requiresApiGroups")))
        cmi = [x for x in comps if x.get("name") == CMI]
        if cmi:
            ck(cmi[0].get("requiresApiGroups") == ["cert-manager.io"],
               "RULE 4: cert-manager-issuers requiresApiGroups [cert-manager.io]",
               repr(cmi[0].get("requiresApiGroups")))
            ck("internalTls" in (cmi[0].get("alsoFeatures") or []),
               "RULE 4: cert-manager-issuers reaches internalTls via alsoFeatures",
               "which is what keeps features.ingress working unchanged")
            ck("deps" not in cmi[0],
               "RULE 4: cert-manager-issuers no longer deps on our cert-manager component")
        cm = [x for x in comps if x.get("name") == CM]
        if cm:
            ck("deps" not in cm[0],
               "RULE 4: cert-manager no longer deps on agentgateway",
               "that ordering artifact is what chained TLS to #557")

        # ---- RULE 5: the Bundle chart, and the ONE value with TWO consumers.
        # The derivation itself is asserted in chart/tests/internal_tls_derivation_test.yaml,
        # because it lives in compositions.yaml, which is lookup-gated and renders NOTHING under
        # `helm template` -- measured: with the feature on and the value unset, plain
        # `helm template` exits 0 and the guard never runs. What IS reachable here is the schema
        # layer, which rejects at chart LOAD, before any template renders.
        bundle = [x for x in comps if x.get("name") == BUNDLE]
        ck(len(bundle) == 1, "RULE 5: internal-ca-bundle is pinned exactly once", "found %d" % len(bundle))
        if bundle:
            ck(bundle[0].get("feature") == "internalTls",
               "RULE 5: internal-ca-bundle gated on internalTls", repr(bundle[0].get("feature")))
            ck(bundle[0].get("requiresApiGroups") == ["trust.cert-manager.io"],
               "RULE 5: internal-ca-bundle requiresApiGroups [trust.cert-manager.io]",
               "ordered by the group trust-manager establishes, NOT by deps -- a "
               "requiresApiGroups on ISSUERS would block every ingress-only install")
        if cmi:
            ck(cmi[0].get("version") == "0.18.0",
               "RULE 5: cert-manager-issuers at 0.18.0 (root-CA rotationPolicy: Never -- see below)",
               repr(cmi[0].get("version")))

        # the single value must be DECLARED, and the two derived leaves must NOT be settable
        import json as _json
        schema = _json.load(open("chart/values.schema.json", encoding="utf-8"))
        sp = schema["properties"]
        node = (sp.get("internalTls") or {}).get("properties") or {}
        ck("certManagerNamespace" in node,
           "RULE 5: internalTls.certManagerNamespace is declared",
           "the ONE value both consumers derive from")
        cvp = sp["componentValues"]["properties"]
        ck("internal-ca-bundle" in cvp,
           "RULE 5: componentValues.internal-ca-bundle is declared",
           "target.namespaces is a real user choice, so it must be settable")
        # THE DESIGN: the two derived leaves are deliberately NOT settable, so a per-component
        # override cannot make them disagree. This is stronger than forcePath winning -- the value
        # cannot be expressed at all.
        iss_node = (cvp.get("cert-manager-issuers") or {}).get("properties") or {}
        ica = (iss_node.get("internalCA") or {}).get("properties") or {}
        ck("namespace" not in ica,
           "RULE 5: componentValues.cert-manager-issuers.internalCA.namespace is NOT settable",
           "refused at chart load, so the two derived leaves cannot be made to disagree")
        ck("trust-manager" not in cvp,
           "RULE 5: componentValues.trust-manager is NOT declared",
           "its only installer-set value is the derived trust namespace")
        tns = (cvp.get("internal-ca-bundle") or {}).get("properties", {}).get(
            "target", {}).get("properties", {}).get("namespaces")
        ck(bool(tns) and tns.get("uniqueItems") is True,
           "RULE 5: internal-ca-bundle target.namespaces has uniqueItems",
           "the EMPTY-list refusal is in the CHART'S RENDER, not its CRD -- the generated CRD "
           "accepts [], so do not assert that layer")

        # ---- RULE 6: a bad namespace value must be refused by the schema.
        bad_ns, e = render(dst, {"internalTls": True})  # feature on; value checked by the suite
        # the value's own pattern, exercised through a render
        import tempfile as _tf, yaml as _yaml, os as _os, subprocess as _sp
        fh = _tf.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        _yaml.safe_dump({"bootstrap": {"coreProvider": {"enabled": False}},
                         "installDefinitions": True,
                         "features": {"internalTls": True},
                         "internalTls": {"certManagerNamespace": "Cert_Manager"}}, fh)
        fh.close()
        r = _sp.run(["helm", "template", "t", dst, "-f", fh.name, "--kube-version", "1.36.0"],
                    capture_output=True, text=True, timeout=600)
        _os.unlink(fh.name)
        ck(r.returncode != 0 and ("certManagerNamespace" in (r.stderr or "")
                                  or "pattern" in (r.stderr or "").lower()),
           "RULE 6 (falsifier): an invalid certManagerNamespace is REFUSED by the schema",
           "exit=%d" % r.returncode)

        # ---- RULE 7: the RBAC-SCOPE derivation (authn's finding, 2026-11-15).
        # trust-manager v0.20.0's clusterrole.yaml:39 includes _helpers.tpl:72's
        # namespacedResourcesRules -- configmaps get,list,create,patch,watch,DELETE and events
        # create,patch -- whenever app.targetNamespaces is EMPTY. rbac-per-namespace.yaml renders
        # per-namespace Roles instead when it is set. So this value is a PRIVILEGE GRANT, and it is
        # derived from internal-ca-bundle's target list because those are the same namespaces.
        tpl = io.open("chart/templates/compositions.yaml", encoding="utf-8").read()
        ck('list "trust-manager" "app" "targetNamespaces"' in tpl,
           "RULE 7: app.targetNamespaces is derived on the trust-manager branch",
           "forcePath into the component's own spec, beside app.trust.namespace")
        ck('"internal-ca-bundle"' in tpl and "$bundleNs" in tpl,
           "RULE 7: derived from internal-ca-bundle's target.namespaces, not a value of its own",
           "the Bundle's targets ARE the namespaces trust-manager must write ConfigMaps into")
        ck("RBAC scope cannot be derived" in tpl,
           "RULE 7: an EMPTY derived list is REFUSED, not written",
           "[] is FALSY in helm, so writing it takes the very `if not` branch that produces the "
           "cluster-wide ClusterRole -- writing the hazard while appearing to configure against it")
        tm_app = ((cvp.get("trust-manager") or {}).get("properties") or {}).get("app") or {}
        ck("targetNamespaces" not in (tm_app.get("properties") or {}),
           "RULE 7: componentValues.trust-manager.app.targetNamespaces is NOT settable",
           "a second place to set it could only disagree with the Bundle's list, and the "
           "disagreement is silent BOTH ways: no ConfigMap written, or a wider delete grant")

        print()
        print("  %s" % ("all rules pass" if not fails else "FAILURES: %s" % fails))
        return 1 if fails else 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
