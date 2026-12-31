#!/usr/bin/env python3
"""CI guard: an `image` default's `tag` in the installer schema must EQUAL the component's pinned version.

THE DEFECT. componentValues.cmp-usage-collector declares `image` with a DEFAULT that carries a literal
tag. The chart makes `image` root-required with `tag` required inside it (minLength 1), crdgen keeps
`required` in the composition CRD, and the CR is built from componentValues -- never from the chart's
own values.yaml -- so the tag cannot be dropped from the default and cannot be blank. It is therefore a
HAND-KEPT COPY of the chart version. Nothing compared it to the pin. A pin bump that left it behind
(0.5.0 under a 0.6.0 pin) would have rendered the OLD image under the NEW chart, with every other gate
green: the CR validates, the chart renders, the pod runs.

WHAT THIS ASSERTS. For every `componentValues.<name>` node, at ANY depth, a property called `image`
whose `default` is an object carrying a `tag`: that tag must equal the version of the pin named
<name> in chart/files/component-pins.yaml.

THE COMPONENT LIST IS DERIVED, never written out. A literal list goes stale on every release and
nothing notices; walking the schema covers a future component that acquires such a default.

REFUSED, each named: a stale tag; a tag with NO matching pin (a rename or removal must not leave a
default that silently compares to nothing); a pin name that appears twice with different versions.
SKIPPED, not failed: a node with no `image` default, or a default with no `tag`.

FAIL-CLOSED. Fewer than MIN_NODES componentValues nodes scanned, or fewer than MIN_PINS pins parsed,
means the parse went stale, not that the fleet shrank. Finding ZERO matching defaults is legitimate
(the last one may be removed) and is reported, not failed: the floor is on what was SCANNED.

NOT ASSERTED: that the tag is pullable (check-pin-ci), or that a chart without a tag default is
right. Presence of a `default` on a root-required key is hack/chart-root-schema-gate.py's subject and
says nothing about whether it is correct.

SECOND HALF, THE CHART SIDE. The first half cannot see a chart that derives its image tag from its
own appVersion, because there is no `image` default to compare. Measured defect: chart 1.8.217 carried
appVersion 1.8.218 and rendered image :1.8.218, so pinning it would have put a different release on a
cluster under a patch number. Every existence check passed (charts pullable, images present, both with
the right revision label) because the upstream release passed an empty app_version and the shared
workflow defaulted to the repository's newest tag. Every check verified that the right artifacts
EXIST; none verified that the chart POINTS AT THEM.

For each pin CHANGED against the base ref (a (name, version) not present in the base's pins file, new
pins included; base from $BASE_REF or --base), pull the published chart, `helm template` it with default
values, and require every rendered image TAG to equal the pinned version.
  - renders no image (or only digest-pinned images): a named SKIP, printed, never a PASS;
  - chart cannot be pulled, or cannot be rendered: INSTRUMENT failure with the error quoted, never a
    silent pass (a render failure alone can be exempted by an explicit ALLOW entry);
  - divergence that is legitimate (appVersion != chart version, a third-party sidecar): an ALLOW entry
    {component, tag, reason}, matched on the EXACT rendered tag, reviewed in a diff. An entry that a
    changed pin did not need, or that names no pin, is an ERROR so dead exemptions do not collect.
No base ref (a push, not a pull request) is a printed SKIP. An unreadable base is REFUSED. Registry auth
is whatever `helm registry login` the workflow performed; this script never touches a credential.

USAGE  check-image-default-tag-equals-pin.py [--schema FILE] [--pins FILE] [--base REF] [--no-chart-side] | --self-test
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

import yaml

import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("chart_price_sets", os.path.join(os.path.dirname(os.path.abspath(__file__)), "chart_price_sets.py"))
_price_sets = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_price_sets)

SCHEMA = pathlib.Path("chart/values.schema.json")
PINS = pathlib.Path("chart/files/component-pins.yaml")
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"
MIN_NODES = 50   # componentValues nodes scanned; ~110 on 2026-12. Raise as it grows, never lower to pass.
MIN_PINS = 80


def find_image_defaults(node, path, out):
    """Collect (path, tag) for every `image` property whose default is an object with a `tag`."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            img = props.get("image")
            if isinstance(img, dict):
                d = img.get("default")
                if isinstance(d, dict) and "tag" in d:
                    out.append((path + ["image"], d["tag"]))
        for k, v in node.items():
            find_image_defaults(v, path + [k], out)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            find_image_defaults(v, path + [str(i)], out)


def pin_versions(items):
    d = {}
    for c in items:
        if isinstance(c, dict) and c.get("name") and c.get("version") is not None:
            d.setdefault(c["name"], []).append(str(c["version"]))
    return d


def load_pins(text):
    d = yaml.safe_load(text)
    items = d if isinstance(d, list) else (d.get("components") or d.get("pins") or [])
    return items


def evaluate(schema, items):
    """Return (problems, scanned_nodes, instances). Pure; the self-test drives it directly."""
    cv = (((schema.get("properties") or {}).get("componentValues") or {}).get("properties") or {})
    pins = pin_versions(items)
    problems, instances = [], 0
    for name, node in cv.items():
        found = []
        find_image_defaults(node, [], found)
        for path, tag in found:
            instances += 1
            where = "componentValues.%s (%s)" % (name, "/".join(path))
            vs = pins.get(name)
            if not vs:
                problems.append("%s carries image default tag %r but there is NO pin named %r" % (where, tag, name))
            elif len(set(vs)) > 1:
                problems.append("%s: pin %r appears with different versions %s, so the tag %r has no single version to equal" % (where, name, sorted(set(vs)), tag))
            elif str(tag) != vs[0]:
                problems.append("%s carries image default tag %r but %r is pinned at %s" % (where, tag, name, vs[0]))
    return problems, len(cv), instances


# ---------------------------------------------------------------------------------------------
# CHART-SIDE HALF: the image tag the PUBLISHED CHART RENDERS must equal the pinned chart version.
# ---------------------------------------------------------------------------------------------
UNRENDERABLE = "<unrenderable>"   # allowlist `tag` that exempts a chart `helm template` cannot render by default
NOTAG = "<no tag>"                # what an image ref with neither a tag nor a digest is recorded as

# EXPLICIT EXEMPTIONS, reviewed in a diff. Add one only for a divergence that is legitimate and explained.
# Each entry is {component, tag, reason}:
#   component  the pin name
#   tag        the EXACT rendered tag that is allowed to differ from the pin (or UNRENDERABLE). If the
#              chart later renders a different tag, the entry stops matching and the gate fails again.
#   reason     why equality does not hold for this chart, in words a reviewer can check.
# An entry that a changed pin did not need, or that names no pin, is REPORTED AS AN ERROR.
ALLOW = [
    {
        "component": "otel-collector-deployment",
        "tag": "1.0.11",
        "reason": (
            "The chart is versioned on a 0.3.x line while the image it ships (ghcr.io/krateo-platformops/"
            "otel-collector) is on a separate 1.0.x line, and appVersion deliberately tracks the IMAGE, "
            "not the chart: chart 0.3.31 rendered image 1.0.10 (appVersion 1.0.10), chart 0.3.32 renders "
            "1.0.11 (appVersion 1.0.11). This predates the pin; the gate only sees it now because it "
            "inspects only pins CHANGED against the base ref and this pin had not moved. The tag is "
            "exact on purpose: when the image moves, the entry stops matching and must be re-reviewed. "
            "The sibling charts otel-collector-daemonset, -tailsampling and -export carry appVersion "
            "0.158.0 and render NO first-party image, so the gate has nothing to compare; they are not "
            "exempt and must not be added here."
        ),
    },
    {
        "component": "krateo-sse-proxy",
        "tag": "1.11.2",
        "reason": (
            "The chart is versioned on a 0.1.x line while the image it ships (ghcr.io/krateo-platformops/"
            "sse-proxy) is on a separate 1.x line, and appVersion tracks the IMAGE, not the chart: chart "
            "0.1.37 rendered image 1.9.0 (appVersion 1.9.0), chart 0.1.43 renders 1.11.2 (appVersion "
            "1.11.2). The tag is exact on purpose: when the image moves, the entry stops matching and must "
            "be re-reviewed."
        ),
    },
    {
        "component": "external-secrets",
        "tag": "v2.15.0",
        "reason": (
            "Upstream's chart version and appVersion move together (chart 2.15.0 has appVersion v2.15.0), "
            "but the image tag carries a leading `v` that the chart version does not: the chart renders "
            "ghcr.io/external-secrets/external-secrets:v2.15.0 for the pin 2.15.0. The release is the same; "
            "only the spelling differs. The tag is exact on purpose: at the next bump the entry stops "
            "matching and must be re-reviewed."
        ),
    },
    {
        "component": "plugin-barman-cloud",
        "tag": "v0.16.0",
        "reason": (
            "UPSTREAM chart (oci://ghcr.io/cloudnative-pg/charts), versioned on its own 0.x line while the "
            "image it ships (ghcr.io/cloudnative-pg/plugin-barman-cloud) is the plugin's release, and "
            "appVersion tracks the IMAGE, not the chart: chart 0.9.0 renders v0.16.0 (appVersion v0.16.0), "
            "chart 0.8.0 rendered v0.15.0. The chart derives the tag from appVersion (image.tag is empty by "
            "default), so there is no `image` default to keep in step; the sidecar image rides in a "
            "ConfigMap (SIDECAR_IMAGE) at the same appVersion. The tag is exact on purpose: when the image "
            "moves, the entry stops matching and must be re-reviewed."
        ),
    },
    {
        "component": "keycloak",
        "tag": "26.8.3-0.3.1",
        "reason": (
            "The Keycloak SERVER image is versioned independently of the chart: the chart is on its own 0.x line while the image it renders "
            "(ghcr.io/krateo-blueprints/krateo-keycloak) is a Keycloak server build tagged "
            "<keycloak version>-<build revision>, and appVersion is not the chart version. The image "
            "and its digest are byte-identical in chart 0.5.3, 0.5.4, 0.6.0 and 0.7.0, so this predates the "
            "0.7.0 pin; the gate only sees it now because it inspects only pins CHANGED against the "
            "base ref and the tag is a server build, not a release of the chart. Chart 0.17.0 renders the "
            "image 26.8.3-0.3.0 (chart 0.19.0 renders 26.8.3-0.3.1; the same Keycloak 26.8.3; chart 0.16.0 rendered 26.8.3-0.2.2, 0.15.0 26.8.3-0.2.1, 0.14.0 26.8.3-0.2.0) while "
            "the chart stays on its own 0.x line, so the entry is re-reviewed and re-pinned to the new "
            "exact tag (an entry for a tag that is no longer rendered goes unused and the gate demands its removal). The tag "
            "is exact on purpose: when the image moves, the entry stops matching and must be re-reviewed."
        ),
    },
    {
        "component": "cloudnative-pg",
        "tag": "1.31.0",
        "reason": (
            "The chart is versioned on a 0.x line (0.30.0) while the operator image it ships "
            "(ghcr.io/cloudnative-pg/cloudnative-pg) is on the separate 1.x line, and appVersion tracks the "
            "IMAGE, not the chart: chart 0.29.1 rendered 1.30.1, chart 0.30.0 renders 1.31.0 (appVersion "
            "1.31.0). The tag is exact on purpose: when the operator moves, the entry stops matching and "
            "must be re-reviewed."
        ),
    },
]


