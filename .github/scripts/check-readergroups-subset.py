#!/usr/bin/env python3
"""CI guard: a page chart's `readerGroups` must be a SUBSET of `componentValues.portal.readerGroups`.

THE MECHANISM IS AN AND, NOT A LIST OF INDEPENDENT GRANTS. The portal chart renders the shell (the
layout, the theme, the header, the sidebar Menu, the sidebar-nav RESTAction and the shared data
RESTActions every page reads). Its template `templates/rbac.shell-readers.yaml` (portal 1.8.284) says:

    a group with NO grant here gets no layout at all, so this is the floor beneath every page
    grant -- a group needs this AND the readerGroups of each page it should see. Empty by
    default, which grants nobody anything.

Every page chart (`dashboard-page`, `alerts-page`, ... and `portal-agents`) then renders its own
Role + RoleBinding in ITS OWN namespace for each group in its `readerGroups`. So a group listed in a
page's `readerGroups` but absent from the shell floor gets a page-level Role and STILL SEES NOTHING:
the shell never renders around it. That is a dead grant whose author believed they had granted
access. It grants LESS than intended, so it is NOT a security hole; it is a silent no-op, and
nothing logs it, which is why it needs a gate rather than a review comment.

MEASURED 2026-12-08 on the Installer CRD's SERVED version v0-3-754 (never the stored `vacuum`
version, a placeholder with no properties):

    057   floor [admins, sre]                 violations 0
            alerts-page [admins, sre]  incidents-page [admins, sre]
            marketplace-page [admins]  service-desk-page [admins, sre]
    demo  floor [admins, sre, tenants]        violations 3
            blueprints-page / compositions-page / dashboard-page   [admins, devs, tenants]
            -> `devs` is not in the floor

`devs` was confirmed dead on demo rather than granted by another path: enableCyberjokerUser was
False, the live Roles were admins-/sre-/tenants-read-portal-shell with no devs-read-portal-shell,
and `kubectl auth can-i --as-group=devs` answered no for configmaps and restactions in krateo-system.
Those three demo rows and 057's four are this gate's `--self-test` fixtures.

HARDCODED SHELL GRANTS ARE FLOOR TOO. Three groups can hold the shell by a path that is NOT
`readerGroups`, read in portal 1.8.284's templates, each behind a flag:
    devs    rbac.cyberjoker-rbac.yaml   when enableCyberjokerUser   (chart default false)
    sre     rbac.sre-rbac.yaml          when enableIncidentResponse  (chart default false)
            -- widgets.templates.krateo.io get/list + restactions get in the release namespace
    admins  rbac.admin-rbac.yaml        when enableAdminUser         (schema default true; cluster-admin)
The gate counts a group as floor when its flag is on, using `componentValues.portal.<flag>` and the
defaults above. Without this a cluster that turned the flag on would be refused for a grant that
works.

WHICH `readerGroups` ARE IN SCOPE. chart/values.schema.json declares 18 under componentValues; the
gate refuses to run if that set changes without this file being updated (see classify()).
  CHECKED against the floor:  portal itself (the floor), the sixteen `*-page` charts, `portal-agents`.
  portal-agents WAS READ, not assumed: portal-agents 1.8.284 `templates/rbac.page-readers.yaml`
    renders, per group, a Role `<g>-read-agents-pages` with widgets.templates.krateo.io get/list in
    its own namespace (krateo-agents) -- its header comment says "Same mechanism as every other page
    chart: the sidebar discovers the namespaces where the CALLER may `list` page roots". It is a
    page of the same shell, so the same AND applies.
  EXCLUDED, named:  agentiko-mcp-server `events.readerGroups`.
    Read: agentiko-mcp-server 0.3.1 `templates/events-restactions.yaml`. It renders, per group, a
    Role granting `get` on exactly ONE RESTAction (`agentiko-events-incidents` /
    `agentiko-events-compositions`, resourceNames-narrowed) in the chart's own namespace, and its
    values.yaml says it controls "who may read each RESTAction behind the snowplow events ... Empty:
    nobody can subscribe to that event". That is event-subscription access, not portal-page
    visibility: no shell is rendered around an events subscriber, so the AND does not apply. The
    shared key name is all it has in common. Its relationship to the pages ("each mirrors its
    portal page's readerGroups") is the opposite direction -- a mirror, not a floor.
  ALSO OUT OF SCOPE, not under componentValues: `components[].readerGroups` in the pin-entry schema
    is a per-blueprint Role reading compositiondefinitions in a blueprint namespace.

THE OPPOSITE DIRECTION IS REPORTED, NEVER FAILED. The subset check is one-directional by
construction: it sees a group in a page and not in the floor, and is blind to a page NARROWER than
the floor. On demo that hid the more consequential half: blueprints-page [admins, devs, tenants]
against floor [admins, sre, tenants] -- `sre` is in the floor and absent from the page, so `sre`
cannot open Blueprints whatever any other chart grants. A page deliberately narrower than the floor
is legitimate (marketplace-page is [admins] on 057), so this is printed as `INFO (not a failure)`
per page and never changes the exit code. It is decided by a person reading it, not by this gate.

EFFECTIVE VALUES, NOT JUST WHAT A VALUES FILE SETS. A page that sets no `readerGroups` takes, in
order: the installer schema default (none today), then ITS OWN CHART'S default. The dead grants hide
exactly in the pages nobody configured: measured 2026-12-08, six page charts default to
[admins, devs] (dashboard, compositions, blueprints, resources, search, audit) and eleven to
[admins]. On demo, 6 of 16 pages carry a dead `devs` -- three set in the CR (blueprints,
compositions, dashboard) and three by chart default (audit, resources, search); a values-only gate
sees half. So the gate PULLS each page chart at the version chart/files/component-pins.yaml names
(anonymous `helm pull`; the krateo-platformops charts are public) and reads its values.yaml. The
portal chart is pulled too, for its own `readerGroups` and the three flag defaults. A pull that fails
is a REFUSAL (exit 2), never a quiet fall back to values-only: a fast gate that checks nothing is
worse than a slow one that works.
Every printed value names its SOURCE, because the fix differs: a `cluster values` value is a cluster
edit; a `chart default <chart>@<ver>` value needs that page chart changed or an explicit override in
componentValues; `installer chart/values.yaml` is edited in this repo.

WHAT IT CANNOT SEE -- READ THIS BEFORE TRUSTING A GREEN TICK. This gate reads VALUES FILES, not live
clusters. It cannot see a cluster whose Installer CR was edited directly, which is EXACTLY HOW DEMO
GOT INTO THIS STATE: the repo's values were fine and the CR carried `devs` on three pages with no
`devs` in the floor. Point it at a cluster's values (`kubectl get installer ... -o yaml > cr.yaml`,
then pass cr.yaml) to check that cluster; a CI run on chart/values.yaml alone says nothing about it.
Also: it checks the NAMES, not whether the group exists in the identity provider.

USAGE
    check-readergroups-subset.py                      chart/values.yaml (chart defaults)
    check-readergroups-subset.py cluster-values.yaml  chart defaults, then that file layered over
                                                      (a Helm values file with componentValues:, or
                                                      an Installer CR with spec.componentValues:)
    check-readergroups-subset.py --self-test          fixtures; the detector must detect
    --chart-defaults-file F.json   TEST ONLY: {"<chart>": <its values.yaml as JSON>} instead of
                                   pulling; the self-test uses it, CI never does

EXIT: 0 clean, 1 a page grants a group the floor does not, 2 refusal (unreadable input, a
readerGroups site this file has not classified, or a self-test that did not detect).
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

import yaml

VALUES = "chart/values.yaml"
SCHEMA = "chart/values.schema.json"
PINS = "chart/files/component-pins.yaml"
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"
SHELL = "portal"
EXTRA_PAGES = ("portal-agents",)  # a page chart whose name does not end in -page
# sites that are NOT shell-floor-AND, by path under componentValues; see "EXCLUDED, named" above.
EXCLUDED = {
    ("agentiko-mcp-server", "events"): (
        "agentiko-mcp-server 0.3.1 templates/events-restactions.yaml: Role `get` on one "
        "RESTAction per group (event subscription), not portal-page visibility"
    ),
}
# hardcoded shell grants: group -> portal flag. Defaults come from the effective value of the flag
# (cluster values, then installer schema default, then the portal chart's own default).
IMPLIED = {"devs": "enableCyberjokerUser", "sre": "enableIncidentResponse", "admins": "enableAdminUser"}

SRC_CLUSTER = "cluster values"
SRC_INSTALLER = "installer chart/values.yaml"
SRC_SCHEMA = "installer schema default"


def is_page(name):
    return name.endswith("-page") or name in EXTRA_PAGES


def load_schema(schema_path=SCHEMA):
    return json.load(open(schema_path, encoding="utf-8"))["properties"]["componentValues"]["properties"]


def schema_sites(cvschema):
    """Every componentValues path whose node declares `readerGroups`. Derived from the schema so a
    new site cannot slip in unclassified."""
    out = []

    def walk(node, path):
        props = node.get("properties") or {}
        if "readerGroups" in props:
            out.append(path)
        for k, v in props.items():
            if isinstance(v, dict) and k != "readerGroups":
                walk(v, path + (k,))

    for comp, node in cvschema.items():
        walk(node, (comp,))
    return sorted(out)


def classify(sites):
    """(page_names, problems). A site that is none of shell / page / named-excluded is a refusal:
    assuming a shared key name means shared semantics is the mistake this gate exists because of."""
    pages, problems = [], []
    if (SHELL,) not in sites:
        problems.append("no componentValues.portal.readerGroups in the schema: nothing to be the floor")
    for p in sites:
        if p == (SHELL,):
            continue
        if len(p) == 1 and is_page(p[0]):
            pages.append(p[0])
        elif p in EXCLUDED:
            continue
        else:
            problems.append(
                "UNCLASSIFIED readerGroups site componentValues.%s: read its consuming template, "
                "then add it to the checked set (shell-floor AND) or to EXCLUDED with the file "
                "and the reason" % ".".join(p)
            )
    for p in EXCLUDED:
        if p not in sites:
            problems.append("EXCLUDED entry %s no longer matches a schema site; remove it" % ".".join(p))
    return sorted(pages), problems


def component_values(doc):
    if not isinstance(doc, dict):
        return {}
    if isinstance(doc.get("componentValues"), dict):
        return doc["componentValues"]
    spec = doc.get("spec")
    if isinstance(spec, dict) and isinstance(spec.get("componentValues"), dict):
        return spec["componentValues"]
    return {}


class Resolver:
    """The EFFECTIVE value of componentValues.<comp>.<key> and where it came from. Precedence:
    cluster values, installer chart/values.yaml, installer schema default, the component chart's own
    values.yaml. `chart_defaults` maps chart name -> (version, values dict)."""

    def __init__(self, cluster, installer, cvschema, chart_defaults):
        self.layers = [(SRC_CLUSTER, cluster), (SRC_INSTALLER, installer)]
        self.schema = cvschema
        self.chart = chart_defaults

    def get(self, comp, key):
        for src, cv in self.layers:
            node = cv.get(comp)
            if isinstance(node, dict) and key in node:
                return node[key], src
        node = (self.schema.get(comp) or {}).get("properties", {}).get(key)
        if isinstance(node, dict) and "default" in node:
            return node["default"], SRC_SCHEMA
        ver, vals = self.chart[comp]
        return (vals or {}).get(key), "chart default %s@%s" % (comp, ver)

    def groups(self, comp):
        v, src = self.get(comp, "readerGroups")
        return [str(g) for g in (v or [])], src


def floor_of(r):
    """-> (floor set, {group: source}, {implied group: flag}). Source is where a group's floor
    membership came from: a readerGroups value's source, or the flag."""
    groups, src = r.groups(SHELL)
    floor = {g: src for g in groups}
    implied = {}
    for g, flag in IMPLIED.items():
        v, fsrc = r.get(SHELL, flag)
        if bool(v):
            floor.setdefault(g, "portal.%s (%s)" % (flag, fsrc))
            implied[g] = "%s (%s)" % (flag, fsrc)
    return floor, implied


