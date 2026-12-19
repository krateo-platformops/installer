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
  CHECKED against the floor:  portal itself (the floor), the sixteen `*-page` charts, `portal-agents`,
    and three NESTED `portal.readerGroups` sites (NESTED_PAGES): krateo-tag-governance, access-review
    and krateo-capability-roles. These are Administration pages of the same shell, so the same AND
    applies. VERIFIED against the unpublished charts' templates (read at named commits, since the
    versions introducing `portal.readerGroups` were not yet published; pins were tag-governance
    0.7.13, capability-roles 0.7.11, access-review 0.2.3). Each chart consumes the key in exactly one
    template, rendering per group a namespaced Role (get/list on the widget kinds that page renders,
    get on restactions) and a RoleBinding to that Group, in its own page namespace `portal.namespace`;
    no ClusterRole, nothing in the portal or release namespace:
      krateo-tag-governance    saas charts/krateo-tag-governance/templates/portal.namespace.yaml
                               branch feat/tag-governance-portal-namespace @ 3e8e230 (PR 33)
      krateo-capability-roles  saas charts/krateo-capability-roles/templates/portal.namespace.yaml
                               branch feat/capability-roles-portal-namespace-31 @ 20b5312 (PR 34)
      access-review            access-review helm/access-review/templates/portal.namespace.yaml
                               branch feat/access-review-portal-namespace @ f7c4825 (PR 15)
    Pages are Flex/PageHeader roots discovered by the shell sidebar, so the AND applies, unlike the
    excluded events site. Until the pins move the chart default is absent, so the effective value
    is empty and nothing is flagged.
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

A RATCHET FOR THE INSTALLER'S OWN DEFAULTS. With no cluster file the gate reads the installer's
defaults, and at portal 1.8.284 those are themselves non-subset: the floor is [admins] (portal's
readerGroups is [] and only enableAdminUser is on) while six page charts default to [admins, devs],
so a DEFAULT INSTALL ships six dead `devs` grants. Failing on them would leave main red; a warning
would decay unread. So they are enumerated in .github/readergroups-subset-baseline.json and the
gate is a RATCHET, in the shape check-componentvalues-coverage.py uses (a GENERATED json file with a
`_comment`, written by --write-baseline, compared by identity):
  * a NEW violation fails;
  * a baselined entry that is NO LONGER violated ALSO FAILS, telling the author to remove it, so the
    list can only shrink and a stale entry cannot mask a later regression;
  * an unchanged state passes.
An entry is keyed on page + group + SOURCE, never a count: a count passes when one violation is fixed
and another appears. The source is the KIND (`chart default <chart>`), with the chart version left
out, so an ordinary portal pin bump does not churn the baseline. When the last entry is fixed the
baseline is empty: delete it and the ratchet, and the gate is strict. The baseline applies ONLY when
no cluster file is given; a cluster file is judged strictly, every violation fails.
--write-baseline refuses an empty result, and `--expect N` makes it refuse any other count.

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
    --write-baseline [--expect N]  regenerate the baseline from the current defaults (no cluster file)
    --baseline F                   TEST ONLY: read this baseline file instead of the committed one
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
# page sites NESTED under componentValues.<chart>.portal rather than at the chart's top level. Listed
# explicitly (not by name pattern) so a new nested site is still refused until someone classifies it.
NESTED_PAGES = (
    ("krateo-tag-governance", "portal"),
    ("access-review", "portal"),
    ("krateo-capability-roles", "portal"),
)
# sites that are NOT shell-floor-AND, by path under componentValues; see "EXCLUDED, named" above.
EXCLUDED = {
    ("agentiko-mcp-server", "events"): (
        "agentiko-mcp-server 0.3.1 templates/events-restactions.yaml: Role `get` on one "
        "RESTAction per group (event subscription), not portal-page visibility"
    ),
    ("announcements",): (
        "announcements 0.2.151 templates/rbac.yaml: Role `get,list,watch` on Announcements and `get` on the two announcements "
        "RESTActions in the platform namespace, one RoleBinding subject per group (default system:authenticated): who may READ "
        "the notices, not who may open a portal page; the admin page's own readers are portal.adminGroups, a separate key"
    ),
}
# hardcoded shell grants: group -> portal flag. Defaults come from the effective value of the flag
# (cluster values, then installer schema default, then the portal chart's own default).
IMPLIED = {"devs": "enableCyberjokerUser", "sre": "enableIncidentResponse", "admins": "enableAdminUser"}