def owned_prefixes(items):
    """Registry namespaces WE publish to, DERIVED from the pins' own `repo` keys (the registry authority)
    plus the default repo: `oci://ghcr.io/<org>/charts` -> `ghcr.io/<org>/`. A fourth registry is covered
    the day a pin names it. An image outside these is a third party's and out of scope by provenance."""
    out = set()
    for c in list(items) + [{"repo": DEFAULT_REPO}]:
        r = (c.get("repo") if isinstance(c, dict) else None) or ""
        m = re.match(r"^oci://([^/]+)/([^/]+)/", r.rstrip("/") + "/")
        if m:
            out.add("%s/%s/" % (m.group(1).lower(), m.group(2).lower()))
    return tuple(sorted(out))


def is_owned(ref, owned):
    return ref.lower().startswith(tuple(owned))


def parse_image_ref(ref):
    """(tag_or_None, has_digest). `repo:tag@sha256:..` carries both; `repo@sha256:..` has no tag."""
    has_digest = "@" in ref
    last = ref.split("@", 1)[0].rsplit("/", 1)[-1]
    return (last.split(":", 1)[1] if ":" in last else None), has_digest


def _walk_images(node, out):
    if isinstance(node, dict):
        v = node.get("image")
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
        elif isinstance(v, dict) and isinstance(v.get("repository"), str) and v["repository"].strip():
            # structured form {repository, tag}: a missing/empty tag is recorded as an untagged ref
            t = v.get("tag")
            out.append(v["repository"].strip() + (":%s" % t if t not in (None, "") else ""))
        for x in node.values():
            _walk_images(x, out)
    elif isinstance(node, list):
        for x in node:
            _walk_images(x, out)


def rendered_images(text):
    """Every string-valued `image` KEY in the rendered manifests, found STRUCTURALLY. A text regex
    matched `image: (` inside a prompt held in a string block and called it an untagged image.
    Raises ValueError when the render is not valid YAML: that is an instrument failure, not 'no image'."""
    out = []
    try:
        for doc in yaml.safe_load_all(text):
            _walk_images(doc, out)
    except yaml.YAMLError as e:
        raise ValueError("rendered output is not valid YAML: %s" % str(e).splitlines()[0])
    return out


def validate_allow(allow):
    """Named refusals for a malformed allowlist. Returns a list of problems."""
    probs, seen = [], set()
    for i, e in enumerate(allow):
        if not isinstance(e, dict) or not str(e.get("component") or "").strip() or not str(e.get("tag") or "").strip():
            probs.append("ALLOW[%d] must be a mapping with a non-empty component and tag: %r" % (i, e))
            continue
        if not str(e.get("reason") or "").strip():
            probs.append("ALLOW[%d] (%s) has NO reason; an exemption nobody explained is a blanket exemption" % (i, e["component"]))
        k = (e["component"], str(e["tag"]))
        if k in seen:
            probs.append("ALLOW[%d] duplicates %r" % (i, k))
        seen.add(k)
    return probs


def diff_pins(base_items, items):
    """Pins whose (name, version) is not in the base: changed OR newly added. Returns (changed, compared)."""
    before = {(c["name"], str(c["version"])) for c in base_items
              if isinstance(c, dict) and c.get("name") and c.get("version") is not None}
    changed = [c for c in items if isinstance(c, dict) and c.get("name") and c.get("version") is not None
               and (c["name"], str(c["version"])) not in before]
    return changed, len([c for c in items if isinstance(c, dict) and c.get("name")])


def evaluate_chart(pin, fetched, allow, owned=None):
    """One changed pin -> {status, detail, used}. status: PASS | FAIL | SKIP | INSTRUMENT.

    `fetched` = {images: [ref]|None, appVersion, pull_err, render_err}. PURE: the self-test feeds it
    synthetic data. "Renders no image" is SKIP and never PASS: a check that reads "I found nothing" as
    success approves anything."""
    name, ver = pin["name"], str(pin["version"])
    mine = {str(e["tag"]): e for e in allow if e.get("component") == name}
    if fetched.get("pull_err"):
        return {"status": "INSTRUMENT", "used": set(),
                "detail": "chart could not be PULLED, so nothing was verified: %s" % fetched["pull_err"]}
    av = fetched.get("appVersion")
    if fetched.get("render_err"):
        if UNRENDERABLE in mine:
            return {"status": "PASS", "used": {UNRENDERABLE},
                    "detail": "default render fails but ALLOWED (%s)" % mine[UNRENDERABLE]["reason"]}
        return {"status": "INSTRUMENT", "used": set(),
                "detail": "chart pulled but `helm template` could not render it with default values: %s" % fetched["render_err"]}
    owned = owned_prefixes([]) if owned is None else owned
    all_refs = fetched.get("images") or []
    dvals = [v for v in (fetched.get("derived_values") or []) if len(str(v)) >= MIN_DERIVED_LEN]
    tainted = [r for r in all_refs if PLACEHOLDER in r.lower() or any(str(v) in r for v in dvals)]
    if tainted:
        return {"status": "FAIL", "used": set(), "foreign": [],
                "detail": "CONTAMINATED: a synthetic placeholder or a value this gate DERIVED itself reached rendered image "
                          "reference(s) %s, so this render is not the real one and its images cannot be trusted. A derived "
                          "value is a reimplementation of the installer's logic and may have drifted; it must never feed an "
                          "image" % tainted}
    refs = [r for r in all_refs if is_owned(r, owned)]
    foreign = sorted({r for r in all_refs if not is_owned(r, owned)})
    tagged, digest_only = [], []
    for r in refs:
        tag, dig = parse_image_ref(r)
        if tag is None and dig:
            digest_only.append(r)
        else:
            tagged.append((r, tag if tag is not None else NOTAG))
    if not tagged:
        if digest_only:
            why = "renders only digest-pinned image(s) %s (no tag to compare)" % digest_only
        elif foreign:
            why = "renders no image of ours (only third-party, out of scope)"
        else:
            why = "renders no image"
        why += "; appVersion=%s" % (av if av else "absent")
        if av and str(av) != ver:
            why += " (differs from pin %s, but there is nothing rendered to compare)" % ver
        return {"status": "SKIP", "used": set(), "detail": why, "foreign": foreign}
    bad = sorted({(r, t) for r, t in tagged if t != ver})
    used, unexplained = set(), []
    for r, t in bad:
        if t in mine:
            used.add(t)
        else:
            unexplained.append((r, t))
    if unexplained:
        return {"status": "FAIL", "used": used, "detail":
                "pinned %s but the chart renders our image %s%s" % (ver, ", ".join("%s (tag %r)" % x for x in unexplained),
                                                          "; appVersion=%s" % av if av else ""), "foreign": foreign}
    note = "; digest-only ignored: %s" % digest_only if digest_only else ""
    if used:
        return {"status": "PASS", "used": used, "detail": "renders %d of our image(s); divergence ALLOWED: %s%s" % (
            len(tagged), "; ".join("%r: %s" % (t, mine[t]["reason"]) for t in sorted(used)), note), "foreign": foreign}
    return {"status": "PASS", "used": set(), "detail": "renders %d of our image(s), every tag == %s%s" % (len(tagged), ver, note), "foreign": foreign}


def evaluate_chart_side(changed, all_names, fetch, allow, owned=None):
    """Pure driver. fetch(pin) -> fetched dict. Returns (results, problems, notes)."""
    problems = validate_allow(allow)
    results, used_by = [], {}
    for pin in changed:
        r = evaluate_chart(pin, fetch(pin), allow, owned)
        r["pin"] = pin
        results.append(r)
        used_by.setdefault(pin["name"], set()).update(r["used"])
    changed_names = {p["name"] for p in changed}
    notes = []
    for e in allow:
        if not isinstance(e, dict) or not e.get("component"):
            continue
        c, t = e["component"], str(e.get("tag"))
        if c not in all_names:
            problems.append("ALLOW entry (%s, %s) names NO pin: a dead exemption; remove it" % (c, t))
        elif c in changed_names and t not in used_by.get(c, set()):
            problems.append("ALLOW entry (%s, %s) was UNUSED although %s changed in this PR: the chart no longer "
                            "needs it; remove it" % (c, t, c))
        elif c not in changed_names:
            notes.append("ALLOW entry (%s, %s) not exercised: %s did not change in this PR" % (c, t, c))
    for r in results:
        if r["status"] in ("FAIL", "INSTRUMENT"):
            problems.append("%s %s: %s %s" % (r["pin"]["name"], r["pin"]["version"], r["status"], r["detail"]))
    return results, problems, notes


# lowercase: charts validate DNS-label-shaped names, and an upper-case marker is refused by their own schema
PLACEHOLDER = "gate-synthetic-placeholder"
# A derived value shorter than this is NOT guarded against reaching an image reference: a 2-3 character string
# matches incidentally all over a render. INERT TODAY (the shortest derived value is 13 characters, a namespace),
# and the self-test FAILS if a real derived value ever falls under it, so a short one becomes a visible change.
MIN_DERIVED_LEN = 4

