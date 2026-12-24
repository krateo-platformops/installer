#!/usr/bin/env python3
"""The step-up flow name the installer writes into selfservice-platform must be the one the PINNED realm chart really creates.

WHY IT EXISTS. chart/templates/_helpers.tpl (inst.realmStepUpPortalFlowAlias) writes parent-sso-step-up-flow-alias for
selfservice-krateo so that a customer's binding reaches the flow krateo-keycloak-realm binds to the portal client. That is
two copies of the realm chart's own behaviour: its default of stepUpLadder.flowAlias, and its rule for the name
(realmFlow on: <flowAlias>-levels, off: <flowAlias>). Nothing else compares them, so a realm release that changed either
would leave every new customer binding waiting for a flow that does not exist, with every other check green.

HOW. Not by comparing text. The pinned realm chart is pulled and RENDERED (helm template) with the ladder on, realmFlow on and off,
flowAlias unset and set; the flowAlias of the KeycloakClientFlowBinding that binds clientId krateo-portal (type browser)
is read from the render. The installer's own helper is RENDERED the same way, from a throw-away chart that carries this repository's
chart/templates/_helpers.tpl and chart/files, with the same settings. The two names must be equal in every case.

IT FAILS CLOSED. A chart that cannot be pulled or rendered, a render without exactly one portal binding, a helper that
renders nothing, or an empty case list is an INSTRUMENT failure, never a pass. The self-test (no registry, no helm) runs the
comparison with a wrong literal, a wrong suffix, a missing binding and an unreadable chart, and each must fail.

Usage:
  check-realm-stepup-alias.py                          pull the pinned chart (registry login needed, like check-chart-default-mirrors)
  check-realm-stepup-alias.py --realm-chart-dir DIR    use an unpacked realm chart (local runs)
  check-realm-stepup-alias.py --self-test              no registry, no helm
"""
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

PINS = "chart/files/component-pins.min.yaml"
HELPERS = "chart/templates/_helpers.tpl"
REALM = "krateo-keycloak-realm"
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"
PORTAL_CLIENT = "krateo-portal"
CUSTOM = "probe-flow"
# (realmFlow, flowAlias or None for unset)
CASES = [(False, None), (True, None), (False, CUSTOM), (True, CUSTOM)]


def sh(argv, timeout=300):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.stdout, p.returncode, p.stderr
    except subprocess.TimeoutExpired:
        return "", 124, "timeout"


def realm_values(real_flow, alias):
    ladder = {"enabled": True, "realmFlow": real_flow}
    if alias is not None:
        ladder["flowAlias"] = alias
    return {"realm": {"attributes": {"acr.loa.map": '{"silver":1,"gold":2}'}}, "stepUpLadder": ladder,
            "parentClient": {"redirectUris": ["https://cmp.example.com/auth?kind=oidc"]}}


def portal_alias(rendered):
    """The flowAlias of the one browser KeycloakClientFlowBinding of the portal client in a render; (alias, error)."""
    found = []
    try:
        for d in yaml.safe_load_all(rendered):
            if isinstance(d, dict) and d.get("kind") == "KeycloakClientFlowBinding":
                s = d.get("spec") or {}
                if s.get("clientId") == PORTAL_CLIENT and s.get("type") == "browser":
                    found.append(s.get("flowAlias"))
    except yaml.YAMLError as e:
        return None, "the render is not YAML: %s" % e
    if len(found) != 1 or not found[0]:
        return None, "expected exactly one browser flow binding of client %s, found %d" % (PORTAL_CLIENT, len(found))
    return str(found[0]), None