BASELINE = ".github/readergroups-subset-baseline.json"
SRC_CLUSTER = "cluster values"
SRC_INSTALLER = "installer chart/values.yaml"
SRC_SCHEMA = "installer schema default"


def is_page(name):
    return name.endswith("-page") or name in EXTRA_PAGES


def load_schema(schema_path=SCHEMA):
    return json.load(open(schema_path, encoding="utf-8"))["properties"]["componentValues"]["properties"]


def page_id(path):
    return ".".join(path)


def chart_of(page):
    return page.split(".")[0]


def dig(node, parts):
    for k in parts:
        if not isinstance(node, dict) or k not in node:
            return None
        node = node[k]
    return node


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
        elif p in NESTED_PAGES:
            pages.append(page_id(p))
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
    for p in NESTED_PAGES:
        if p not in sites:
            problems.append("NESTED_PAGES entry %s no longer matches a schema site; remove it" % ".".join(p))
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
        """`comp` may be dotted (`access-review.portal`) for a nested page site."""
        parts = comp.split(".")
        for src, cv in self.layers:
            node = dig(cv, parts)
            if isinstance(node, dict) and key in node:
                return node[key], src
        node = self.schema.get(parts[0])
        for k in parts[1:]:
            node = ((node or {}).get("properties") or {}).get(k)
        node = ((node or {}).get("properties") or {}).get(key)
        if isinstance(node, dict) and "default" in node:
            return node["default"], SRC_SCHEMA
        ver, vals = self.chart[parts[0]]
        return dig(vals or {}, parts[1:] + [key]), "chart default %s@%s" % (comp, ver)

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


def report(res, base=None):
    print("shell floor (portal.readerGroups plus flag-granted groups):")
    for g, src in sorted(res["floor"].items()):
        print("  %-10s via %s" % (g, src))
    print("%d page chart(s) checked on their EFFECTIVE readerGroups" % res["n"])
    for page, g, src in res["bad"]:
        if base is not None and vkey(page, g, src) in base:
            print("BASELINED (known, tracked in %s; does not fail) %s lists %r [source: %s]"
                  % (BASELINE, page, g, src))
            continue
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


def vkey(page, group, src):
    """Ratchet identity: page + group + source KIND (chart version dropped on purpose)."""
    return (page, group, src.split("@")[0])


def load_baseline(path):
    d = json.load(open(path, encoding="utf-8"))
    return {(e["page"], e["group"], e["source"]) for e in d["violations"]}


def compare(bad, base):
    """-> (new, fixed) as sorted key lists, both of which fail."""
    now = {vkey(*b) for b in bad}
    return sorted(now - base), sorted(base - now)