# CATEGORY 2 -- values only the ENVIRONMENT can supply, so there is no correct CI value. Each entry is
# {component, path, reason}: the value is always PLACEHOLDER, it is supplied ONLY where the path is still
# empty after the installer's own defaults and derivations (a value the installer derives is derived,
# NEVER placeheld), every path is PRINTED per chart, and a placeholder that reaches a rendered image
# reference is a FAIL. A blank reason is rejected. Reviewed in a diff.
SYNTHETIC = [
    {"component": "github-property-definitions", "path": "org", "value": "example-org",
     "reason": "the GitHub organisation the properties are defined in: environment-specific, no default on purpose, and the chart "
               "refuses a render without it while githubDefinitions is on (the chart default). A neutral name stands in for it; it feeds "
               "CustomProperty objects, never an image."},
    {"component": "github-property-definitions", "path": "configurationName", "value": "example-config",
     "reason": "the name of the CustomPropertyConfiguration the definitions use: no default on purpose, and the chart refuses a render "
               "without it while githubDefinitions is on. A neutral name stands in for it; it feeds CustomProperty objects, never an image."},
    {"component": "git-provider-token", "path": "privateKeyStore.name",
     "reason": "names the environment's ClusterSecretStore (a secret manager); the chart aborts without it and "
               "no CI value exists. It feeds an ExternalSecret reference, never an image."},
    {"component": "git-provider-token", "path": "privateKeyStore.remoteKey",
     "reason": "the secret-manager key holding the GitHub App's private key; environment-specific, no default, "
               "feeds an ExternalSecret remoteRef, never an image."},
    {"component": "git-provider-token", "path": "github.appID", "value": "0",
     "reason": "the GitHub App's numeric ID; the chart's schema demands ^[0-9]+$ so the text marker cannot be used. "
               "Feeds a generator spec, never an image. NOT covered by the contamination guard (a digit string "
               "cannot be told from a tag)."},
    {"component": "git-provider-token", "path": "github.installID", "value": "0",
     "reason": "the App's installation ID; numeric by schema, as appID. Feeds a generator spec, never an image. "
               "NOT covered by the contamination guard."},
    {"component": "git-provider-token", "path": "tokenSecretName",
     "reason": "name of the Secret the minted token is kept in; environment-chosen, no default, never an image."},
    {"component": "demo-pricing", "path": "priceSet", "value": _price_sets.SENTINEL,
     "reason": "demo-pricing 0.2.0 refuses a render with no priceSet (no default, no source in the installer) and refuses a name that is "
               "not one of the chart's own sets, so the placeholder marker cannot be used. The value is the sentinel of "
               "chart_price_sets.py, resolved against the PULLED chart (its first set, by file name) at render time: no set name is "
               "kept in this repository. Feeds a PriceList, never an image."},
    {"component": "trial-reaper", "path": "trial.defaultPlan", "value": "standard",
     "reason": "trial-reaper 0.2.169 refuses a render with no trial.defaultPlan, on purpose: a wrong silent value either ends tenants that "
               "should keep running or never ends any, so the chart has no default. The chart's schema allows trial or standard, so the "
               "text marker cannot be used. Feeds the tenant-onboarding ConfigMap, never an image."},
    {"component": "trial-reaper", "path": "trial.durationHours", "value": 168,
     "reason": "trial-reaper 0.2.169 refuses a render with no trial.durationHours, on purpose (no default, as trial.defaultPlan); the "
               "chart's schema demands a number. Feeds the tenant-onboarding ConfigMap, never an image. NOT covered by the "
               "contamination guard (a number cannot be told from a tag)."},
    {"component": "krateo-secret-stores", "path": "stores",
     "value": [{"name": "gate-synthetic-placeholder", "provider": {"gate-synthetic-placeholder": {"server": "https://gate-synthetic-placeholder.invalid"}},
                "conditions": [{"namespaces": ["gate-synthetic-placeholder"]}]}],
     "reason": "which secret stores exist is the operator's content: the installer's schema declares the path with no default "
               "and nothing in the installer derives it; the chart renders nothing without one. Shape forced by the chart's 0.9.0 schema (generic provider block, conditions required); "
               "feeds ClusterSecretStore objects, never an image."},
    {"component": "krateo-scheduled-export", "path": "exports",
     "value": [{"name": "gate-synthetic-placeholder", "schedule": "0 0 * * *",
                "target": {"apiVersion": "v1", "resource": "configmaps", "name": "gate-synthetic-placeholder"}}],
     "reason": "which exports exist is the operator's content: declared in the installer's schema with no default, opt-in via "
               "features.scheduledExport, never derived; the chart refuses an empty list. Feeds CronJob/RBAC objects; the image "
               "is the chart's own."},
    {"component": "otel-collector-export", "path": "destinations",
     "value": [{"name": "gate-synthetic-placeholder", "endpoint": "https://gate-synthetic-placeholder.invalid:4318"}],
     "reason": "where the telemetry is published to is the operator's content: declared in the installer's schema with no default, "
               "opt-in via features.otelExport, never derived, and the chart refuses an empty list (and the installer refuses "
               "the feature without destinations). Feeds the collector's exporter config and a NetworkPolicy, never an image; "
               "the image is the upstream collector at the chart's appVersion."},
    {"component": "internal-ca-bundle", "path": "target.namespaces", "value": ["gate-synthetic-placeholder"],
     "reason": "the namespaces that must trust the internal CA are the operator's choice: the installer's schema defaults "
               "the list to EMPTY and the installer itself refuses internalTls with an empty list rather than deriving one. "
               "Feeds a Bundle namespace selector, never an image."},
    {"component": "krateo-keycloak-realm", "path": "parentClient.redirectUris", "value": ["https://gate-synthetic-placeholder.invalid/auth"],
     "reason": "the portal's public URL(s): declared in the installer's schema with no default and referenced nowhere in the "
               "installer's templates, so not derived. The chart demands a scheme and host, hence a .invalid URL. Feeds a Keycloak "
               "client config, never an image."},
    {"component": "zendesk-organisations", "path": "organisations",
     "value": [{"name": "gate-synthetic-placeholder", "namespace": "gate-synthetic-placeholder",
                "tokenSecretRef": {"name": "gate-synthetic-placeholder"}}],
     "reason": "an organisation names a CUSTOMER's namespace and token: the installer's values.yaml DELIBERATELY ships no "
               "default (its comment says a default would wire other clusters into a test org), so it is per-install. "
               "zendesk.baseUrl, by contrast, IS an installer default and is used as such, not placeheld. Never an image."},
    {"component": "git-provider-token", "path": "tokenStoreName",
     "reason": "the ClusterSecretStore tenants read the token through; environment-chosen, no default, never an image."},
]


def validate_synthetic(entries, names):
    probs = []
    for i, e in enumerate(entries):
        if not isinstance(e, dict) or not str(e.get("component") or "").strip() or not str(e.get("path") or "").strip():
            probs.append("SYNTHETIC[%d] must have a component and a path: %r" % (i, e))
        elif not str(e.get("reason") or "").strip():
            probs.append("SYNTHETIC[%d] (%s %s) has NO reason; a placeholder nobody justified is a hidden fixture" % (i, e["component"], e["path"]))
        elif e["component"] not in names:
            probs.append("SYNTHETIC[%d] names component %r, which is not a pin: a dead entry; remove it" % (i, e["component"]))
    return probs


def deep_merge(base, over):
    """`over` wins; dicts merge recursively; any other type (lists included) is replaced whole, as a CR merge does."""
    out = dict(base)
    for k, v in over.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def kube_version_floor(chart_yaml_text):
    """(version, note): the lower bound of the chart's own `kubeVersion` constraint, to render at.
    Derived, never hardcoded: a literal would go stale the day a chart raises its floor. The installer
    renders against a real cluster that satisfies the constraint, so its floor is a faithful capability.
    No constraint (or no `>=` bound) -> (None, reason): helm's default is used, and the note says so."""
    try:
        kv = (yaml.safe_load(chart_yaml_text) or {}).get("kubeVersion")
    except yaml.YAMLError:
        kv = None
    if not kv:
        return None, "no kubeVersion constraint; helm default capabilities"
    m = re.search(r">=\s*v?(\d+)\.(\d+)(?:\.(\d+))?", str(kv))
    if not m:
        return None, "kubeVersion %r has no >= bound; helm default capabilities" % kv
    return "%s.%s.%s" % (m.group(1), m.group(2), m.group(3) or "0"), "kubeVersion %r -> rendered at its floor" % kv


def _get_path(d, parts):
    for p in parts:
        if not isinstance(d, dict) or p not in d:
            return None
        d = d[p]
    return d


def _set_path(d, parts, value):
    for p in parts[:-1]:
        if not isinstance(d.get(p), dict):
            d[p] = {}
        d = d[p]
    d[parts[-1]] = value


