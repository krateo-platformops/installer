#!/usr/bin/env python3
"""Refuse a chart/tests fixture that serves a composition CRD tag at a version the component is not pinned to.

WHY THIS EXISTS. chart/tests/snowplow_seedauthn_test.yaml names the snowplow CRD's served tag
(`v1-12-NN`), and inst.crdExists only renders the Snowplow composition when a SERVED tag matches
the pinned version. So every snowplow pin bump silently turns that suite red unless somebody
remembers to edit two lines by hand. That was remembered by hand for 1.12.70, 1.12.74, 1.12.76 and
1.12.77, and the fifth bump (1.12.78) needed it again. Relying on someone remembering is the defect.

THE RULE. For each fixture under chart/tests/: find the CustomResourceDefinition objects in the
composition.krateo.io group, map each to its pinned component, and refuse a `served: true` version
whose tag (v1-12-77) is a DIFFERENT version than the component's pin (1.12.78).

MAPPING IS BY spec.names.kind, never by guessing the plural (`snowplows.composition.krateo.io` for
`snowplow` is not mechanical): the fixture's own `names.kind` is matched against the pins' `kind`.
A composition-group CRD that cannot be mapped (no names.kind, no pin with that kind, or two) is a
REFUSAL, not a skip. CRDs in other groups (gateway, cert-manager, upstream operators) are not
component CRDs; they are counted as foreign, not silently dropped.

THE SUBTLE CASE: A DEPENDENCY'S STALE TAG IS NOT A FINDING. A dependency is resolved by ITS OWN
served tag, not the dependent's pin, so snowplow_seedauthn_test.yaml deliberately serves
SnowplowCrds at v1-12-67 and Authn at v0-46-0; sweeping those would silently stop testing what the
dep gate does. A CRD is therefore exempt when its component is a (transitive) dep of ANOTHER
component whose CRD is in the same fixture file. Exempt tags are counted and printed.

Fixtures that are stale on purpose (a written-at-version control, a version-override control) are
listed in .github/test-fixture-deliberately-stale.yaml. Each entry is checked: one that no longer
matches a stale served tag is refused, so the list cannot rot.

DENOMINATOR. Prints "N fixture(s) scanned, M CRD object(s), K served tag(s) checked" and REFUSES
when K is zero: a gate that checked nothing and says OK is the vacuous pass this repo is
eliminating. An unreadable or unparseable fixture FAILS CLOSED.

THE CONTENT CHECK (second rule, same script). The tag check forces a fixture to FOLLOW the pin,
but it cannot tell whether the fixture's CONTENT still matches that version, so "re-tag the
fixture" silently turns a truthful fixture into a mislabeled one whenever the component's schema
moved in between (the kagent per-user-RBAC fixture was re-tagged 0.1.24 -> 0.1.26 exactly this way;
it was safe only because the two schemas happened to be identical). So, for a CRD object whose
served tag MATCHES the pin and which embeds a schema
(`spec.versions[].schema.openAPIV3Schema.properties.spec.properties`), the set of top-level
property NAMES is checked against the pinned chart's own `values.schema.json` `properties`, pulled
with `helm pull <repo>/<chart> --version <pin>` from the pin's OWN `repo` key (default: the
installer's `ociRepo`). Names only -- never descriptions, defaults or nested detail, or the gate
would fire on every cosmetic chart change. A fixture with no embedded schema has nothing to compare
and is counted, not refused.

THE RULE IS ASYMMETRIC, ON PURPOSE. A property the FIXTURE declares but the pinned chart does NOT is
a REFUSAL: the test then asserts behaviour about a property that does not exist at that version, so
it can pass while describing nothing -- exactly what a blind re-tag creates when a component REMOVES
a property. A property the CHART declares but the fixture omits is silent: a minimal fixture that
declares only what its test exercises is good practice, and a gate that warns on every correct
fixture gets ignored. THE FIX FOR IT IS TO RE-RENDER THE FIXTURE FROM THE PINNED CHART, NOT
TO RE-TAG IT.

FAIL-CLOSED vs SKIP, deliberately different:
  * the chart was pulled and the FIXTURE declares a property it lacks -> hard REFUSAL (exit 1)
  * the registry answers "not found" for that chart@version     -> REFUSAL: absence is never a pass
    (a wrong registry or chart name reports "not found" for every version, including the live one;
    it must be investigated, not treated as agreement)
  * `helm pull` fails for any OTHER reason (no helm, no network, auth, registry 5xx, timeout), or the
    pulled chart ships no values.schema.json -> that component's content check is SKIPPED with a
    printed reason and does NOT change the exit code, because a gate that fails closed on a network
    blip blocks every unrelated PR. Skips are listed, never silent.

Exit 0 clean, 1 findings or refusals.
"""
import contextlib
import glob
import io
import json
import os
import re
import subprocess
import sys
import tempfile

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PINS = os.path.join(ROOT, "chart", "files", "component-pins.yaml")
TESTS = os.path.join(ROOT, "chart", "tests")
STALE = os.path.join(ROOT, ".github", "test-fixture-deliberately-stale.yaml")
VALUES = os.path.join(ROOT, "chart", "values.yaml")
GROUP = "composition.krateo.io"
# The umbrella's OWN CRD. The installer is not a pinned component (no pin carries kind Installer), so
# it can never be mapped; a fixture that serves it (appended_entry_guard_test.yaml, which models the
# live Installer CR for `lookup`) would be REFUSED as unmappable. It is counted as foreign, like any
# CRD that is not a component CRD.
UMBRELLA_CRD = "installers." + GROUP
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"
PULL_TIMEOUT = 90
TAG_RE = re.compile(r"^v(\d+)-(\d+)-(\d+)$")
VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def walk_crds(o):
    if isinstance(o, dict):
        if o.get("kind") == "CustomResourceDefinition":
            yield o
        for v in o.values():
            yield from walk_crds(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk_crds(v)


def load_pins(path):
    with open(path) as f:
        d = yaml.safe_load(f)
    comps = d["components"]
    by_kind = {}
    for p in comps:
        if p.get("kind"):
            by_kind.setdefault(p["kind"], []).append(p["name"])
    return {p["name"]: p for p in comps}, by_kind


def transitive_deps(pins, name):
    seen, stack = set(), list(pins[name].get("deps") or [])
    while stack:
        d = stack.pop()
        if d in seen or d not in pins:
            continue
        seen.add(d)
        stack.extend(pins[d].get("deps") or [])
    return seen


def fixture_spec_props(version):
    """Top-level property names a fixture CRD version embeds under spec, or None if it embeds none."""
    try:
        props = version["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]
    except (KeyError, TypeError):
        return None
    if not isinstance(props, dict) or not props:
        return None
    return set(props)


def helm_pull_props(repo, chart, version):
    """Pull chart@version and return (status, payload): ("ok", set_of_property_names),
    ("absent", reason) when the registry says not found, or ("skip", reason) for anything else."""
    url = "%s/%s" % (repo.rstrip("/"), chart)
    with tempfile.TemporaryDirectory() as td:
        try:
            r = subprocess.run(
                ["helm", "pull", url, "--version", version, "--untar", "--untardir", td],
                capture_output=True, text=True, timeout=PULL_TIMEOUT,
            )
        except FileNotFoundError:
            return "skip", "helm is not installed"
        except subprocess.TimeoutExpired:
            return "skip", "helm pull %s@%s timed out after %ds" % (url, version, PULL_TIMEOUT)
        if r.returncode != 0:
            err = (r.stderr or "").strip().splitlines()
            msg = err[-1] if err else "exit %d with no message" % r.returncode
            if re.search(r"not found|404", msg, re.I) and not re.search(r"dial|lookup|timeout|refused|unauthor|denied|50\d", msg, re.I):
                return "absent", "%s@%s: %s" % (url, version, msg)
            return "skip", "helm pull %s@%s failed: %s" % (url, version, msg)
        sp = os.path.join(td, chart, "values.schema.json")
        if not os.path.isfile(sp):
            return "skip", "%s@%s ships no values.schema.json" % (url, version)
        try:
            with open(sp) as fh:
                props = json.load(fh).get("properties")
        except (OSError, ValueError) as e:
            return "skip", "%s@%s values.schema.json unreadable: %s" % (url, version, e)
        if not isinstance(props, dict):
            return "skip", "%s@%s values.schema.json declares no properties" % (url, version)
        return "ok", set(props)


def content_check(fname, crd_name, comp, pin, fx_props, puller, st, refusals, cache):
    """Compare a fixture's spec property names with the pinned chart's values.schema.json."""
    chart = pin.get("chart") or comp
    repo = pin.get("repo") or DEFAULT_REPO
    key = (repo, chart, str(pin["version"]))
    if key not in cache:
        cache[key] = puller(repo, chart, str(pin["version"]))
    status, payload = cache[key]
    who = "%s: %s (%s %s)" % (fname, crd_name, comp, pin["version"])
    if status == "skip":
        st["content_skipped"].append("%s: content check SKIPPED, %s" % (who, payload))
    elif status == "absent":
        refusals.append("%s: content check cannot run, chart not found (%s). Absence is not a pass; "
                        "check the pin's repo key and chart name before anything else" % (who, payload))
    else:
        st["content_checked"] += 1
        extra = fx_props - payload
        if extra:
            refusals.append(
                "%s: fixture declares spec propert%s %s that the pinned chart's values.schema.json does "
                "not (chart properties: %s). The test would assert about something absent at this "
                "version. RE-RENDER the fixture from %s@%s; do not re-tag it"
                % (who, "y" if len(extra) == 1 else "ies", sorted(extra), sorted(payload), chart, pin["version"]))


def check_docs(fname, docs, pins, by_kind, allow, puller=None, cache=None):
    """Return (stats, findings, refusals) for one fixture's parsed documents.

    findings: sorted list of (fixture, crd, tag, tag_version, pinned_version)
    refusals: list of strings
    """
    st = {"crds": 0, "checked": 0, "exempt_dep": 0, "allowed": 0, "foreign": 0,
          "content_checked": 0, "content_skipped": [], "no_schema": 0}
    cache = {} if cache is None else cache
    findings, refusals, used = [], [], set()
    crds = [c for d in docs for c in walk_crds(d)]
    # one entry per distinct CRD name: the same object is repeated across test cases
    seen, uniq = set(), []
    for c in crds:
        key = yaml.safe_dump(c, sort_keys=True)
        if key not in seen:
            seen.add(key)
            uniq.append(c)
    st["crds"] = len(uniq)
    mapped = []  # (crd, component)
    for c in uniq:
        name = (c.get("metadata") or {}).get("name")
        if not isinstance(name, str) or not name:
            refusals.append("%s: a CustomResourceDefinition has no metadata.name" % fname)
            continue
        if not name.endswith("." + GROUP) or name == UMBRELLA_CRD:
            st["foreign"] += 1
            continue
        kind = ((c.get("spec") or {}).get("names") or {}).get("kind")
        owners = by_kind.get(kind, []) if kind else []
        if len(owners) != 1:
            refusals.append(
                "%s: cannot map CRD %s (spec.names.kind=%r) to exactly one pinned component (candidates: %s)"
                % (fname, name, kind, owners or "none")
            )
            continue
        mapped.append((c, name, owners[0]))
    present = {comp for _, _, comp in mapped}
    for c, name, comp in mapped:
        pin = pins[comp].get("version")
        pm = VER_RE.match(str(pin))
        if not pm:
            refusals.append("%s: pin of %s is %r, not x.y.z" % (fname, comp, pin))
            continue
        is_dep = any(comp in transitive_deps(pins, o) for o in present if o != comp)
        for v in (c.get("spec") or {}).get("versions") or []:
            if not isinstance(v, dict) or v.get("served") is not True:
                continue
            tag = v.get("name")
            tm = TAG_RE.match(str(tag))
            if not tm:
                refusals.append("%s: %s serves tag %r, which is not vX-Y-Z" % (fname, name, tag))
                continue
            if tm.groups() == pm.groups():
                st["checked"] += 1
                if puller is not None:
                    fx_props = fixture_spec_props(v)
                    if fx_props is None:
                        st["no_schema"] += 1
                    else:
                        content_check(fname, name, comp, pins[comp], fx_props, puller, st, refusals, cache)
                continue
            if is_dep:
                st["exempt_dep"] += 1
                continue
            if (fname, name, tag) in allow:
                st["allowed"] += 1
                used.add((fname, name, tag))
                continue
            st["checked"] += 1
            findings.append((fname, name, tag, ".".join(tm.groups()), pin))
    return st, sorted(set(findings)), refusals, used


def load_allow(path):
    """Parse the deliberately-stale allowlist, NAMING a malformed entry rather than raising.

    A bare e["tag"] raises KeyError on a plausible typo (servedTag: for tag:), and the gate then
    fails closed with `KeyError: 'tag'` -- safe, but it tells the next author the name of an
    exception class instead of what is wrong with their file. A guard whose failure message does
    not name the input is still a guard, but it is a worse one.
    """
    with open(path) as f:
        d = yaml.safe_load(f)
    if not isinstance(d, dict) or "entries" not in d:
        raise ValueError("%s: expected a mapping with an `entries:` key" % path)
    entries = d["entries"]
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise ValueError("%s: `entries:` must be a list, got %s" % (path, type(entries).__name__))
    REQUIRED = ("fixture", "crd", "tag")
    out = set()
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            raise ValueError("%s: entry %d is %s, expected a mapping with %s"
                             % (path, i, type(e).__name__, ", ".join(REQUIRED)))
        missing = [k for k in REQUIRED if k not in e]
        if missing:
            raise ValueError("%s: entry %d is missing %s (has %s). Required: %s"
                             % (path, i, ", ".join(missing), ", ".join(sorted(e)) or "nothing",
                                ", ".join(REQUIRED)))
        out.add((e["fixture"], e["crd"], e["tag"]))
    return out


def run(tests_dir, pins_path, stale_path, puller=helm_pull_props):
    pins, by_kind = load_pins(pins_path)
    with open(VALUES) as fh:
        default_repo = yaml.safe_load(fh)["ociRepo"]
    for p in pins.values():
        p["repo"] = p.get("repo") or default_repo
    allow = load_allow(stale_path)
    cache = {}
    files = sorted(glob.glob(os.path.join(tests_dir, "*.yaml")))
    tot = {"fixtures": 0, "no_crd": 0, "crds": 0, "checked": 0, "exempt_dep": 0, "allowed": 0, "foreign": 0,
           "content_checked": 0, "content_skipped": [], "no_schema": 0}
    findings, refusals, used = [], [], set()
    if not files:
        refusals.append("no fixtures found under %s" % tests_dir)
    for f in files:
        base = os.path.basename(f)
        tot["fixtures"] += 1
        try:
            with open(f) as fh:
                docs = [d for d in yaml.safe_load_all(fh)]
        except Exception as e:  # unreadable or unparseable: FAIL CLOSED
            refusals.append("%s: unreadable or unparseable fixture: %s" % (base, str(e).splitlines()[0]))
            continue
        st, fi, rf, us = check_docs(base, docs, pins, by_kind, allow, puller, cache)
        if st["crds"] == 0:
            tot["no_crd"] += 1
        for k in ("crds", "checked", "exempt_dep", "allowed", "foreign"):
            tot[k] += st[k]
        tot["content_checked"] += st["content_checked"]
        tot["no_schema"] += st["no_schema"]
        tot["content_skipped"] += st["content_skipped"]
        findings += fi
        refusals += rf
        used |= us
    for e in sorted(allow - used):
        if any(os.path.basename(f) == e[0] for f in files):
            refusals.append("allowlist entry %s is not a stale served tag in that fixture any more; remove it" % (e,))
        else:
            refusals.append("allowlist entry %s names a fixture that does not exist; remove it" % (e,))
    if tot["checked"] == 0:
        refusals.append("K=0: no served tag was checked against a pin, so an OK would be vacuous")
    return tot, findings, refusals


def report(tot, findings, refusals):
    print(
        "%d fixture(s) scanned (%d with no CRD object), %d CRD object(s), %d served tag(s) checked "
        "[%d dependency tag(s) exempt, %d allowlisted, %d foreign-group CRD(s) not component CRDs]"
        % (tot["fixtures"], tot["no_crd"], tot["crds"], tot["checked"], tot["exempt_dep"], tot["allowed"], tot["foreign"])
    )
    print(
        "content check: %d CRD schema(s) compared with the pinned chart's values.schema.json, "
        "%d skipped (pull failed, non-fatal), %d fixture CRD(s) embed no schema"
        % (tot["content_checked"], len(tot["content_skipped"]), tot["no_schema"])
    )
    for sk in tot["content_skipped"]:
        print("SKIP %s" % sk)
    for fx, crd, tag, tv, pv in findings:
        print(
            "FAIL %s: %s serves %s (= %s) but the component is pinned at %s. Update the fixture to the pin's tag."
            % (fx, crd, tag, tv, pv)
        )
    for r in refusals:
        print("REFUSE %s" % r)
    return 1 if findings or refusals else 0


def selftest():
    pins = {
        "snowplow": {"name": "snowplow", "kind": "Snowplow", "version": "1.12.78", "deps": ["snowplow-crd", "authn"]},
        "snowplow-crd": {"name": "snowplow-crd", "kind": "SnowplowCrds", "version": "1.12.78"},
        "authn": {"name": "authn", "kind": "Authn", "version": "0.56.0", "deps": ["authn-crd"]},
        "authn-crd": {"name": "authn-crd", "kind": "AuthnCrds", "version": "0.56.0"},
    }
    by_kind = {"Snowplow": ["snowplow"], "SnowplowCrds": ["snowplow-crd"], "Authn": ["authn"], "AuthnCrds": ["authn-crd"]}

    def crd(plural, kind, tag, served=True, group=GROUP):
        return {
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "%s.%s" % (plural, group)},
            "spec": {"names": {"kind": kind}, "versions": [{"name": tag, "served": served}]},
        }

    def doc(*crds):
        return {"tests": [{"kubernetesProvider": {"objects": list(crds)}}]}

    fails = []
    CASES = [0]

    def expect(label, got, want):
        CASES[0] += 1
        if got != want:
            fails.append("%s: got %r want %r" % (label, got, want))

    # 1. matching served tag passes
    st, f, r, _ = check_docs("m.yaml", [doc(crd("snowplows", "Snowplow", "v1-12-78"))], pins, by_kind, set())
    expect("match findings", (f, r, st["checked"]), ([], [], 1))
    # 2. stale served tag FAILS
    st, f, r, _ = check_docs("s.yaml", [doc(crd("snowplows", "Snowplow", "v1-12-77"))], pins, by_kind, set())
    expect("stale", (f, r), ([("s.yaml", "snowplows.composition.krateo.io", "v1-12-77", "1.12.77", "1.12.78")], []))
    # 2b. an unserved stale tag is not a finding (and is not checked)
    st, f, r, _ = check_docs("u.yaml", [doc(crd("snowplows", "Snowplow", "v1-12-77", served=False))], pins, by_kind, set())
    expect("unserved", (f, r, st["checked"]), ([], [], 0))
    # 3. deliberately stale DEPENDENCIES must not be flagged (the real snowplow_seedauthn shape)
    d3 = doc(
        crd("snowplows", "Snowplow", "v1-12-78"),
        crd("snowplowcrdses", "SnowplowCrds", "v1-12-67"),
        crd("authns", "Authn", "v0-46-0"),
    )
    st, f, r, _ = check_docs("d.yaml", [d3], pins, by_kind, set())
    expect("dep exempt", (f, r, st["checked"], st["exempt_dep"]), ([], [], 1, 2))
    # 3b. the same dep CRDs WITHOUT their dependent present are roots and ARE checked
    st, f, r, _ = check_docs("d2.yaml", [doc(crd("authns", "Authn", "v0-46-0"))], pins, by_kind, set())
    expect("dep without dependent", (len(f), r), (1, []))
    # 4. unmappable composition CRD is a REFUSAL, not a skip
    st, f, r, _ = check_docs("x.yaml", [doc(crd("mysteries", "Mystery", "v1-0-0"))], pins, by_kind, set())
    expect("unmappable", (f, len(r)), ([], 1))
    nokind = crd("mysteries", "Mystery", "v1-0-0")
    del nokind["spec"]["names"]
    st, f, r, _ = check_docs("x2.yaml", [doc(nokind)], pins, by_kind, set())
    expect("no kind", (f, len(r)), ([], 1))
    # 5. no CRD objects at all: passes, and is counted by run()
    st, f, r, _ = check_docs("n.yaml", [{"tests": []}], pins, by_kind, set())
    expect("no crd", (st["crds"], f, r), (0, [], []))
    # foreign-group CRD is counted, not mapped, not refused
    st, f, r, _ = check_docs("g.yaml", [doc(crd("httproutes", "HTTPRoute", "v1", group="gateway.networking.k8s.io"))], pins, by_kind, set())
    expect("foreign", (st["foreign"], f, r), (1, [], []))
    # the umbrella's own Installer CRD is counted as foreign too, not refused as unmappable
    st, f, r, _ = check_docs("u.yaml", [doc(crd("installers", "Installer", "v0-3-600"))], pins, by_kind, set())
    expect("umbrella crd", (st["foreign"], f, r), (1, [], []))
    # 6. WHOLE finding set of one fixture: stale root + stale deps + a second stale root tag
    multi = crd("snowplows", "Snowplow", "v1-12-77")
    multi["spec"]["versions"].append({"name": "v1-12-70", "served": True})
    multi["spec"]["versions"].append({"name": "v1-12-78", "served": True})
    d6 = doc(multi, crd("snowplowcrdses", "SnowplowCrds", "v1-12-67"), crd("authns", "Authn", "v0-46-0"))
    st, f, r, _ = check_docs("w.yaml", [d6], pins, by_kind, set())
    expect(
        "whole set",
        (f, r, st["checked"], st["exempt_dep"], st["crds"]),
        (
            [
                ("w.yaml", "snowplows.composition.krateo.io", "v1-12-70", "1.12.70", "1.12.78"),
                ("w.yaml", "snowplows.composition.krateo.io", "v1-12-77", "1.12.77", "1.12.78"),
            ],
            [],
            3,
            2,
            3,
        ),
    )
    # 7. allowlist: honoured when stale, and an entry that matches nothing is refused by run()
    allow = {("a.yaml", "snowplows.composition.krateo.io", "v1-12-77")}
    st, f, r, used = check_docs("a.yaml", [doc(crd("snowplows", "Snowplow", "v1-12-77"))], pins, by_kind, allow)
    expect("allowlisted", (f, r, st["allowed"], used), ([], [], 1, allow))

    # 8. run(): denominator, no-CRD counting, fail-closed on unparseable, K=0, dead allowlist entry
    with tempfile.TemporaryDirectory() as td:
        tdir = os.path.join(td, "tests")
        os.makedirs(tdir)
        pp = os.path.join(td, "pins.yaml")
        sp = os.path.join(td, "stale.yaml")
        yaml.safe_dump({"components": list(pins.values())}, open(pp, "w"))
        yaml.safe_dump({"entries": []}, open(sp, "w"))

        def put(n, text):
            with open(os.path.join(tdir, n), "w") as fh:
                fh.write(text)

        put("good.yaml", yaml.safe_dump(doc(crd("snowplows", "Snowplow", "v1-12-78"))))
        put("empty.yaml", "tests: []\n")
        tot, f, r = run(tdir, pp, sp)
        expect("run ok", (tot["fixtures"], tot["no_crd"], tot["crds"], tot["checked"], f, r), (2, 1, 1, 1, [], []))
        put("bad.yaml", "tests: [unclosed\n  - : :\n")
        tot, f, r = run(tdir, pp, sp)
        expect("unparseable fails closed", (len(r), f), (1, []))
        os.remove(os.path.join(tdir, "bad.yaml"))
        os.remove(os.path.join(tdir, "good.yaml"))
        tot, f, r = run(tdir, pp, sp)
        expect("K=0 refused", (tot["checked"], any(x.startswith("K=0") for x in r)), (0, True))
        put("good.yaml", yaml.safe_dump(doc(crd("snowplows", "Snowplow", "v1-12-78"))))
        yaml.safe_dump({"entries": [{"fixture": "good.yaml", "crd": "snowplows.composition.krateo.io", "tag": "v1-12-77"}]}, open(sp, "w"))
        tot, f, r = run(tdir, pp, sp)
        expect("dead allowlist entry", len(r), 1)

    # A MALFORMED allowlist entry must NAME the problem, not raise a bare KeyError. The coordinator
    # hit this with a plausible typo (servedTag: for tag:) and got `KeyError: 'tag'` -- fail-closed,
    # but it reports an exception class instead of what is wrong with the file. Asserted here so a
    # refactor back to bare subscripts fails rather than silently regressing the message.
    for label, body, want in (
        ("missing key",      "entries:\n  - fixture: a.yaml\n    crd: b.io\n    servedTag: v1-0-0\n", "is missing tag"),
        ("entries not list", "entries: notalist\n",                                                     "must be a list"),
        ("entry not mapping","entries:\n  - juststring\n",                                             "expected a mapping"),
        ("no entries key",   "other: 1\n",                                                              "`entries:` key"),
    ):
        fd, ap = tempfile.mkstemp(suffix=".yaml")
        os.write(fd, body.encode()); os.close(fd)
        try:
            load_allow(ap)
            expect("malformed allowlist (%s) must refuse" % label, "parsed", "ValueError")
        except ValueError as e:
            expect("malformed allowlist (%s) names the input" % label, want in str(e), True)
        except KeyError as e:
            expect("malformed allowlist (%s) raised a bare KeyError" % label, repr(e), "a ValueError")
        finally:
            os.unlink(ap)
    # an EMPTY entries list is legal, not malformed
    fd, ap = tempfile.mkstemp(suffix=".yaml"); os.write(fd, b"entries:\n"); os.close(fd)
    try:
        expect("empty allowlist is legal", load_allow(ap), set())
    finally:
        os.unlink(ap)

    # 9. CONTENT CHECK with a stubbed pull (no network). The chart declares {a, b}.
    cpins = {"snowplow": dict(pins["snowplow"], chart="snowplow", repo="oci://example.invalid/charts")}
    cpins.update({k: v for k, v in pins.items() if k != "snowplow"})

    def schema_crd(props):
        c = crd("snowplows", "Snowplow", "v1-12-78")
        c["spec"]["versions"][0]["schema"] = {"openAPIV3Schema": {"type": "object", "properties": {
            "spec": {"type": "object", "properties": {p: {"type": "object"} for p in props}}}}}
        return c

    calls = []

    def stub(result):
        def pull(repo, chart, version):
            calls.append((repo, chart, version))
            return result
        return pull

    def cc(props, result):
        calls.clear()
        st, f, r, _ = check_docs("c.yaml", [doc(schema_crd(props))], cpins, by_kind, set(), stub(result), {})
        return st, f, r

    st, f, r = cc(["a", "b"], ("ok", {"a", "b"}))
    expect("content match passes", (f, r, st["content_checked"], st["content_skipped"]), ([], [], 1, []))
    expect("pull URL comes from the pin's own repo/chart/version", calls, [("oci://example.invalid/charts", "snowplow", "1.12.78")])
    st, f, r = cc(["a", "b", "extra"], ("ok", {"a", "b"}))
    expect("extra fixture property REFUSED", (len(r), st["content_checked"]), (1, 1))
    expect("extra names the property and the chart's set", all(x in r[0] for x in ("['extra']", "['a', 'b']", "RE-RENDER")), True)
    st, f, r = cc(["a"], ("ok", {"a", "b"}))
    expect("minimal fixture (chart-only property) is SILENT", (f, r, st["content_checked"], st["content_skipped"]), ([], [], 1, []))
    st, f, r = cc(["a", "extra"], ("ok", {"a", "b", "c"}))
    expect("both directions: refused once", (len(f), len(r)), (0, 1))
    expect("both directions: names only the fixture-only property", ("['extra']" in r[0], "'b'" in r[0].split("chart properties")[0], "'c'" in r[0].split("chart properties")[0]), (True, False, False))
    st, f, r = cc(["a", "b"], ("skip", "no network"))
    expect("pull failure SKIPS, never refuses", (f, r, st["content_checked"], len(st["content_skipped"])), ([], [], 0, 1))
    expect("skip prints its reason", "no network" in st["content_skipped"][0], True)
    st, f, r = cc(["a", "b"], ("absent", "x@1.12.78: not found"))
    expect("version absent is REFUSED, not passed", (len(r), st["content_checked"]), (1, 0))
    # a fixture CRD with no embedded schema is counted, not pulled, not refused
    calls.clear()
    st, f, r, _ = check_docs("n.yaml", [doc(crd("snowplows", "Snowplow", "v1-12-78"))], cpins, by_kind, set(), stub(("ok", {"a"})), {})
    expect("no embedded schema: not pulled", (r, st["no_schema"], st["content_checked"], calls), ([], 1, 0, []))
    # a stale tag is a tag finding and is NOT content-checked (the tag check still wins)
    calls.clear()
    c77 = schema_crd(["a"]); c77["spec"]["versions"][0]["name"] = "v1-12-77"
    st, f, r, _ = check_docs("t.yaml", [doc(c77)], cpins, by_kind, set(), stub(("ok", {"a"})), {})
    expect("stale tag still a finding, no pull", (len(f), calls), (1, []))
    # the real classifier: not-found vs everything else, with helm itself stubbed
    def fake_run(stderr, rc=1):
        def _run(*a, **k):
            class R: returncode = rc; stdout = ""
            R.stderr = stderr
            return R
        return _run
    real_run = subprocess.run
    try:
        for label, err, want in (
            ("not found", "Error: oci://r/c:9.9.9: not found", "absent"),
            ("404 manifest", "Error: unexpected status 404 Not Found", "absent"),
            ("dns", "Error: dial tcp: lookup ghcr.io: no such host", "skip"),
            ("5xx", "Error: unexpected status from GET request: 503 Service Unavailable", "skip"),
            ("auth", "Error: unauthorized: authentication required", "skip"),
            ("registry says not found over network error", "Error: dial tcp: i/o timeout: not found", "skip"),
        ):
            subprocess.run = fake_run(err)
            expect("helm classify %s" % label, helm_pull_props("oci://r", "c", "1.0.0")[0], want)
        def no_helm(*a, **k):
            raise FileNotFoundError("helm")
        subprocess.run = no_helm
        expect("helm missing skips", helm_pull_props("oci://r", "c", "1.0.0")[0], "skip")
    finally:
        subprocess.run = real_run

    # 10. run() end to end with a stubbed pull: a mismatch exits 1, a skip exits 0
    with tempfile.TemporaryDirectory() as td:
        tdir = os.path.join(td, "tests"); os.makedirs(tdir)
        pp = os.path.join(td, "pins.yaml"); sp = os.path.join(td, "stale.yaml")
        yaml.safe_dump({"components": list(pins.values())}, open(pp, "w"))
        yaml.safe_dump({"entries": []}, open(sp, "w"))
        with open(os.path.join(tdir, "c.yaml"), "w") as fh:
            fh.write(yaml.safe_dump(doc(schema_crd(["a", "zzz"]))))
        quiet = io.StringIO()
        tot, f, r = run(tdir, pp, sp, stub(("ok", {"a", "b"})))
        with contextlib.redirect_stdout(quiet):
            rc = report(tot, f, r)
        expect("run: mismatch refuses", (len(r), tot["content_checked"], rc), (1, 1, 1))
        tot, f, r = run(tdir, pp, sp, stub(("skip", "offline")))
        with contextlib.redirect_stdout(quiet):
            rc = report(tot, f, r)
        expect("run: skip is non-fatal", (r, len(tot["content_skipped"]), rc), ([], 1, 0))

    if fails:
        for x in fails:
            print("SELF-TEST FAIL " + x)
        print("self-test FAILED: %d of %d assertion(s) failed" % (len(fails), CASES[0]))
        return 1
    print("self-test OK (%d assertions): match, stale, unserved, dep-exempt, dep-without-dependent, unmappable, no-kind, no-CRD, foreign, whole-set, allowlist, denominator, fail-closed, K=0, content: match/extra/minimal-silent/both-directions/skip/absent/no-schema/stale-tag/classifier/run" % CASES[0])
    return 0


def main():
    if "--self-test" in sys.argv:
        return selftest()
    try:
        tot, findings, refusals = run(TESTS, PINS, STALE)
    except Exception as e:
        print("REFUSE cannot run: %s: %s" % (type(e).__name__, e))
        return 1
    return report(tot, findings, refusals)


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-test-fixture-served-tags.py", allow_abbrev=False,
                                 description='test-fixture-served-tags gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _parse_args(sys.argv[1:])
    sys.exit(main())