def check(r, pages):
    """-> dict(bad=[(page, group, source)], floor, implied, n, narrow={page: [group]}, srcs={page: src}).
    `narrow` (floor groups the page lacks) is INFORMATION ONLY and never a failure."""
    floor, implied = floor_of(r)
    bad, narrow, srcs = [], {}, {}
    for page in pages:
        pg, src = r.groups(page)
        srcs[page] = src
        bad += [(page, g, src) for g in pg if g not in floor]
        lacks = sorted(set(floor) - set(pg))
        if lacks:
            narrow[page] = lacks
    return dict(bad=bad, floor=floor, implied=implied, n=len(pages), narrow=narrow, srcs=srcs)


def fix_hint(page, g, src):
    if src == SRC_CLUSTER:
        return ("this value is a CLUSTER edit: add %r to portal.readerGroups there, or remove it "
                "from %s" % (g, page))
    if src.startswith("chart default"):
        return ("this value is the PAGE CHART's default, not anything a cluster set: change the %s "
                "chart, or override componentValues.%s.readerGroups, or add %r to portal.readerGroups"
                % (page, page, g))
    return "edit the value in %s, or add %r to portal.readerGroups" % (src, g)


def report(res):
    print("shell floor (portal.readerGroups plus flag-granted groups):")
    for g, src in sorted(res["floor"].items()):
        print("  %-10s via %s" % (g, src))
    print("%d page chart(s) checked on their EFFECTIVE readerGroups" % res["n"])
    for page, g, src in res["bad"]:
        print(
            "VIOLATION (FAILS THE BUILD) %s readerGroups lists %r [source: %s], not in the shell "
            "floor: the group gets the page Role and still sees nothing. Fix: %s."
            % (page, g, src, fix_hint(page, g, src))
        )
    for page, lacks in sorted(res["narrow"].items()):
        print(
            "INFO (not a failure, exit code unaffected) %s [source: %s] is narrower than the shell "
            "floor: %s can open the shell but not this page. Fine if intended."
            % (page, res["srcs"][page], lacks)
        )