def build_values(pin, items, defaults, namespace, exposure, rel_path="", realm_cfg_name="", all_cv=None):
    """Values to render `pin` with. Returns (values, derived, synthetic, error).
    1. schema defaults (what the installer declares); 2. internalPeerUrls DERIVED exactly as
    chart/templates/compositions.yaml does (svc = entry.service or peer.svcMatch; port = shared exposure.port
    when exposure is LoadBalancer/NodePort and the peer is exposed, else entry.port or peer.exposePort;
    URL http://<svc>.<ns>.svc.cluster.local:<port>); 3. SYNTHETIC placeholders ONLY for still-empty paths.
    An underivable peer is an error (the installer fails there too), never a placeholder."""
    import copy
    vals = copy.deepcopy(defaults)
    derived, synthetic = [], []
    by = {c["name"]: c for c in items if isinstance(c, dict) and c.get("name")}
    is_lb = (exposure or {}).get("type") in ("LoadBalancer", "NodePort")
    for e in pin.get("internalPeerUrls") or []:
        peer = by.get(e.get("peer"))
        if not peer:
            return None, [], [], "internalPeerUrls path %s names peer %r, which is not a pin" % (e.get("path"), e.get("peer"))
        svc = e.get("service") or peer.get("svcMatch") or ""
        if is_lb and (exposure or {}).get("port") and peer.get("expose"):
            port = int(exposure["port"])
        else:
            port = int(e.get("port") or peer.get("exposePort") or 0)
        if not svc or not port:
            return None, [], [], ("internalPeerUrls path %s: peer %s gives service=%r port=%r; the installer fails to "
                                  "render this too, so it cannot be derived" % (e.get("path"), e.get("peer"), svc, port))
        url = "http://%s.%s.svc.cluster.local:%d" % (svc, namespace, port)
        _set_path(vals, e["path"].split("."), url)
        derived.append("%s=%s" % (e["path"], url))
    if pin["name"] == "keycloak-config-kog":
        # MIRRORS compositions.yaml's `if eq $c.name "keycloak-config-kog"` + inst.kogUrls (_helpers.tpl): the installer
        # forces baseUrl, tokenEndpoint and bootstrap.namespace from namespaces.krateo and keycloak's relativePath
        # (read from componentValues; "" when unset). admission.allowedNamespaces is derived only when
        # identity-lifecycle.agentClientRequests is on, which is not a default, so it is not mirrored.
        rel = str(rel_path or "").rstrip("/")
        for path, val in (("keycloak.baseUrl", "http://keycloak-service.%s.svc.cluster.local:8080%s" % (namespace, rel)),
                          ("auth.externalSecret.tokenEndpoint",
                           "http://keycloak-service.%s.svc.cluster.local:8080%s/realms/master/protocol/openid-connect/token" % (namespace, rel)),
                          ("auth.bootstrap.namespace", namespace)):
            _set_path(vals, path.split("."), val)
            derived.append("%s=%s" % (path, val))
    if pin["name"] == "identity-lifecycle":
        # MIRRORS compositions.yaml's `if eq $c.name "identity-lifecycle"` + inst.idlConfigRefs (_helpers.tpl): while the
        # realm component is a pin that is not registerOnly, the installer forces <feature>.kog.configurationRef to
        # name = componentValues['krateo-keycloak-realm'].configuration.name (non-empty string) else `keycloak-admin`,
        # namespace = the realm pin's `namespace` else namespaces.krateo. It applies to groupMemberships unless
        # groupMemberships.enabled is explicitly false, and to agentClientRequests while its `enabled` is true.
        # NOT mirrored: inst.compEnabled (this gate renders every changed pin as if its feature were on, as it does
        # for every other chart) and the installer's refusals (a differing explicit value; no realm component and no
        # explicit value) -- with no realm pin nothing is derived here and the chart's own refusal is what is reported.
        # BOUND to chart/tests/idl_configuration_ref_derivation_test.yaml by --self-test: drift from the installer fails there.
        realm = by.get("krateo-keycloak-realm")
        if realm and not realm.get("registerOnly"):
            rname = realm_cfg_name if isinstance(realm_cfg_name, str) and realm_cfg_name else "keycloak-admin"
            rns = realm.get("namespace") or namespace
            gm = vals.get("groupMemberships") if isinstance(vals.get("groupMemberships"), dict) else {}
            acr = vals.get("agentClientRequests") if isinstance(vals.get("agentClientRequests"), dict) else {}
            gm_off = "enabled" in gm and str(gm.get("enabled")).lower() == "false"
            acr_on = str(acr.get("enabled", False)).lower() == "true"
            for feat, applies in (("groupMemberships", not gm_off), ("agentClientRequests", acr_on)):
                if not applies:
                    continue
                for leaf, val in (("name", rname), ("namespace", rns)):
                    path = "%s.kog.configurationRef.%s" % (feat, leaf)
                    _set_path(vals, path.split("."), val)
                    derived.append("%s=%s" % (path, val))
    if pin["name"] == "break-glass":
        # MIRRORS compositions.yaml's `if and (eq $c.name "break-glass") $bgd.on` + inst.breakGlass (_helpers.tpl): the installer
        # writes the two source leaves, both ServiceAccount references and portal.enabled. certGroupPrefix and credentialsNamespace
        # are the componentValues['break-glass'] source (here already merged with the installer schema defaults in `defaults`) and are
        # only re-recorded, never invented: with either absent the installer REFUSES, and the chart's own default then renders.
        # authn SA name = serviceAccount.name, else authn.fullname (fullnameOverride; else the release name = the pin name when it
        # contains the chart's name (nameOverride, default the chart name); else <release>-<name>), trunc 63; namespace = authn pin's
        # `namespace` else namespaces.krateo. pamHop SA name = <agentgateway-policies fullname>-pam-hop (fullnameOverride, else
        # nameOverride, else the chart name), namespace likewise from that pin. NOT mirrored: inst.compEnabled and the installer's
        # refusals (scopes unset, differing authn.pam value, authn < 0.74.0): this gate renders every changed pin as if on, and the
        # chart's own default scopes render. BOUND to chart/tests/break_glass_derivation_test.yaml by --self-test.
        authn, agp = by.get("authn"), by.get("agentgateway-policies")
        if authn and agp:
            cvs = all_cv if isinstance(all_cv, dict) else {}
            acv = cvs.get("authn") if isinstance(cvs.get("authn"), dict) else {}
            gcv = cvs.get("agentgateway-policies") if isinstance(cvs.get("agentgateway-policies"), dict) else {}
            chart_a = acv.get("nameOverride") or authn.get("chart") or authn["name"]
            if acv.get("fullnameOverride"):
                full_a = str(acv["fullnameOverride"])[:63].rstrip("-")
            elif chart_a in authn["name"]:
                full_a = authn["name"][:63].rstrip("-")
            else:
                full_a = ("%s-%s" % (authn["name"], chart_a))[:63].rstrip("-")
            sa_a = ((acv.get("serviceAccount") or {}).get("name")) or full_a
            name_g = (gcv.get("nameOverride") or agp.get("chart") or agp["name"])[:63].rstrip("-")
            full_g = (gcv.get("fullnameOverride") or name_g)[:63].rstrip("-")
            for path, val in (("authn.serviceAccount.name", sa_a),
                              ("authn.serviceAccount.namespace", authn.get("namespace") or namespace),
                              ("pamHop.serviceAccount.name", full_g + "-pam-hop"),
                              ("pamHop.serviceAccount.namespace", agp.get("namespace") or namespace),
                              ("portal.enabled", True)):
                _set_path(vals, path.split("."), val)
                derived.append("%s=%s" % (path, val))
            for leaf in ("certGroupPrefix", "credentialsNamespace"):
                if isinstance(vals.get(leaf), str) and vals[leaf]:
                    derived.append("%s=%s" % (leaf, vals[leaf]))
    for e in SYNTHETIC:
        if e["component"] != pin["name"]:
            continue
        parts = e["path"].split(".")
        cur = _get_path(vals, parts)
        if cur in (None, "", [], {}):
            _set_path(vals, parts, e.get("value", PLACEHOLDER))
            synthetic.append(e["path"])
    return vals, derived, synthetic, None


def schema_defaults(schema, name):
    """Values the installer itself would send for component `name`: the node's own `default` (if an
    object) overlaid with each declared property's `default`. DERIVED from the schema, never a
    per-component table. Empty dict when the schema declares none."""
    node = (((schema.get("properties") or {}).get("componentValues") or {}).get("properties") or {}).get(name)
    if not isinstance(node, dict):
        return {}
    vals = dict(node["default"]) if isinstance(node.get("default"), dict) else {}
    for k, p in (node.get("properties") or {}).items():
        if isinstance(p, dict) and "default" in p:
            vals[k] = p["default"]
    return vals


def fetch_chart(pin, workdir, values=None):
    """Pull + render one pinned chart. Auth is whatever `helm registry login` the workflow did; this
    code never reads, sets or prints a credential."""
    base = (pin.get("repo") or DEFAULT_REPO).rstrip("/")
    ref = "%s/%s" % (base, pin.get("chart") or pin["name"])
    dest = pathlib.Path(workdir) / pin["name"]
    dest.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(["helm", "pull", ref, "--version", str(pin["version"]), "-d", str(dest), "--untar"],
                           capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"pull_err": "helm pull %s: %s" % (ref, e)}
    if r.returncode != 0:
        return {"pull_err": "helm pull %s --version %s exit %d: %s" % (ref, pin["version"], r.returncode, (r.stderr or "").strip()[:200])}
    chart_dirs = [p.parent for p in dest.glob("*/Chart.yaml")]
    if len(chart_dirs) != 1:
        return {"pull_err": "pulled archive did not unpack to exactly one chart directory (found %d)" % len(chart_dirs)}
    cdir = chart_dirs[0]
    try:
        values = _price_sets.resolve(values, cdir)
    except ValueError as e:
        return {"render_err": str(e)}
    try:
        av = (yaml.safe_load((cdir / "Chart.yaml").read_text(encoding="utf-8")) or {}).get("appVersion")
    except yaml.YAMLError:
        av = None
    try:
        cmd = ["helm", "template", pin["name"], str(cdir)]
        kv, kv_note = kube_version_floor((cdir / "Chart.yaml").read_text(encoding="utf-8"))
        if kv:
            cmd += ["--kube-version", kv]
        if values:
            vf = pathlib.Path(workdir) / (pin["name"] + ".values.json")
            vf.write_text(json.dumps(values), encoding="utf-8")   # JSON is YAML
            cmd += ["-f", str(vf)]
        t = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"appVersion": av, "render_err": "helm template: %s" % e}
    if t.returncode != 0:
        return {"appVersion": av, "render_err": "helm template exit %d: %s" % (t.returncode, (t.stderr or "").strip()[:200])}
    try:
        return {"appVersion": av, "images": rendered_images(t.stdout), "kube_note": kv_note if kv else None}
    except ValueError as e:
        return {"appVersion": av, "render_err": str(e)}


def read_base_pins(base_ref):
    """Pins at BASE_REF, or (None, error). A base that cannot be read is REFUSED, never 'nothing changed'."""
    p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "%s^{commit}" % base_ref], capture_output=True, text=True)
    sha = p.stdout.strip()
    if p.returncode != 0 or not sha:
        return None, None, "base ref %r does not resolve to a commit (git rev-parse exit %d)" % (base_ref, p.returncode)
    s = subprocess.run(["git", "show", "%s:%s" % (sha, PINS.as_posix())], capture_output=True, text=True)
    if s.returncode != 0:
        return None, sha, "%s cannot be read at %s: %s" % (PINS, sha, s.stderr.strip()[:200])
    return load_pins(s.stdout), sha, None