def write_baseline(res, expect, path=BASELINE):
    keys = sorted({vkey(*b) for b in res["bad"]})
    if not keys:
        print("REFUSED: refusing to write an EMPTY baseline: either every violation is fixed (delete "
              "the baseline and the ratchet) or this run measured nothing")
        return 2
    if expect is not None and len(keys) != expect:
        print("REFUSED: --expect %d but measured %d violations: %s" % (expect, len(keys), keys))
        return 2
    out = {
        "_comment": [
            "GENERATED by check-readergroups-subset.py --write-baseline. Do not hand-edit.",
            "Each entry is a page readerGroups value that is NOT in the shell floor at the installer's",
            "own defaults: a dead grant a default install ships. Keyed page + group + source kind",
            "(chart version omitted so a pin bump does not churn it). The gate fails on a NEW entry and",
            "ALSO on an entry here that is no longer violated (remove it): the list can only shrink.",
        ],
        "violations": [{"page": p, "group": g, "source": s} for p, g, s in keys],
    }
    pathlib.Path(path).write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("wrote %s: %d violation(s)" % (path, len(keys)))
    return 0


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
    out = {p: ("1.8.284", {"readerGroups": ["admins", "devs"] if p in DEVS6 else ["admins"]})
           for p in pages if "." not in p}
    # nested page sites: modelled as the post-bump chart default ([admins]) under `portal`
    for p in pages:
        if "." in p:
            out[chart_of(p)] = ("9.9.9", {"portal": {"readerGroups": ["admins"]}})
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
    if res["n"] != len(pages) or res["n"] != 20:
        fails.append("demo: all 20 pages (17 page charts incl. portal-agents, plus 3 nested) "
                     "must be checked on effective values, got %d" % res["n"])
    # a values-only reading would see only the CR's three: prove the chart-default half is what's extra
    only_cr = check(Resolver(DEMO, {}, cvschema, {p: ("x", {"readerGroups": []}) for p in ch}), pages)
    if len(only_cr["bad"]) != 3:
        fails.append("control: CR-only reading must find 3, got %d" % len(only_cr["bad"]))
    # 057: devs is floor through the flag, so the chart-default devs grants are NOT dead
    res = run(C057)
    if res["bad"] or res["n"] != 20 or res["floor"].get("devs") is None:
        fails.append("057: want 0 violations over 20 pages with devs in the floor, got %s" % res["bad"])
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
    # nested page sites: accepted when listed, refused when not, and checked against the floor
    nested = [("access-review", "portal"), ("krateo-tag-governance", "portal"),
              ("krateo-capability-roles", "portal")]
    if classify([("portal",), ("agentiko-mcp-server", "events")] + nested)[0] != sorted(page_id(n) for n in nested):
        fails.append("classify must return the three nested pages as checked pages")
    if not any("UNCLASSIFIED" in x for x in classify([("portal",), ("some-chart", "portal")])[1]):
        fails.append("classify must refuse a nested portal site that is not in NESTED_PAGES")
    # a nested page granting a group the floor lacks IS a violation, from the cluster and from a chart default
    dead = dict(DEMO, **{"access-review": {"portal": {"readerGroups": ["admins", "ghosts"]}}})
    bad = [b for b in run(dead)["bad"] if b[0] == "access-review.portal"]
    if bad != [("access-review.portal", "ghosts", SRC_CLUSTER)]:
        fails.append("nested page with a group outside the floor must be a violation, got %s" % bad)
    ch_dead = dict(ch, **{"krateo-tag-governance": ("9.9.9", {"portal": {"readerGroups": ["admins", "devs"]}})})
    bad = [b for b in check(Resolver({}, {}, cvschema, ch_dead), pages)["bad"] if b[0] == "krateo-tag-governance.portal"]
    if bad != [("krateo-tag-governance.portal", "devs", "chart default krateo-tag-governance.portal@9.9.9")]:
        fails.append("nested chart-default dead grant must be a violation, got %s" % bad)
    # RATCHET: the three transitions, each on the installer-defaults state (6 chart-default devs)
    defaults = run({})
    six = {vkey(*b) for b in defaults["bad"]}
    if len(six) != 6:
        fails.append("ratchet fixture: want 6 violations at defaults, got %d" % len(six))
    if compare(defaults["bad"], six) != ([], []):
        fails.append("ratchet unchanged: must be (no new, no fixed)")
    new, fixed = compare(defaults["bad"], six - {sorted(six)[0]})
    if len(new) != 1 or fixed:
        fails.append("ratchet NEW violation: must report 1 new, got %s %s" % (new, fixed))
    new, fixed = compare(defaults["bad"], six | {("x-page", "devs", "chart default x-page")})
    if new or len(fixed) != 1:
        fails.append("ratchet FIXED violation: a stale baseline entry must be reported, got %s %s" % (new, fixed))
    swap = (six - {sorted(six)[0]}) | {("x-page", "devs", "chart default x-page")}
    new, fixed = compare(defaults["bad"], swap)
    if len(new) != 1 or len(fixed) != 1:
        fails.append("ratchet SWAP (same count): must be 1 new AND 1 fixed, got %s %s" % (new, fixed))
    # the version must not be part of the identity (a pin bump must not churn the baseline)
    bumped = [(p, g, s.replace("1.8.284", "1.8.999")) for p, g, s in defaults["bad"]]
    if compare(bumped, six) != ([], []):
        fails.append("ratchet identity must ignore the chart version")
    # the committed baseline must exist, parse and be non-empty (an emptied one would read as green)
    try:
        b = load_baseline(BASELINE)
        if not b:
            fails.append("the committed baseline is EMPTY: if every violation is fixed, delete the ratchet")
    except (OSError, ValueError, KeyError) as e:
        fails.append("the committed baseline is unreadable: %s" % e)
    # write_baseline must refuse empty and a wrong --expect
    with tempfile.TemporaryDirectory() as d:
        bp = os.path.join(d, "b.json")
        if write_baseline(dict(bad=[]), None, bp) != 2 or os.path.exists(bp):
            fails.append("write_baseline must refuse an empty result")
        if write_baseline(defaults, 5, bp) != 2 or os.path.exists(bp):
            fails.append("write_baseline must refuse a wrong --expect")
        if write_baseline(defaults, 6, bp) != 0 or len(load_baseline(bp)) != 6:
            fails.append("write_baseline --expect 6 must write 6 entries")
        # CLI transitions through the real ratchet path (no cluster file)
        cfp = os.path.join(d, "charts.json")
        json.dump({k: [v[0], v[1]] for k, v in ch.items()}, open(cfp, "w"))
        full = json.load(open(bp))
        short = dict(full, violations=full["violations"][1:])
        extra = dict(full, violations=full["violations"] + [{"page": "x-page", "group": "devs", "source": "chart default x-page"}])
        for name, doc, code, needle in (("unchanged", full, 0, "ratchet: 6 known"),
                                        ("new", short, 1, "NEW violation"),
                                        ("fixed", extra, 1, "NO LONGER violated")):
            fp = os.path.join(d, name + ".json")
            json.dump(doc, open(fp, "w"))
            r = subprocess.run([sys.executable, os.path.abspath(__file__), "--baseline", fp,
                                "--chart-defaults-file", cfp], capture_output=True, text=True)
            if r.returncode != code or needle not in r.stdout:
                fails.append("CLI ratchet %s: exit %d (want %d), needle %r:\n%s" % (name, r.returncode, code, needle, r.stdout))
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


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-readergroups-subset.py", allow_abbrev=False,
                                 description="readergroups-subset gate. With no arguments, checks the installer's own defaults against the baseline ratchet; with a cluster values FILE, judges that file strictly.")
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    ap.add_argument("--chart-defaults-file", metavar="FILE", help="read chart defaults from this JSON file instead of pulling charts")
    ap.add_argument("--baseline", metavar="FILE", help="baseline file (default: the repo baseline)")
    ap.add_argument("--expect", type=int, metavar="N", help="with --write-baseline: the entry count the new baseline must have")
    ap.add_argument("--write-baseline", action="store_true", help="REWRITE the baseline from the installer's own defaults")
    ap.add_argument("cluster_values", nargs="?", help="a cluster's componentValues file, judged strictly (no baseline)")
    return ap.parse_args(argv)