def render_realm(chart_dir, real_flow, alias):
    """(rendered text, None) or (None, error). The kinds the chart asks to be declared are passed as --api-versions."""
    with tempfile.TemporaryDirectory() as t:
        vf = os.path.join(t, "v.yaml")
        yaml.safe_dump(realm_values(real_flow, alias), open(vf, "w"))
        apis = []
        for _ in range(12):
            out, rc, err = sh(["helm", "template", "r", chart_dir, "-f", vf] + apis)
            if rc == 0:
                return out, None
            m = re.search(r"--api-versions (\S+)", err or "")
            if not m or m.group(1) in [a for a in apis]:
                return None, "helm template failed (rc=%s): %s" % (rc, (err or "").strip().replace("\n", " ")[:300])
            apis += ["--api-versions", m.group(1)]
        return None, "helm template kept asking for more API versions"


def render_helper(real_flow, alias):
    """(alias the installer helper gives, None) or (None, error), from a throw-away chart with this repository's helper."""
    with tempfile.TemporaryDirectory() as t:
        os.makedirs(os.path.join(t, "templates"))
        shutil.copytree("chart/files", os.path.join(t, "files"))
        shutil.copy(HELPERS, os.path.join(t, "templates", "_helpers.tpl"))
        shutil.copy("chart/values.yaml", os.path.join(t, "values.yaml"))
        open(os.path.join(t, "Chart.yaml"), "w").write("apiVersion: v2\nname: probe\nversion: 0.0.0\n")
        open(os.path.join(t, "templates", "out.yaml"), "w").write('apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n  alias: {{ include "inst.realmStepUpPortalFlowAlias" . | quote }}\n')
        ladder = {"enabled": True, "realmFlow": real_flow}
        if alias is not None:
            ladder["flowAlias"] = alias
        vf = os.path.join(t, "case.yaml")
        yaml.safe_dump({"features": {"keycloak": True}, "componentValues": {REALM: {"stepUpLadder": ladder}}}, open(vf, "w"))
        out, rc, err = sh(["helm", "template", "probe", t, "-f", vf])
        if rc != 0:
            return None, "helm template of the helper failed (rc=%s): %s" % (rc, (err or "").strip().replace("\n", " ")[:300])
        try:
            docs = [d for d in yaml.safe_load_all(out) if isinstance(d, dict) and d.get("kind") == "ConfigMap"]
        except yaml.YAMLError as e:
            return None, "the helper render is not YAML: %s" % e
        if len(docs) != 1 or "alias" not in (docs[0].get("data") or {}):
            return None, "the helper render has no alias"
        return str(docs[0]["data"]["alias"]), None


def evaluate(cases, realm_alias_for, helper_alias_for):
    """-> list of (kind, message); kind FAIL (the two disagree) or INSTRUMENT (could not check)."""
    out = []
    if not cases:
        return [("INSTRUMENT", "no case to compare")]
    for real_flow, alias in cases:
        tag = "realmFlow=%s flowAlias=%s" % ("on" if real_flow else "off", alias if alias is not None else "(unset)")
        r, err = realm_alias_for(real_flow, alias)
        if r is None:
            out.append(("INSTRUMENT", "%s: the realm chart: %s" % (tag, err)))
            continue
        h, err = helper_alias_for(real_flow, alias)
        if h is None:
            out.append(("INSTRUMENT", "%s: the installer helper: %s" % (tag, err)))
            continue
        if r != h:
            out.append(("FAIL", "%s: the pinned realm chart creates the portal flow %r but the installer writes %r "
                        "(chart/templates/_helpers.tpl, inst.realmStepUpPortalFlowAlias)." % (tag, r, h)))
    return out