def run_chart_side(pins_path, base_ref, schema=None, only=None):
    items = [c for c in load_pins(pins_path.read_text(encoding="utf-8")) if isinstance(c, dict) and c.get("name")]
    if len(items) < MIN_PINS:
        print("::error::chart-side: parsed %d pin(s), floor is %d. The parse went stale; a gate that inspects "
              "nothing must FAIL." % (len(items), MIN_PINS))
        return 1
    if only:
        # explicit pins, no base: check these NOW (a developer's pre-bump look), named on the output
        want = [n for n in only]
        changed = [c for c in items if c["name"] in want]
        missing = sorted(set(want) - {c["name"] for c in changed})
        if missing:
            print("::error::--only names no pin: %s" % ", ".join(missing))
            return 1
        sha = compared = None
        print("  chart-side: --only %s (%d pin(s), no base ref)" % (",".join(want), len(changed)))
    elif not base_ref:
        print("  chart-side: SKIPPED -- no base ref (BASE_REF unset, no --base). Not a pull request, so there is no "
              "'changed pin' to render. This is a SKIP, not a pass.")
        return 0
    if not only:
        base_items, sha, err = read_base_pins(base_ref)
        if err:
            print("::error::chart-side REFUSED -- base unreadable: %s. This is NOT 'no pin changed'. The workflow must "
                  "fetch the base branch first." % err)
            return 1
        changed, compared = diff_pins(base_items, items)
        print("  chart-side: %d changed of %d pins compared against %s @ %s" % (len(changed), compared, base_ref, sha))
    vf = pins_path.parent.parent / "values.yaml"
    try:
        top = yaml.safe_load(vf.read_text(encoding="utf-8")) or {}
        namespace = top["namespaces"]["krateo"]
        exposure = top.get("exposure") or {}
    except (OSError, KeyError, TypeError, yaml.YAMLError) as e:
        print("::error::chart-side REFUSED -- cannot read the installer's namespaces.krateo / exposure from %s (%s); "
              "internalPeerUrls cannot be derived faithfully without them." % (vf, e))
        return 1
    names = {c["name"] for c in items}
    sprobs = validate_synthetic(SYNTHETIC, names)
    meta = {}

    def fetch(pin):
        base = deep_merge(((top.get("componentValues") or {}).get(pin["name"]) or {}), schema_defaults(schema or {}, pin["name"]))
        rel = (((top.get("componentValues") or {}).get("keycloak") or {}).get("keycloak") or {}).get("http", {}).get("relativePath", "")
        rcfg = (((top.get("componentValues") or {}).get("krateo-keycloak-realm") or {}).get("configuration") or {}).get("name", "")
        vals, derived, synth, err = build_values(pin, items, base, namespace, exposure, rel, rcfg, top.get("componentValues") or {})
        if err:
            return {"render_err": err}
        vy = (top.get("componentValues") or {}).get(pin["name"])
        if vy:
            derived = ["chart/values.yaml componentValues defaults: %s" % ", ".join(sorted(vy))] + derived
        meta[pin["name"]] = (derived, synth)
        f = fetch_chart(pin, wd, vals)
        f["synthetic"] = synth
        f["derived_values"] = [x.split("=", 1)[1] for x in derived if "=" in x and not x.startswith("chart/values.yaml")]
        if f.get("kube_note"):
            meta[pin["name"]] = (meta[pin["name"]][0] + [f["kube_note"]], synth)
        return f

    with tempfile.TemporaryDirectory(prefix="chart-tag-") as wd:
        results, problems, notes = evaluate_chart_side(changed, names, fetch, ALLOW, owned_prefixes(items))
    problems = sprobs + problems
    for r in results:
        print("  %-10s %s %s: %s" % (r["status"], r["pin"]["name"], r["pin"]["version"], r["detail"]))
    for n in notes:
        print("  note: " + n)
    for r in results:
        d, sy = meta.get(r["pin"]["name"], ([], []))
        if d:
            print("  derived  %s: %s" % (r["pin"]["name"], "; ".join(d)))
        if sy:
            print("  SYNTHETIC %s: %s supplied with placeholder values (NOT a real render; reasons in SYNTHETIC)" % (r["pin"]["name"], ", ".join(sy)))
    ext = [(r["pin"]["name"], r["foreign"]) for r in results if r.get("foreign")]
    if ext:
        print("  third-party images (NOT ours, out of scope, informational only):")
        for n, fs in ext:
            print("    %s: %s" % (n, ", ".join(fs)))
    skips = sum(1 for r in results if r["status"] == "SKIP")
    if problems:
        print("::error::%d chart-side problem(s):" % len(problems))
        for p in problems:
            print("::error::  " + p)
        print("::error::The published chart must POINT AT the pinned release, not merely exist. If the divergence "
              "is legitimate, add an ALLOW entry with component, exact tag and reason in a reviewed diff.")
        return 1
    print("check-image-default-tag-equals-pin (chart side): OK -- %d changed pin(s): %d PASS, %d SKIP (verified nothing; "
          "named above), 0 failures" % (len(changed), len(changed) - skips, skips))
    return 0


def run(schema_path, pins_path):
    if not schema_path.is_file() or not pins_path.is_file():
        print("::error::%s or %s not found -- run from the repo root" % (schema_path, pins_path))
        return 1
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    items = load_pins(pins_path.read_text(encoding="utf-8"))
    problems, nodes, inst = evaluate(schema, items)
    print("  componentValues nodes scanned: %d; pins parsed: %d; image defaults with a tag: %d" % (nodes, len(items), inst))
    if nodes < MIN_NODES or len(items) < MIN_PINS:
        print("::error::scanned %d node(s) / %d pin(s), floors are %d / %d. The parse went stale or a file was "
              "truncated; a gate that inspects nothing must FAIL." % (nodes, len(items), MIN_NODES, MIN_PINS))
        return 1
    if problems:
        print("::error::%d image default tag(s) disagree with the pins:" % len(problems))
        for p in problems:
            print("::error::  " + p)
        print("::error::The tag is a hand-kept copy of the chart version (it cannot be dropped or blanked: the "
              "chart requires it). Move it in the same PR as the pin.")
        return 1
    print("check-image-default-tag-equals-pin: OK -- %d image default(s) with a tag, all equal to their pin" % inst)
    return 0