def main(argv):
    pa = _parse_args(argv)
    args = [pa.cluster_values] if pa.cluster_values is not None else []
    cfile, bfile, expect = pa.chart_defaults_file, (pa.baseline if pa.baseline is not None else BASELINE), pa.expect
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
    if pa.self_test:
        fails = self_test(pages, cvschema)
        if fails:
            print("SELF-TEST FAILED:\n  " + "\n  ".join(fails))
            return 2
        print("self-test ok: demo 6 dead (3 cluster + 3 chart default), 057 clean via the flag, "
              "narrower page INFO-only, ratchet new/fixed/unchanged/swap, %d checked page charts" % len(pages))
        return 0
    try:
        if cfile:
            raw = json.load(open(cfile, encoding="utf-8"))
            ch = {k: (v[0], v[1]) for k, v in raw.items()}
        else:
            ch = pull_defaults(sorted({chart_of(p) for p in pages} | {SHELL}))
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, yaml.YAMLError) as e:
        print("REFUSED: cannot resolve chart defaults (no values-only fallback): %s" % e)
        return 2
    res = check(Resolver(cluster, installer, cvschema, ch), pages)
    if pa.write_baseline:
        if args:
            print("REFUSED: --write-baseline records the installer's own defaults; pass no cluster file")
            return 2
        return write_baseline(res, expect, bfile)
    if args:  # a cluster file is judged strictly: every violation fails, no baseline
        report(res)
        if res["bad"]:
            return 1
        print("OK (cluster values layered over installer + chart defaults; baseline not applied)")
        return 0
    try:
        base = load_baseline(bfile)
    except (OSError, ValueError, KeyError) as e:
        print("REFUSED: cannot read the baseline %s: %s" % (bfile, e))
        return 2
    report(res, base)
    new, fixed = compare(res["bad"], base)
    for p, g, src in new:
        print("::error::NEW violation %s lists %r [source kind: %s]: not in the baseline. Fix it; do "
              "not baseline it." % (p, g, src))
    for p, g, src in fixed:
        print("::error::baselined entry %s / %r [%s] is NO LONGER violated. That is good: remove it "
              "from %s (--write-baseline) so a later regression cannot hide behind it." % (p, g, src, BASELINE))
    if new or fixed:
        return 1
    print("OK (ratchet: %d known violation(s) unchanged; a cluster's own CR is not seen)" % len(base))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