def self_test():
    def realm_ok(rf, a):
        base = a or "krateo-portal-stepup"
        return (base + "-levels" if rf else base), None
    good = realm_ok
    cases = [
        ("equal in every case passes", realm_ok, good, None),
        ("a wrong default literal fails", realm_ok, lambda rf, a: ((("krateo-stepup" if a is None else a) + ("-levels" if rf else "")), None), "FAIL"),
        ("a wrong suffix fails", realm_ok, lambda rf, a: (((a or "krateo-portal-stepup") + ("-level" if rf else "")), None), "FAIL"),
        ("no suffix rule at all fails", realm_ok, lambda rf, a: ((a or "krateo-portal-stepup"), None), "FAIL"),
        ("a realm that changed its default fails", lambda rf, a: ((a or "krateo-portal-ladder") + ("-levels" if rf else ""), None), good, "FAIL"),
        ("an unreadable realm chart is an instrument failure", lambda rf, a: (None, "401"), good, "INSTRUMENT"),
        ("a helper that renders nothing is an instrument failure", realm_ok, lambda rf, a: (None, "rendered 0 lines"), "INSTRUMENT"),
    ]
    bad = 0
    for label, r, h, want in cases:
        res = evaluate(CASES, r, h)
        kinds = {k for k, _ in res}
        ok = (not res) if want is None else kinds == {want}
        print("  %s %s" % ("ok  " if ok else "FAIL", label))
        bad += 0 if ok else 1
    if evaluate([], realm_ok, good) != [("INSTRUMENT", "no case to compare")]:
        print("  FAIL an empty case list must not pass")
        bad += 1
    else:
        print("  ok   an empty case list is an instrument failure")
    ok_a = portal_alias("kind: KeycloakClientFlowBinding\nspec: {clientId: krateo-portal, type: browser, flowAlias: x-levels}\n")
    none_a = portal_alias("kind: ConfigMap\n")
    two_a = portal_alias("kind: KeycloakClientFlowBinding\nspec: {clientId: krateo-portal, type: browser, flowAlias: a}\n---\nkind: KeycloakClientFlowBinding\nspec: {clientId: krateo-portal, type: browser, flowAlias: b}\n")
    other = portal_alias("kind: KeycloakClientFlowBinding\nspec: {clientId: other, type: browser, flowAlias: a}\n")
    for label, got, want_ok in (("reads the one portal binding", ok_a, True), ("a render without it is an error", none_a, False),
                                ("two of them are an error", two_a, False), ("another client's binding is not the portal's", other, False)):
        good_ = (got[0] == "x-levels") if want_ok else (got[0] is None and got[1])
        print("  %s %s" % ("ok  " if good_ else "FAIL", label))
        bad += 0 if good_ else 1
    print("%d self-test checks, %d failed" % (len(cases) + 1 + 4, bad))
    return 1 if bad else 0


def pull_pinned(workdir):
    pins = {c["name"]: c for c in yaml.safe_load(io.open(PINS, encoding="utf-8"))["components"]}
    pin = pins.get(REALM)
    if pin is None:
        return None, "%s is not a pin in %s" % (REALM, PINS), None
    ref = "%s/%s" % ((pin.get("repo") or DEFAULT_REPO).rstrip("/"), pin.get("chart") or pin["name"])
    out, rc, err = sh(["helm", "pull", ref, "--version", pin["version"], "--untar", "--untardir", workdir])
    if rc != 0:
        return None, "helm pull %s --version %s failed (rc=%s): %s" % (ref, pin["version"], rc, (err or "").strip().replace("\n", " ")[:300]), pin["version"]
    d = os.path.join(workdir, pin.get("chart") or pin["name"])
    return (d, None, pin["version"]) if os.path.isdir(d) else (None, "the pulled chart directory %s is missing" % d, pin["version"])


def main(argv):
    if "--self-test" in argv:
        return self_test()
    with tempfile.TemporaryDirectory() as w:
        if "--realm-chart-dir" in argv:
            d, err, ver = argv[argv.index("--realm-chart-dir") + 1], None, "local"
        else:
            d, err, ver = pull_pinned(w)
        if d is None:
            print("::error::check-realm-stepup-alias INSTRUMENT: %s" % err)
            return 1
        cache = {}

        def realm_alias(rf, a):
            out, e = render_realm(d, rf, a)
            return (None, e) if out is None else portal_alias(out)
        res = evaluate(CASES, realm_alias, render_helper)
    for kind, msg in res:
        print("::error::check-realm-stepup-alias %s: %s" % (kind, msg))
    if res:
        return 1
    print("check-realm-stepup-alias: OK (%s %s: %d cases, the installer's flow name equals the one the realm chart creates)" % (REALM, ver, len(CASES)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
