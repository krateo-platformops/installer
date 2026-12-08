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

WHAT IT CANNOT SEE -- READ THIS BEFORE TRUSTING A GREEN TICK. This gate reads VALUES FILES, not live
clusters. It cannot see a cluster whose Installer CR was edited directly, which is EXACTLY HOW DEMO
GOT INTO THIS STATE: the repo's values were fine and the CR carried `devs` on three pages with no
`devs` in the floor. Point it at a cluster's values (`kubectl get installer ... -o yaml > cr.yaml`,
then pass cr.yaml) to check that cluster; a CI run on chart/values.yaml alone says nothing about it.
Also: a page that sets no `readerGroups` takes its own chart's default (e.g. dashboard-page's
[admins, devs]), which is not in any values file this gate reads, so it is not checked. And the
gate checks only the NAMES, not whether the group exists in the identity provider.

USAGE
    check-readergroups-subset.py                      chart/values.yaml (chart defaults)
    check-readergroups-subset.py cluster-values.yaml  chart defaults, then that file layered over
                                                      (a Helm values file with componentValues:, or
                                                      an Installer CR with spec.componentValues:)
    check-readergroups-subset.py --self-test          fixtures; the detector must detect

EXIT: 0 clean, 1 a page grants a group the floor does not, 2 refusal (unreadable input, a
readerGroups site this file has not classified, or a self-test that did not detect).
"""
import json
import os
import subprocess
import sys
import tempfile

import yaml

VALUES = "chart/values.yaml"
SCHEMA = "chart/values.schema.json"
SHELL = "portal"
EXTRA_PAGES = ("portal-agents",)  # a page chart whose name does not end in -page
# component -> (path under componentValues.<component> to its readerGroups, reason) for sites that
# are NOT shell-floor-AND. Matched by path; see "EXCLUDED, named" in the docstring.
EXCLUDED = {
    ("agentiko-mcp-server", "events"): (
        "agentiko-mcp-server 0.3.1 templates/events-restactions.yaml: Role `get` on one "
        "RESTAction per group (event subscription), not portal-page visibility"
    ),
}
# hardcoded shell grants: group -> (portal flag, default when the key is unset)
IMPLIED = {
    "devs": ("enableCyberjokerUser", False),
    "sre": ("enableIncidentResponse", False),
    "admins": ("enableAdminUser", True),
}


def is_page(name):
    return name.endswith("-page") or name in EXTRA_PAGES


def schema_sites(schema_path=SCHEMA):
    """Every componentValues path whose node declares `readerGroups`: tuples ('portal',) or
    ('agentiko-mcp-server', 'events'). Derived from the schema so a new site cannot slip in."""
    s = json.load(open(schema_path, encoding="utf-8"))
    cv = s["properties"]["componentValues"]["properties"]
    out = []

    def walk(node, path):
        props = node.get("properties") or {}
        if "readerGroups" in props:
            out.append(path)
        for k, v in props.items():
            if isinstance(v, dict) and k != "readerGroups":
                walk(v, path + (k,))

    for comp, node in cv.items():
        walk(node, (comp,))
    return sorted(out)


def classify(sites):
    """Return (page_names, problems). A site that is none of shell / page / named-excluded is a
    refusal: assuming a shared key name means shared semantics is the mistake this gate exists
    because of."""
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


def layered(base, over):
    """Chart defaults overlaid by a cluster file, per component, per key (arrays are replaced, as
    in a Helm values merge)."""
    out = {k: dict(v) if isinstance(v, dict) else v for k, v in base.items()}
    for comp, node in over.items():
        if isinstance(node, dict) and isinstance(out.get(comp), dict):
            out[comp].update(node)
        else:
            out[comp] = node
    return out


def groups(cv, comp):
    node = cv.get(comp)
    if not isinstance(node, dict) or not isinstance(node.get("readerGroups"), list):
        return None
    return [str(g) for g in node["readerGroups"]]


def floor_of(cv):
    portal = cv.get(SHELL) if isinstance(cv.get(SHELL), dict) else {}
    floor = set(groups(cv, SHELL) or [])
    implied = {}
    for g, (flag, default) in IMPLIED.items():
        if bool(portal.get(flag, default)):
            floor.add(g)
            implied[g] = flag
    return floor, implied


def check(cv, pages):
    """-> (violations [(page, group)], floor, implied, n_pages_with_groups, narrow {page: [group]}).
    `narrow` (floor groups the page lacks) is INFORMATION ONLY and never a failure."""
    floor, implied = floor_of(cv)
    bad, n, narrow = [], 0, {}
    for page in pages:
        pg = groups(cv, page)
        if pg is None:
            continue
        n += 1
        bad += [(page, g) for g in pg if g not in floor]
        lacks = sorted(floor - set(pg))
        if lacks:
            narrow[page] = lacks
    return bad, floor, implied, n, narrow


def report(bad, floor, implied, n, narrow):
    print("shell floor (componentValues.portal.readerGroups + flag-granted): %s" % sorted(floor))
    for g, flag in sorted(implied.items()):
        print("  %s is floor via portal.%s, not via readerGroups" % (g, flag))
    print("%d page node(s) set readerGroups and were checked" % n)
    for page, g in bad:
        print(
            "VIOLATION (FAILS THE BUILD) componentValues.%s.readerGroups lists %r, which is not in "
            "componentValues.portal.readerGroups: the group gets the page Role and still sees "
            "nothing. Add %r to portal.readerGroups, or remove it from %s." % (page, g, g, page)
        )
    for page, lacks in sorted(narrow.items()):
        print(
            "INFO (not a failure, exit code unaffected) %s is narrower than the shell floor: "
            "%s can open the shell but not this page. Fine if intended." % (page, lacks)
        )


# --- self-test fixtures: demo's three rows are the positive case, 057's four the negative -------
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
})


def self_test(pages):
    fails = []
    bad, *_ = check(DEMO, pages)
    want = {("blueprints-page", "devs"), ("compositions-page", "devs"), ("dashboard-page", "devs")}
    if set(bad) != want:
        fails.append("demo fixture: expected exactly %s, got %s" % (sorted(want), sorted(bad)))
    bad, _f, _i, n, _w = check(C057, pages)
    if bad or n != 4:
        fails.append("057 fixture: expected 0 violations over 4 pages, got %s over %d" % (bad, n))
    # the flag-granted path must clear devs, or a cluster that turned the sample user on is refused
    on = dict(DEMO, portal=dict(DEMO["portal"], enableCyberjokerUser=True))
    if check(on, pages)[0]:
        fails.append("enableCyberjokerUser=true must put devs in the floor")
    # an empty floor must refuse every non-implied page group, and portal-agents must be a page
    bad, *_ = check(_cv([], {"portal-agents": ["tenants"]}, enableAdminUser=False), pages)
    if bad != [("portal-agents", "tenants")]:
        fails.append("portal-agents with an empty floor must be a violation, got %s" % bad)
    # the excluded events site must never be read as a page
    ev = dict(C057, **{"agentiko-mcp-server": {"events": {"readerGroups": {"incidents": ["x"]}}}})
    if check(ev, pages)[0]:
        fails.append("agentiko-mcp-server events.readerGroups must be excluded")
    # classify() must refuse an unclassified site and a stale exclusion
    if not classify([("portal",), ("brand-new-thing",)])[1]:
        fails.append("classify must refuse an unclassified readerGroups site")
    if not classify([("portal",)])[1]:
        fails.append("classify must refuse a stale EXCLUDED entry")
    # a page NARROWER than the floor: INFO only, and the CLI must still exit 0 (not a symmetric diff)
    nar = _cv(["admins", "sre"], {"marketplace-page": ["admins"]})
    bad, _f, _i, _n, narrow = check(nar, pages)
    if bad or narrow != {"marketplace-page": ["sre"]}:
        fails.append("narrower page: want no violation and INFO for sre, got %s %s" % (bad, narrow))
    _bad, _f, _i, _n, dn = check(DEMO, pages)
    if dn.get("blueprints-page") != ["sre"]:
        fails.append("demo blueprints-page must report sre as floor-but-not-page, got %s" % dn)
    # end to end through the CLI, so exit codes are tested and not just check()
    with tempfile.TemporaryDirectory() as d:
        for name, cv, code in (("demo", DEMO, 1), ("c057", C057, 0), ("narrow", nar, 0)):
            f = os.path.join(d, name + ".yaml")
            with open(f, "w") as fh:
                yaml.safe_dump({"spec": {"componentValues": cv}}, fh)
            r = subprocess.run([sys.executable, os.path.abspath(__file__), f],
                               capture_output=True, text=True)
            if name == "narrow" and "INFO (not a failure" not in r.stdout:
                fails.append("narrow fixture printed no INFO line:\n" + r.stdout)
            if name == "demo" and "INFO (not a failure" not in r.stdout:
                fails.append("demo fixture printed no INFO line for sre:\n" + r.stdout)
            if r.returncode != code or (code == 1 and "devs" not in r.stdout):
                fails.append("CLI on %s fixture: exit %d, wanted %d\n%s" % (name, r.returncode, code, r.stdout + r.stderr))
    return fails


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    try:
        pages, problems = classify(schema_sites())
        defaults = component_values(yaml.safe_load(open(VALUES, encoding="utf-8")))
        cv = layered(defaults, component_values(yaml.safe_load(open(args[0], encoding="utf-8")))) if args else defaults
    except (OSError, ValueError, KeyError, yaml.YAMLError) as e:
        print("REFUSED: cannot read inputs: %s" % e)
        return 2
    if problems:
        print("REFUSED:\n  " + "\n  ".join(problems))
        return 2
    if "--self-test" in argv:
        fails = self_test(pages)
        if fails:
            print("SELF-TEST FAILED:\n  " + "\n  ".join(fails))
            return 2
        print("self-test ok: demo's 3 rows detected, 057's 4 clean, %d checked page charts" % len(pages))
        return 0
    bad, floor, implied, n, narrow = check(cv, pages)
    report(bad, floor, implied, n, narrow)
    if bad:
        return 1
    print("OK (%s)" % ("values layered over chart defaults" if args else "chart defaults only; a cluster's own CR is not seen"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