def self_test():
    def schema(n_filler, **comps):
        cv = {"f%d" % i: {"type": "object"} for i in range(n_filler)}
        cv.update(comps)
        return {"properties": {"componentValues": {"properties": cv}}}

    def node(tag=None, nested=False, has_default=True):
        img = {"type": "object"}
        if has_default:
            img["default"] = {"repository": "r"} if tag is None else {"repository": "r", "tag": tag}
        n = {"type": "object", "properties": {"image": img}}
        return {"type": "object", "properties": {"deep": n}} if nested else n

    pin = lambda n, v: {"name": n, "version": v}
    bad = 0

    def case(label, want_problems, got, must_name=None):
        nonlocal bad
        ok = (len(got) == want_problems) and (must_name is None or any(must_name in g for g in got))
        bad += 0 if ok else 1
        print("  %-4s %s%s" % ("ok" if ok else "FAIL", label, "" if ok else "   <-- got %r" % (got,)))

    case("a matching tag passes", 0, evaluate(schema(0, a=node("1.2.3")), [pin("a", "1.2.3")])[0])
    case("a stale tag fails and NAMES the component", 1, evaluate(schema(0, a=node("1.2.2")), [pin("a", "1.2.3")])[0], "componentValues.a")
    case("the stale tag and the pin are both printed", 1, evaluate(schema(0, a=node("0.5.0")), [pin("a", "0.6.0")])[0], "'0.5.0' but 'a' is pinned at 0.6.0")
    case("a component with NO image default is skipped, not failed", 0, evaluate(schema(0, a=node(has_default=False)), [pin("a", "1.2.3")])[0])
    case("an image default with NO tag is skipped", 0, evaluate(schema(0, a=node(None)), [pin("a", "1.2.3")])[0])
    case("a tag with NO matching pin fails, not passes silently", 1, evaluate(schema(0, a=node("1.2.3")), [pin("b", "1.2.3")])[0], "NO pin named 'a'")
    case("a DEEPLY nested image default is found (derived, not path-hardcoded)", 1, evaluate(schema(0, a=node("1.0.0", nested=True)), [pin("a", "2.0.0")])[0], "deep/image")
    case("a blank tag fails against any pin", 1, evaluate(schema(0, a=node("")), [pin("a", "1.2.3")])[0])
    case("a pin listed twice with different versions fails", 1, evaluate(schema(0, a=node("1.2.3")), [pin("a", "1.2.3"), pin("a", "1.2.4")])[0], "different versions")
    case("TWO components, one stale: exactly the stale one is named", 1,
         evaluate(schema(0, a=node("1.0.0"), b=node("2.0.0")), [pin("a", "1.0.0"), pin("b", "2.0.1")])[0], "componentValues.b")
    case("a future component that acquires a default is covered with no list edit", 1,
         evaluate(schema(0, brand_new=node("9.9.9")), [pin("brand_new", "9.9.8")])[0], "brand_new")

    # fail-closed floors, through run() on temp files
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        (d / "s.json").write_text(json.dumps(schema(2, a=node("1.0.0"))))
        (d / "p.yaml").write_text(yaml.safe_dump([pin("a", "1.0.0")]))
        rc = run(d / "s.json", d / "p.yaml")
        ok = rc == 1
        bad += 0 if ok else 1
        print("  %-4s a tiny schema/pins pair trips the fail-closed floor" % ("ok" if ok else "FAIL"))
        (d / "s.json").write_text(json.dumps(schema(MIN_NODES, a=node("1.0.0"))))
        (d / "p.yaml").write_text(yaml.safe_dump([pin("a", "1.0.0")] + [pin("x%d" % i, "1.0.0") for i in range(MIN_PINS)]))
        ok = run(d / "s.json", d / "p.yaml") == 0
        bad += 0 if ok else 1
        print("  %-4s a floor-clearing matching pair passes through run()" % ("ok" if ok else "FAIL"))
        (d / "s.json").write_text(json.dumps(schema(MIN_NODES, a=node("0.9.0"))))
        ok = run(d / "s.json", d / "p.yaml") == 1
        bad += 0 if ok else 1
        print("  %-4s a floor-clearing STALE pair fails through run()" % ("ok" if ok else "FAIL"))

    # ---- chart-side: synthetic chart data, NO network, NO credentials ----
    pn = lambda n, v: {"name": n, "version": v}
    fx = lambda images=None, av=None, **kw: dict({"images": images, "appVersion": av}, **kw)
    OWN = ("ghcr.io/o/",)
    ALW = lambda c, t, reason="chart ships a sidecar at its own version": {"component": c, "tag": t, "reason": reason}

    def chart_case(label, pin, fetched, allow, want_status, must=None, want_used=None):
        nonlocal bad
        r = evaluate_chart(pin, fetched, allow, OWN)
        ok = r["status"] == want_status and (must is None or must in r["detail"]) and (want_used is None or r["used"] == want_used)
        bad += 0 if ok else 1
        print("  %-4s %s%s" % ("ok" if ok else "FAIL", label, "" if ok else "   <-- got %r" % (r,)))

    F = "ghcr.io/o/frontend:"
    chart_case("chart-side: rendered tag == pin passes", pn("a", "1.8.217"), fx([F + "1.8.217"], "1.8.217"), [], "PASS")
    # the motivating defect: chart 1.8.217 whose appVersion is 1.8.218
    chart_case("chart-side: rendered tag != pin FAILS and names both (the 1.8.217 -> 1.8.218 defect)", pn("a", "1.8.217"),
               fx([F + "1.8.218"], "1.8.218"), [], "FAIL", "pinned 1.8.217 but the chart renders our image ghcr.io/o/frontend:1.8.218")
    chart_case("chart-side: renders NO image is SKIP, never PASS", pn("a", "1.0.0"), fx([], "9.9.9"), [], "SKIP", "renders no image")
    chart_case("chart-side: no appVersion and no image is SKIP", pn("a", "1.0.0"), fx([], None), [], "SKIP", "appVersion=absent")
    chart_case("chart-side: SKIP says when appVersion differs but nothing rendered", pn("a", "1.0.0"), fx([], "9.9.9"), [], "SKIP", "differs from pin")
    chart_case("chart-side: a digest-only image is SKIP (no tag to compare)", pn("a", "1.0.0"), fx(["ghcr.io/o/x@sha256:" + "a" * 64], None), [], "SKIP", "digest-pinned")
    chart_case("chart-side: an image with no tag and no digest FAILS (implicit latest)", pn("a", "1.0.0"), fx(["ghcr.io/o/x"]), [], "FAIL", "<no tag>")
    chart_case("chart-side: one equal + one divergent image FAILS", pn("a", "1.0.0"), fx([F + "1.0.0", "ghcr.io/o/side:3.1"]), [], "FAIL", "ghcr.io/o/side:3.1")
    chart_case("chart-side: divergence covered by ALLOW passes and the entry is USED", pn("a", "1.0.0"),
               fx([F + "1.0.0", "ghcr.io/o/side:3.1"]), [ALW("a", "3.1")], "PASS", "ALLOWED", {"3.1"})
    chart_case("chart-side: ALLOW is exact -- a different divergent tag still FAILS", pn("a", "1.0.0"),
               fx([F + "1.0.0", "ghcr.io/o/side:3.2"]), [ALW("a", "3.1")], "FAIL", "3.2")
    chart_case("chart-side: an ALLOW entry for ANOTHER component does not exempt this one", pn("a", "1.0.0"),
               fx([F + "9.9.9"]), [ALW("b", "9.9.9")], "FAIL")
    chart_case("chart-side: a THIRD-PARTY image with a different tag is out of scope (PASS beside an owned match)", pn("a", "1.0.0"),
               fx([F + "1.0.0", "docker.io/alpine/k8s:1.36.5"]), [], "PASS")
    r_ = evaluate_chart(pn("a", "1.0.0"), fx([F + "1.0.0", "docker.io/alpine/k8s:1.36.5"]), [], OWN)
    ok = r_.get("foreign") == ["docker.io/alpine/k8s:1.36.5"]
    bad += 0 if ok else 1
    print("  %-4s chart-side: the third-party image is REPORTED, not silently dropped%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % (r_,)))
    chart_case("chart-side: only third-party images is a named SKIP, not PASS", pn("a", "1.0.0"), fx(["docker.io/alpine/k8s:1.36.5"]), [], "SKIP", "third-party")
    chart_case("chart-side: an OWNED image with a hardcoded wrong tag FAILS even when appVersion matches it", pn("a", "1.8.218"),
               fx([F + "1.8.200"], "1.8.200"), [], "FAIL", "1.8.200")
    chart_case("chart-side: a lookalike registry prefix is NOT owned", pn("a", "1.0.0"), fx(["ghcr.io/o-evil/x:9"]), [], "SKIP", "third-party")
    ok = owned_prefixes([{"repo": "oci://ghcr.io/Krateo-Agentiko/charts"}, {"repo": "oci://reg.example/team/charts/"}, {"name": "z"}]) == \
        ("ghcr.io/krateo-agentiko/", "ghcr.io/krateo-platformops/", "reg.example/team/")
    bad += 0 if ok else 1
    print("  %-4s chart-side: owned registries are DERIVED from pin repo keys (a new registry is covered)" % ("ok" if ok else "FAIL"))
    chart_case("chart-side: an unpullable chart is an INSTRUMENT failure, never PASS or SKIP", pn("a", "1.0.0"),
               {"pull_err": "helm pull exit 1: 401 unauthorized"}, [], "INSTRUMENT", "401 unauthorized")
    chart_case("chart-side: an unpullable chart is not exemptible by ALLOW", pn("a", "1.0.0"),
               {"pull_err": "denied"}, [ALW("a", UNRENDERABLE)], "INSTRUMENT")
    chart_case("chart-side: an unrenderable chart is INSTRUMENT", pn("a", "1.0.0"), {"render_err": "required value"}, [], "INSTRUMENT", "required value")
    chart_case("chart-side: an unrenderable chart can be exempted only by an explicit entry", pn("a", "1.0.0"),
               {"render_err": "required value"}, [ALW("a", UNRENDERABLE, "needs values")], "PASS", "ALLOWED", {UNRENDERABLE})
    chart_case("chart-side: image: in a rendered manifest is extracted by the real regex", pn("a", "1.0.0"),
               fx(rendered_images('kind: Deployment\nspec:\n  containers:\n  - name: c\n    image: "ghcr.io/o/x:1.0.0"\n    # image: r/y:7\n  - image: ghcr.io/o/z:1.0.0\n---\nkind: ConfigMap\ndata:\n  p: |\n    image: (a prompt, not an image)\n'), None), [], "PASS", "2 of our image(s)")
    got = rendered_images("a:\n  image: {repository: r/s, tag: 2.0}\nb:\n  image: {type: object, properties: {tag: {type: string}}}\n")
    ok = got == ["r/s:2.0"]
    bad += 0 if ok else 1
    print("  %-4s chart-side: a structured image {repository, tag} is read; a schema-shaped `image` is not an image%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % got))
    try:
        rendered_images("a: [unclosed\n")
        ok = False
    except ValueError:
        ok = True
    bad += 0 if ok else 1
    print("  %-4s chart-side: an unparsable render RAISES (instrument failure), it is not 'no image'" % ("ok" if ok else "FAIL"))

    def side(changed, allow, fetch):
        _, probs, notes = evaluate_chart_side(changed, {"a", "b", "c"}, fetch, allow, OWN)
        return probs, notes

    ok_fetch = lambda pin: fx([F + str(pin["version"])])
    probs, notes = side([pn("a", "1.0.0")], [ALW("a", "3.1")], ok_fetch)
    ok = len(probs) == 1 and "UNUSED" in probs[0]
    bad += 0 if ok else 1
    print("  %-4s chart-side: an ALLOW entry the changed pin did not need is REPORTED (dead exemption)%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % probs))
    probs, notes = side([pn("a", "1.0.0")], [ALW("zzz", "3.1")], ok_fetch)
    ok = len(probs) == 1 and "names NO pin" in probs[0]
    bad += 0 if ok else 1
    print("  %-4s chart-side: an ALLOW entry naming no pin is REPORTED%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % probs))
    probs, notes = side([pn("a", "1.0.0")], [ALW("b", "3.1")], ok_fetch)
    ok = probs == [] and len(notes) == 1 and "not exercised" in notes[0]
    bad += 0 if ok else 1
    print("  %-4s chart-side: an ALLOW entry for an UNCHANGED pin is noted, not failed%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r %r" % (probs, notes)))
    probs, notes = side([pn("a", "1.0.0")], [{"component": "a", "tag": "3.1", "reason": " "}], ok_fetch)
    ok = any("NO reason" in p for p in probs)
    bad += 0 if ok else 1
    print("  %-4s chart-side: an ALLOW entry with no reason is REFUSED%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % probs))
    probs, notes = side([pn("a", "1.0.0"), pn("b", "2.0.0")], [], lambda p: fx([F + "1.0.0"]))
    ok = len(probs) == 1 and probs[0].startswith("b 2.0.0")
    bad += 0 if ok else 1
    print("  %-4s chart-side: of two changed pins exactly the divergent one is named%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % probs))
    probs, _ = side([pn("a", "1.0.0")], [], lambda p: fx([]))
    ok = probs == []
    bad += 0 if ok else 1
    print("  %-4s chart-side: a SKIP is not a problem, but is not a PASS either (status checked above)" % ("ok" if ok else "FAIL"))
    ch, cmp_ = diff_pins([pn("a", "1.0.0"), pn("b", "2.0.0")], [pn("a", "1.0.1"), pn("b", "2.0.0"), pn("c", "3.0.0")])
    ok = [c["name"] for c in ch] == ["a", "c"] and cmp_ == 3
    bad += 0 if ok else 1
    print("  %-4s chart-side: changed = bumped OR newly added, unchanged excluded (got %s of %d)" % ("ok" if ok else "FAIL", [c["name"] for c in ch], cmp_))
    # run_chart_side through its CLI-facing path: floors, no base ref, unreadable base
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        (d / "p.yaml").write_text(yaml.safe_dump([pin("a", "1.0.0")]))
        ok = run_chart_side(d / "p.yaml", "origin/main") == 1
        bad += 0 if ok else 1
        print("  %-4s chart-side: a tiny pins file trips the fail-closed floor" % ("ok" if ok else "FAIL"))
        (d / "p.yaml").write_text(yaml.safe_dump([pin("x%d" % i, "1.0.0") for i in range(MIN_PINS)]))
        ok = run_chart_side(d / "p.yaml", None) == 0
        bad += 0 if ok else 1
        print("  %-4s chart-side: no base ref is a named SKIP (exit 0, printed)" % ("ok" if ok else "FAIL"))
        ok = run_chart_side(d / "p.yaml", "refs/heads/does-not-exist-%d" % MIN_PINS) == 1
        bad += 0 if ok else 1
        print("  %-4s chart-side: an unresolvable base ref is REFUSED, not 'no pin changed'" % ("ok" if ok else "FAIL"))
    sd = schema_defaults({"properties": {"componentValues": {"properties": {
        "a": {"type": "object", "properties": {"instances": {"default": [{"n": 1}]}, "x": {"type": "string"}}},
        "b": {"type": "object", "default": {"k": 1}, "properties": {"k": {"default": 2}}}}}}}, "a")
    ok = sd == {"instances": [{"n": 1}]}
    bad += 0 if ok else 1
    print("  %-4s chart-side: render values are the schema's declared defaults for that component only%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % sd))
    ok = schema_defaults({"properties": {"componentValues": {"properties": {"b": {"default": {"k": 1}, "properties": {"k": {"default": 2}}}}}}}, "b") == {"k": 2} \
        and schema_defaults({}, "zz") == {}
    bad += 0 if ok else 1
    print("  %-4s chart-side: property default overrides node default; absent component gives {}" % ("ok" if ok else "FAIL"))
    # ---- faithful render: derived values (category 1) and synthetic placeholders (category 2) ----
    peers = [{"name": "showback", "svcMatch": None}, {"name": "snow", "svcMatch": "snowplow", "exposePort": 8081, "expose": True}]
    consumer = {"name": "c", "internalPeerUrls": [{"path": "showback.url", "peer": "showback", "service": "showback", "port": 8080}]}
    v, d, sy, err = build_values(consumer, peers + [consumer], {"showback": {"tokenAudience": "x"}}, "ns1", {"type": "Gateway"})
    ok = err is None and v["showback"] == {"tokenAudience": "x", "url": "http://showback.ns1.svc.cluster.local:8080"} and sy == []
    bad += 0 if ok else 1
    print("  %-4s faithful: internalPeerUrls is DERIVED (service/port/namespace) and merged over the schema default%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r %r" % (v, err)))
    c2 = {"name": "c2", "internalPeerUrls": [{"path": "a.url", "peer": "snow"}]}
    v, _, _, err = build_values(c2, peers + [c2], {}, "ns1", {"type": "LoadBalancer", "port": 9000})
    ok = err is None and v["a"]["url"] == "http://snowplow.ns1.svc.cluster.local:9000"
    v2, _, _, err2 = build_values(c2, peers + [c2], {}, "ns1", {"type": "Gateway"})
    ok = ok and v2["a"]["url"] == "http://snowplow.ns1.svc.cluster.local:8081"
    bad += 0 if ok else 1
    print("  %-4s faithful: shared exposure.port wins only for an exposed peer on an LB/NodePort install, else the peer's own port" % ("ok" if ok else "FAIL"))
    c3 = {"name": "c3", "internalPeerUrls": [{"path": "a.url", "peer": "showback"}]}
    _, _, _, err = build_values(c3, peers + [c3], {}, "ns1", {"type": "Gateway"})
    c4 = {"name": "c4", "internalPeerUrls": [{"path": "a.url", "peer": "nobody"}]}
    _, _, _, err4 = build_values(c4, peers + [c4], {}, "ns1", {})
    ok = err and "cannot be derived" in err and err4 and "not a pin" in err4
    bad += 0 if ok else 1
    print("  %-4s faithful: an UNDERIVABLE peer is an error, never a placeholder%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r %r" % (err, err4)))
    # SYNTHETIC is applied only to an EMPTY path, to the named component only
    saved = list(SYNTHETIC)
    SYNTHETIC[:] = [{"component": "g", "path": "store.name", "reason": "env"}, {"component": "g", "path": "n", "value": "0", "reason": "numeric"},
                    {"component": "other", "path": "z", "reason": "env"}]
    g_ = {"name": "g"}
    v, _, sy, _ = build_values(g_, [g_], {"store": {}}, "ns", {})
    ok = v == {"store": {"name": PLACEHOLDER}, "n": "0"} and sy == ["store.name", "n"]
    v, _, sy, _ = build_values(g_, [g_], {"store": {"name": "real"}}, "ns", {})
    ok = ok and v["store"]["name"] == "real" and sy == ["n"]
    bad += 0 if ok else 1
    print("  %-4s synthetic: filled only where EMPTY, never over a real/default value, only for its own component%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % (v,)))
    SYNTHETIC[:] = saved
    chart_case("synthetic: a placeholder that lands inside an IMAGE reference FAILS loudly (contamination guard)", pn("a", "1.0.0"),
               fx(["ghcr.io/o/x:" + PLACEHOLDER.upper(), F + "1.0.0"]), [], "FAIL", "CONTAMINATED")
    chart_case("synthetic: a value this gate DERIVED reaching an image reference FAILS as CONTAMINATED too", pn("a", "1.0.0"),
               fx([F + "1.0.0", "ghcr.io/o/x:http://showback.ns1.svc.cluster.local:8080"], derived_values=["http://showback.ns1.svc.cluster.local:8080"]),
               [], "FAIL", "CONTAMINATED")
    chart_case("synthetic: a derived value that appears in NO image leaves the verdict untouched", pn("a", "1.0.0"),
               fx([F + "1.0.0"], derived_values=["http://showback.ns1.svc.cluster.local:8080", "krateo-system"]), [], "PASS")
    chart_case("synthetic: a clean render with synthetic values supplied is not flagged", pn("a", "1.0.0"), fx([F + "1.0.0"]), [], "PASS")
    ok = validate_synthetic([{"component": "a", "path": "p", "reason": " "}], {"a"}) != [] \
        and validate_synthetic([{"component": "zz", "path": "p", "reason": "r"}], {"a"}) != [] \
        and validate_synthetic([{"component": "a", "path": "p", "reason": "r"}], {"a"}) == []
    bad += 0 if ok else 1
    print("  %-4s synthetic: a blank reason and a dead component are REFUSED; a justified entry passes" % ("ok" if ok else "FAIL"))
    ok = validate_synthetic(SYNTHETIC, {e["component"] for e in SYNTHETIC}) == []
    bad += 0 if ok else 1
    print("  %-4s synthetic: the REAL SYNTHETIC list is well-formed (%d entries)" % ("ok" if ok else "FAIL", len(SYNTHETIC)))
    kg = {"name": "keycloak-config-kog"}
    v, d, _, err = build_values(kg, [kg], {}, "krateo-x", {}, "/keycloak/")
    ok = err is None and v["auth"]["bootstrap"]["namespace"] == "krateo-x" and v["keycloak"]["baseUrl"] == \
        "http://keycloak-service.krateo-x.svc.cluster.local:8080/keycloak" and v["auth"]["externalSecret"]["tokenEndpoint"].endswith(
            ":8080/keycloak/realms/master/protocol/openid-connect/token")
    bad += 0 if ok else 1
    print("  %-4s faithful: keycloak-config-kog's three installer-derived values (relativePath trimmed of a trailing slash)%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % (v,)))
    il, rl = {"name": "identity-lifecycle"}, {"name": "krateo-keycloak-realm"}
    def _refs(v):
        return {f: ((v.get(f) or {}).get("kog") or {}).get("configurationRef") for f in ("groupMemberships", "agentClientRequests")}
    cases = (
        ("default: groupMemberships derived (keycloak-admin, namespaces.krateo), agentClientRequests untouched",
         [il, rl], {}, "ns-a", "", {"groupMemberships": {"name": "keycloak-admin", "namespace": "ns-a"}, "agentClientRequests": None}),
        ("the realm's configuration.name override and the realm pin's own namespace are followed",
         [il, dict(rl, namespace="realm-ns")], {}, "ns-a", "realm-admin",
         {"groupMemberships": {"name": "realm-admin", "namespace": "realm-ns"}, "agentClientRequests": None}),
        ("groupMemberships.enabled false derives nothing; agentClientRequests.enabled true derives its own pair",
         [il, rl], {"groupMemberships": {"enabled": False}, "agentClientRequests": {"enabled": True}}, "ns-a", "",
         {"groupMemberships": None, "agentClientRequests": {"name": "keycloak-admin", "namespace": "ns-a"}}),
        ("no realm pin: nothing is derived (the chart's own refusal is then what the gate reports)",
         [il], {}, "ns-a", "", {"groupMemberships": None, "agentClientRequests": None}),
        ("a registerOnly realm pin is not a rendered realm: nothing is derived",
         [il, dict(rl, registerOnly=True)], {}, "ns-a", "", {"groupMemberships": None, "agentClientRequests": None}),
    )
    for label, its_, dflt, ns_, rcn, want in cases:
        v, d, _, err = build_values(il, its_, dflt, ns_, {}, "", rcn)
        ok = err is None and _refs(v) == want and len(d) == 2 * sum(1 for x in want.values() if x)
        bad += 0 if ok else 1
        print("  %-4s faithful: identity-lifecycle configurationRef -- %s%s" % ("ok" if ok else "FAIL", label, "" if ok else "  <-- %r" % (_refs(v),)))
    idl_fx = pathlib.Path("chart/tests/idl_configuration_ref_derivation_test.yaml")
    if idl_fx.is_file():
        # BIND to the installer's own unit test, as for internalPeerUrls below: every case that renders with the realm
        # component on and asserts a configurationRef leaf must come out of MY mirror with the same string.
        suite = yaml.safe_load(idl_fx.read_text(encoding="utf-8")) or {}
        pre = "componentValues.identity-lifecycle."
        bound, wrong = 0, []
        for t in suite.get("tests") or []:
            st = t.get("set") or {}
            asserts = [a_ for a_ in (t.get("asserts") or []) if isinstance(a_, dict)]
            if any("failedTemplate" in a_ for a_ in asserts) or st.get("features.keycloak") is not True:
                continue
            want = {a_["equal"]["path"][len("spec."):]: a_["equal"]["value"] for a_ in asserts
                    if isinstance(a_.get("equal"), dict) and ".kog.configurationRef." in str(a_["equal"].get("path", ""))}
            if not want:
                continue
            dflt = {}
            for k_, v_ in st.items():
                if k_.startswith(pre):
                    _set_path(dflt, k_[len(pre):].split("."), v_)
            _, dv, _, e2 = build_values(il, [il, rl], dflt, st.get("namespaces.krateo", "krateo-system"), {}, "",
                                        st.get("componentValues.krateo-keycloak-realm.configuration.name", ""))
            got = dict(x.split("=", 1) for x in dv)
            bound += 1
            if e2 or any(got.get(k_) != v_ for k_, v_ in want.items()):
                wrong.append((str(t.get("it", "?"))[:44], want, got, e2))
        ok = bound >= 4 and not wrong
        bad += 0 if ok else 1
        print("  %-4s my identity-lifecycle configurationRef mirror matches ALL %d rendering cases in the installer's own unit test%s" % (
            "ok" if ok else "FAIL", bound, "" if ok else "  <-- bound=%d wrong=%r" % (bound, wrong)))
    bg, an, ag = {"name": "break-glass"}, {"name": "authn", "chart": "authn"}, {"name": "agentgateway-policies"}
    def _bg(cv, ns_="ns-a", pins=None):
        v, d, _, err = build_values(bg, pins or [bg, an, ag], {"certGroupPrefix": "krateo:pam:", "credentialsNamespace": "creds"}, ns_, {}, "", "", cv)
        return v, d, err
    v, d, err = _bg({})
    ok = (err is None and v["authn"]["serviceAccount"] == {"name": "authn", "namespace": "ns-a"}
          and v["pamHop"]["serviceAccount"] == {"name": "agentgateway-policies-pam-hop", "namespace": "ns-a"} and v["portal"]["enabled"] is True)
    bad += 0 if ok else 1
    print("  %-4s faithful: break-glass defaults derive both ServiceAccount references in namespaces.krateo and portal.enabled%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % (v,)))
    v, d, err = _bg({"authn": {"fullnameOverride": "a-full", "serviceAccount": {"name": "a-sa"}}, "agentgateway-policies": {"nameOverride": "gw"}})
    ok = v["authn"]["serviceAccount"]["name"] == "a-sa" and v["pamHop"]["serviceAccount"]["name"] == "gw-pam-hop"
    bad += 0 if ok else 1
    print("  %-4s faithful: break-glass serviceAccount.name beats fullnameOverride; nameOverride is followed%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % (v,)))
    v, d, err = _bg({"authn": {"fullnameOverride": "a-full"}, "agentgateway-policies": {"nameOverride": "gw", "fullnameOverride": "gw-full"}})
    ok = v["authn"]["serviceAccount"]["name"] == "a-full" and v["pamHop"]["serviceAccount"]["name"] == "gw-full-pam-hop"
    bad += 0 if ok else 1
    print("  %-4s faithful: break-glass fullnameOverride beats nameOverride on the gateway side%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % (v,)))
    v, d, err = _bg({}, pins=[bg])
    ok = err is None and "authn" not in v and "pamHop" not in v
    bad += 0 if ok else 1
    print("  %-4s faithful: break-glass without the authn and gateway pins derives nothing%s" % ("ok" if ok else "FAIL", "" if ok else "  <-- %r" % (v,)))
    bg_fx = pathlib.Path("chart/tests/break_glass_derivation_test.yaml")
    if bg_fx.is_file():
        # BIND to the installer's own unit test: every rendering case that turns the feature on and asserts a derived leaf must
        # come out of MY mirror with the same value.
        suite = yaml.safe_load(bg_fx.read_text(encoding="utf-8")) or {}
        want_paths = ("authn.serviceAccount.name", "authn.serviceAccount.namespace", "pamHop.serviceAccount.name", "pamHop.serviceAccount.namespace")
        bound, wrong = 0, []
        for t_ in suite.get("tests") or []:
            st = t_.get("set") or {}
            asserts = [a_ for a_ in (t_.get("asserts") or []) if isinstance(a_, dict)]
            if any("failedTemplate" in a_ for a_ in asserts) or st.get("features.breakGlass") is not True:
                continue
            want = {a_["equal"]["path"][len("spec."):]: a_["equal"]["value"] for a_ in asserts
                    if isinstance(a_.get("equal"), dict) and str(a_["equal"].get("path", ""))[len("spec."):] in want_paths}
            if not want:
                continue
            cv_ = {}
            for k_, v_ in st.items():
                if k_.startswith("componentValues."):
                    _set_path(cv_, k_[len("componentValues."):].split("."), v_)
            _, dv, _, e2 = build_values(bg, [bg, an, ag], {}, st.get("namespaces.krateo", "krateo-system"), {}, "", "", cv_)
            got = dict(x.split("=", 1) for x in dv)
            bound += 1
            if e2 or any(got.get(k_) != v_ for k_, v_ in want.items()):
                wrong.append((str(t_.get("it", "?"))[:44], want, got, e2))
        ok = bound >= 6 and not wrong
        bad += 0 if ok else 1
        print("  %-4s my break-glass derivation mirror matches ALL %d rendering cases in the installer's own unit test%s" % (
            "ok" if ok else "FAIL", bound, "" if ok else "  <-- bound=%d wrong=%r" % (bound, wrong)))
    ok = deep_merge({"a": {"x": 1, "l": [1]}}, {"a": {"y": 2, "l": [2]}}) == {"a": {"x": 1, "y": 2, "l": [2]}}
    bad += 0 if ok else 1
    print("  %-4s faithful: values.yaml defaults merge under schema defaults (dicts merge, lists replace)" % ("ok" if ok else "FAIL"))
    for chart, want in (("chart>=1.36.0-0", ("1.36.0", "floor")), ("", (None, "no kubeVersion")), ("kubeVersion: '<1.40'", (None, "no >= bound")),
                        ("kubeVersion: '>= 1.30'", ("1.30.0", "floor")), ("kubeVersion: '>=v1.29.2-0'", ("1.29.2", "floor"))):
        txt = chart if chart.startswith("kube") else ("kubeVersion: '%s'\n" % chart.replace("chart", "") if chart else "name: x\n")
        got = kube_version_floor(txt)
        ok = got[0] == want[0] and want[1] in got[1]
        bad += 0 if ok else 1
        print("  %-4s kubeVersion floor derived from the chart's own constraint: %r -> %r%s" % ("ok" if ok else "FAIL", txt.strip()[:28], got[0], "" if ok else "  <-- %r" % (got,)))
    fx_path = pathlib.Path("chart/tests/internal_peer_urls_test.yaml")
    if PINS.is_file() and fx_path.is_file():
        # BIND to every case the installer's own unit test covers: for each test, take its `set` (exposure.type,
        # exposure.port, namespaces.krateo) and its URL_* asserts, and require MY derivation to produce the same
        # strings. A case my copy gets wrong is drift caught here; a case the fixture lacks is UNBOUND (see below).
        its = load_pins(PINS.read_text(encoding="utf-8"))
        og = next((c for c in its if c.get("name") == "oasgen-provider"), None)
        suite = yaml.safe_load(fx_path.read_text(encoding="utf-8")) or {}
        bound, wrong = 0, []
        for t in suite.get("tests") or []:
            st = t.get("set") or {}
            want = {a_["equal"]["path"].rsplit(".", 1)[1]: a_["equal"]["value"] for a_ in (t.get("asserts") or [])
                    if isinstance(a_, dict) and isinstance(a_.get("equal"), dict)
                    and str(a_["equal"].get("path", "")).startswith("spec.rdc.env.URL_")}
            if not want or not og:
                continue
            _, dv, _, e2 = build_values(og, its, {}, st.get("namespaces.krateo", "krateo-system"),
                                        {"type": st.get("exposure.type", "LoadBalancer"), "port": st.get("exposure.port")})
            got = {x.split("=", 1)[0].rsplit(".", 1)[1]: x.split("=", 1)[1] for x in dv}
            bound += 1
            if e2 or any(got.get(k) != v for k, v in want.items()):
                wrong.append((t.get("it", "?")[:40], want, got, e2))
        ok = bound >= 4 and not wrong
        bad += 0 if ok else 1
        print("  %-4s my internalPeerUrls derivation matches ALL %d URL cases in the installer's own unit test%s" % (
            "ok" if ok else "FAIL", bound, "" if ok else "  <-- bound=%d wrong=%r" % (bound, wrong)))
    vy = pathlib.Path("chart/values.yaml")
    if PINS.is_file() and vy.is_file():
        its = load_pins(PINS.read_text(encoding="utf-8"))
        top_ = yaml.safe_load(vy.read_text(encoding="utf-8")) or {}
        short = []
        for c in its:
            if c.get("internalPeerUrls") or c.get("name") in ("keycloak-config-kog", "identity-lifecycle", "break-glass"):
                _, dv, _, _ = build_values(c, its, {}, top_["namespaces"]["krateo"], top_.get("exposure") or {}, "")
                short += [(c["name"], x) for x in dv if len(x.split("=", 1)[1]) < MIN_DERIVED_LEN]
        ok = not short
        bad += 0 if ok else 1
        print("  %-4s no value this gate derives is short enough to escape the contamination guard (floor %d)%s" % (
            "ok" if ok else "FAIL", MIN_DERIVED_LEN, "" if ok else "  <-- UNGUARDED: %r" % short))
    ok = validate_allow(ALLOW) == []
    bad += 0 if ok else 1
    print("  %-4s chart-side: the REAL ALLOW list is well-formed (%d entr%s)" % ("ok" if ok else "FAIL", len(ALLOW), "y" if len(ALLOW) == 1 else "ies"))

    if SCHEMA.is_file() and PINS.is_file():
        rc = run(SCHEMA, PINS)
        ok = rc == 0
        bad += 0 if ok else 1
        print("  %-4s the REAL tree passes" % ("ok" if ok else "FAIL"))
    print("self-test: %d failure(s)" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", type=pathlib.Path, default=SCHEMA)
    ap.add_argument("--pins", type=pathlib.Path, default=PINS)
    ap.add_argument("--base", default=os.environ.get("BASE_REF"),
                    help="base ref for 'changed pins' (default: $BASE_REF); unset = chart side SKIPPED, loudly")
    ap.add_argument("--only", help="comma-separated pin names to render NOW, with no base ref (pre-bump look)")
    ap.add_argument("--no-chart-side", action="store_true", help="installer-side half only")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        sys.exit(self_test())
    rc = run(a.schema, a.pins)
    if not a.no_chart_side and a.pins.is_file() and a.schema.is_file():
        rc = run_chart_side(a.pins, a.base, json.loads(a.schema.read_text(encoding="utf-8")), a.only.split(",") if a.only else None) or rc
    sys.exit(rc)