def pin_versions(names):
    pins = yaml.safe_load(open(PINS, encoding="utf-8"))["components"]
    by = {c["name"]: c for c in pins}
    out = {}
    for n in names:
        if n not in by or not by[n].get("version"):
            raise KeyError("%s has no pinned version in %s" % (n, PINS))
        out[n] = (str(by[n]["version"]), by[n].get("repo", DEFAULT_REPO))
    return out


def pull_defaults(names):
    """helm pull each chart at its pinned version and read values.yaml. Any failure raises: there is
    no values-only fallback."""
    pv = pin_versions(names)

    def one(n):
        ver, repo = pv[n]
        with tempfile.TemporaryDirectory() as td:
            r = subprocess.run(["helm", "pull", "%s/%s" % (repo, n), "--version", ver, "--untar",
                                "--untardir", td], capture_output=True, text=True, timeout=180)
            if r.returncode != 0:
                raise RuntimeError("helm pull %s@%s failed: %s" % (n, ver, (r.stderr or r.stdout).strip()[-200:]))
            vf = pathlib.Path(td) / n / "values.yaml"
            if not vf.is_file():
                raise RuntimeError("%s@%s has no values.yaml" % (n, ver))
            return n, (ver, yaml.safe_load(vf.read_text(encoding="utf-8")) or {})

    with ThreadPoolExecutor(max_workers=8) as ex:
        return dict(ex.map(one, names))


# --- self-test fixtures ---------------------------------------------------------------------
# page chart defaults as MEASURED at 1.8.284: six carry [admins, devs], the rest [admins].
DEVS6 = ("dashboard-page", "compositions-page", "blueprints-page", "resources-page", "search-page", "audit-page")


def fake_charts(pages):
    out = {p: ("1.8.284", {"readerGroups": ["admins", "devs"] if p in DEVS6 else ["admins"]}) for p in pages}
    out[SHELL] = ("1.8.284", {"readerGroups": [], "enableCyberjokerUser": False,
                              "enableIncidentResponse": False, "enableAdminUser": True})
    return out


def _cv(floor, pages, **portal):
    cv = {"portal": dict(readerGroups=floor, **portal)}
    cv.update({p: {"readerGroups": g} for p, g in pages.items()})
    return cv


DEMO = _cv(["admins", "sre", "tenants"], {
    "blueprints-page": ["admins", "devs", "tenants"],
    "compositions-page": ["admins", "devs", "tenants"],
    "dashboard-page": ["admins", "devs", "tenants"],
}, enableCyberjokerUser=False)
C057 = _cv(["admins", "sre"], {
    "alerts-page": ["admins", "sre"], "incidents-page": ["admins", "sre"],
    "marketplace-page": ["admins"], "service-desk-page": ["admins", "sre"],
}, enableCyberjokerUser=True)


def self_test(pages, cvschema):
    fails = []
    ch = fake_charts(pages)

    def run(cv):
        return check(Resolver(cv, {}, cvschema, ch), pages)

    # demo: 6 of 16 dead devs -- 3 from the CR, 3 from chart defaults, each labelled by source
    res = run(DEMO)
    want = {(p, "devs", SRC_CLUSTER) for p in ("blueprints-page", "compositions-page", "dashboard-page")} | \
           {(p, "devs", "chart default %s@1.8.284" % p) for p in ("audit-page", "resources-page", "search-page")}
    if set(res["bad"]) != want:
        fails.append("demo: expected %s, got %s" % (sorted(want), sorted(res["bad"])))
    if res["n"] != len(pages) or res["n"] != 16:
        fails.append("demo: all 16 pages must be checked on effective values, got %d" % res["n"])
    # a values-only reading would see only the CR's three: prove the chart-default half is what's extra
    only_cr = check(Resolver(DEMO, {}, cvschema, {p: ("x", {"readerGroups": []}) for p in ch}), pages)
    if len(only_cr["bad"]) != 3:
        fails.append("control: CR-only reading must find 3, got %d" % len(only_cr["bad"]))
    # 057: devs is floor through the flag, so the chart-default devs grants are NOT dead
    res = run(C057)
    if res["bad"] or res["n"] != 16 or res["floor"].get("devs") is None:
        fails.append("057: want 0 violations over 16 pages with devs in the floor, got %s" % res["bad"])
    # the same page values with the flag off must fail, or the flag test proves nothing
    if not run(dict(C057, portal=dict(C057["portal"], enableCyberjokerUser=False)))["bad"]:
        fails.append("057 with enableCyberjokerUser=false must fail on the devs defaults")
    # a page NARROWER than the floor: INFO only (not a symmetric difference)
    # (the six devs-default pages are pinned to [admins, sre] so only the narrowness is under test)
    nar = _cv(["admins", "sre"], dict({p: ["admins", "sre"] for p in DEVS6}, **{"marketplace-page": ["admins"]}))
    res = run(nar)
    if res["bad"] or res["narrow"].get("marketplace-page") != ["sre"]:
        fails.append("narrower page: want no violation and INFO for sre, got %s %s" % (res["bad"], res["narrow"]))
    if run(DEMO)["narrow"].get("blueprints-page") != ["sre"]:
        fails.append("demo blueprints-page must report sre as floor-but-not-page")
    # portal-agents is a page; the excluded events site is never read as one
    pa = _cv([], {"portal-agents": ["tenants"]}, enableAdminUser=False)
    if [b[:2] for b in run(pa)["bad"] if b[0] == "portal-agents"] != [("portal-agents", "tenants")]:
        fails.append("portal-agents with an empty floor must be a violation")
    if "agentiko-mcp-server" in pages:
        fails.append("agentiko-mcp-server must not be a checked page")
    if not classify([("portal",), ("brand-new-thing",)])[1]:
        fails.append("classify must refuse an unclassified readerGroups site")
    if not classify([("portal",)])[1]:
        fails.append("classify must refuse a stale EXCLUDED entry")
    # end to end through the CLI: exit codes, sources and INFO text
    with tempfile.TemporaryDirectory() as d:
        cf = os.path.join(d, "charts.json")
        json.dump({k: [v[0], v[1]] for k, v in ch.items()}, open(cf, "w"))
        for name, cv, code in (("demo", DEMO, 1), ("c057", C057, 0), ("narrow", nar, 0)):
            f = os.path.join(d, name + ".yaml")
            with open(f, "w") as fh:
                yaml.safe_dump({"spec": {"componentValues": cv}}, fh)
            r = subprocess.run([sys.executable, os.path.abspath(__file__), f, "--chart-defaults-file", cf],
                               capture_output=True, text=True)
            out = r.stdout + r.stderr
            if r.returncode != code:
                fails.append("CLI %s: exit %d, wanted %d\n%s" % (name, r.returncode, code, out))
            if name == "demo" and ("source: chart default audit-page@1.8.284" not in out or
                                   "source: cluster values" not in out or "INFO (not a failure" not in out):
                fails.append("CLI demo output lacks source labels / INFO line:\n" + out)
            if name == "narrow" and "INFO (not a failure" not in out:
                fails.append("CLI narrow printed no INFO line:\n" + out)
    return fails


def main(argv):
    args, i, cfile = [], 0, None
    while i < len(argv):
        if argv[i] == "--chart-defaults-file":
            cfile = argv[i + 1]
            i += 1
        elif not argv[i].startswith("--"):
            args.append(argv[i])
        i += 1
    try:
        cvschema = load_schema()
        pages, problems = classify(schema_sites(cvschema))
        installer = component_values(yaml.safe_load(open(VALUES, encoding="utf-8")))
        cluster = component_values(yaml.safe_load(open(args[0], encoding="utf-8"))) if args else {}
    except (OSError, ValueError, KeyError, yaml.YAMLError) as e:
        print("REFUSED: cannot read inputs: %s" % e)
        return 2
    if problems:
        print("REFUSED:\n  " + "\n  ".join(problems))
        return 2
    if "--self-test" in argv:
        fails = self_test(pages, cvschema)
        if fails:
            print("SELF-TEST FAILED:\n  " + "\n  ".join(fails))
            return 2
        print("self-test ok: demo 6 dead (3 cluster + 3 chart default), 057 clean via the flag, "
              "narrower page INFO-only, %d checked page charts" % len(pages))
        return 0
    try:
        if cfile:
            raw = json.load(open(cfile, encoding="utf-8"))
            ch = {k: (v[0], v[1]) for k, v in raw.items()}
        else:
            ch = pull_defaults(pages + [SHELL])
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, yaml.YAMLError) as e:
        print("REFUSED: cannot resolve chart defaults (no values-only fallback): %s" % e)
        return 2
    res = check(Resolver(cluster, installer, cvschema, ch), pages)
    report(res)
    if res["bad"]:
        return 1
    print("OK (%s)" % ("cluster values layered over installer + chart defaults" if args
                       else "installer + chart defaults only; a cluster's own CR is not seen"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
