#!/usr/bin/env python3
"""Runtime half of the image lock, and the completeness gate that compares it with a running cluster.

WHY. build-image-lock.py renders every PINNED chart and records the images the render emits. That is the
CHART-DERIVED lock, and it is structurally blind to anything a chart render does not contain:
  control plane     core-provider, chart-inspector and composition-dynamic-controller (cdc) are in neither the
                    pins file nor any CompositionDefinition. core-provider and chart-inspector are ordinary pod
                    specs in the core-provider chart the installer depends on; the cdc image is NOT a pod spec
                    anywhere: core-provider writes it into each per-CD Deployment at runtime from a template it
                    ships in a ConfigMap `<release>-cdc-deployment-<hash>` (keys deployment.yaml and
                    pool-deployment.yaml, each with a fully-resolved `image:` line). Parsing those two keys out of
                    the render follows the same values resolution helm already did, so it cannot drift from it.
  operator-spawned  images an operator composes or defaults (a database operator's built-in default image, an
                    image assembled from an env var plus a CR version), and the vcluster distribution images.
  outside any CD    a pinned component a cluster runs with no CompositionDefinition.
  injected          sidecars added at admission.

THE LOCK HAS TWO HALVES.
  derived   the control-plane images, DERIVED at build time by rendering the core-provider chart (one OCI pull).
  declared  .github/scripts/runtime-image-lock-declared.yaml: what no render can contain, each entry carrying its
            PROVENANCE (category, mechanism, source) and a `coverage` state:
              runtime-only        only a runtime mechanism puts this reference on a cluster
              chart-sweep-covers  the chart-derived lock ALSO has it, under the component named by `via`
            The two states are machine-readable and are cross-checked against a chart lock when one is supplied.
  Declared entries are OBSERVED on a running cluster, not derived: an operator's built-in default is compiled into
  the operator, so for those the live pod is the only source. They go stale when the operator moves, which is what
  each entry's `pins` list is for.

THREE COMMANDS.
  build    network (one `helm pull`), writes the lock. Deterministic: sorted keys, no timestamps.
  check    OFFLINE, CI-safe: validates the declared file (structure, enums, pin names, exclusion rules, floors),
           and, when --lock is given, the lock's internal consistency against chart/Chart.yaml and the declared
           file; with --chart-lock also verifies every `chart-sweep-covers` claim. Runs on every PR.
  cluster  DELIBERATE, never CI: compares the lock (runtime + chart lock) with `kubectl get ... -A -o json`.
           READ-ONLY: the only kubectl verb this script can build is `get`. Walks containers, initContainers,
           ephemeralContainers and spec.volumes[].image.reference of every pod, plus a CronJob's template at
           spec.jobTemplate.spec.template.spec (a CronJob between runs has no pod). Reports BOTH directions.

CLUSTER-MODE PASS CONDITION (exit 0 needs all three):
  1. running-but-unlocked is EMPTY (a reference in a pod, outside every exclusion, in neither lock);
  2. no INJECTED container: a container on a pod that its owning ReplicaSet/StatefulSet/DaemonSet/Job template does
     not declare, or any ephemeral container, unless its reference is a lock entry of category admission-injected;
  3. every RUNTIME-lock entry is running somewhere (it was declared live; absent means the lock is wrong or the
     component is gone).
  Chart-locked-but-not-running is REPORTED, split into excused (every source component's feature is named in
  --features-off) and unexplained, but does not fail by default: one cluster legitimately runs a SUBSET of the
  lock. --fail-on-unexplained makes it fail.

EXCLUSIONS are an explicit, named list in the declared file, printed with what each swallowed, never a glob:
  gkeSystem          registry host suffix + path prefix + EXACT repository name, all three. A Krateo image on that
                     host, or a repository not on the list, is not excluded.
  tenantSyncedPods   pods carrying the single exact key vcluster.loft.sh/managed-by (copied from a tenant's virtual
                     cluster by the syncer). Their refs still count as RUNNING (so a locked CoreDNS seen only in a
                     synced pod is running); their UNLOCKED refs are listed, not failed.
  --features-off     feature names, validated against the pins; excuses chart-locked-not-running only.

FAIL-CLOSED FLOORS. Refuses (exit 2) rather than reporting success on an implausibly small input: a declared file
or lock with fewer entries than the floor, fewer than MIN_PINS pins, a snapshot with fewer than MIN_PODS pods or too
few templated workloads to detect injection, a chart lock with too few refs, a lock with no control-plane entry.

EXIT CODES. 0 pass; 1 findings (check: errors; cluster: pass-condition violated); 2 refused (unreadable input,
floor, bad flag); 4 internal error.

    runtime-image-lock.py build --out runtime-lock.json [--cache DIR] [--chart-dir DIR]
    runtime-image-lock.py check [--lock runtime-lock.json] [--chart-lock chart-lock.json] [--strict]
    runtime-image-lock.py cluster --lock runtime-lock.json --chart-lock chart-lock.json
                                  (--context CTX | --snapshot FILE) [--features-off F ...] [--json-out FILE]
    runtime-image-lock.py --self-test
"""
import argparse
import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("PyYAML is required by runtime-image-lock.py", file=sys.stderr)
    sys.exit(4)

HERE = os.path.dirname(os.path.abspath(__file__))
PINS = "chart/files/component-pins.min.yaml"
CHART_YAML = "chart/Chart.yaml"
VALUES_YAML = "chart/values.yaml"
DECLARED = os.path.join(HERE, "runtime-image-lock-declared.yaml")
CORE_PROVIDER = "core-provider"
RELEASE = "installer"  # the release name only shapes ConfigMap names; the image text does not depend on it

# Floors. Raise as the inputs grow; never lower to make something pass.
MIN_PINS = 80          # ~112 on 2026-12
MIN_DECLARED = 10      # 14 declared entries on 2026-12
MIN_GKE_REPOS = 25     # 33 measured on 2026-12
MIN_LOCK_ENTRIES = 12  # 3 derived + 14 declared on 2026-12
MIN_CHART_LOCK_REFS = 50   # 78 on 2026-12
MIN_PODS = 50          # ~450 on the demo cluster; a platform install has well over this
MIN_TEMPLATED = 10     # workloads (RS/STS/DS/Job) in the snapshot: below this injection detection is blind
MIN_OBSERVED_REFS = 20

CATEGORIES = {
    "control-plane": {"core-provider-pod-spec", "core-provider-cdc-template"},
    "controller-flag": {"controller-flag"},
    "operator-spawned": {"operator-builtin-default", "operator-composed-image", "operator-cr-image", "operator-env-image"},
    "component-outside-cd": {"hand-installed-component"},
    "tenant-runtime": {"distribution-builtin-default"},
    "admission-injected": {"admission-injection"},
}
COVERAGE = ("runtime-only", "chart-sweep-covers")
ENTRY_KEYS = {"ref", "category", "mechanism", "coverage", "via", "pins", "source", "observedOn"}
ENTRY_REQUIRED = {"ref", "category", "mechanism", "coverage", "source", "observedOn", "pins"}
LOCK_ENTRY_KEYS = ENTRY_KEYS | {"derived"}
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
GLOB = re.compile(r"[*?\[\]{}]")
REGION = re.compile(r"^[a-z]+-[a-z]+\d+$")
CDC_CM = re.compile(r"-cdc-deployment-[0-9a-f]+$")
CDC_KEYS = ("deployment.yaml", "pool-deployment.yaml")
INJECTION_OWNERS = ("ReplicaSet", "StatefulSet", "DaemonSet", "Job")
SNAPSHOT_KINDS = "pods,replicasets,statefulsets,daemonsets,jobs,cronjobs"
TENANT_MARKER = "vcluster.loft.sh/managed-by"


class Refuse(Exception):
    """Exit 2."""


def load_bil():
    """Import build-image-lock.py (hyphenated name): reuse its extraction and helm helpers, do not rewrite them."""
    spec = importlib.util.spec_from_file_location("bil", os.path.join(HERE, "build-image-lock.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


BIL = load_bil()


# ---------------------------------------------------------------- references

def canon(ref):
    """One spelling per image: Docker Hub's docker.io/ and library/ prefixes folded away; tag and digest KEPT."""
    r = ref.strip()
    for pre in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if r.startswith(pre):
            r = r[len(pre):]
            break
    if r.startswith("library/"):
        r = r[len("library/"):]
    return r


def has_version(ref):
    """True when the reference names a tag or a digest (the part after the last '/')."""
    return "@" in ref or ":" in ref.rsplit("/", 1)[-1]


def repo_of(ref):
    """host/path with tag and digest removed (not canonicalised)."""
    r = ref.split("@", 1)[0]
    head, _, last = r.rpartition("/")
    last = last.split(":", 1)[0]
    return (head + "/" + last) if head else last


def tag_of(ref):
    r = ref.split("@", 1)[0]
    last = r.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else ""


# ---------------------------------------------------------------- pins, chart, declared

def read_pins(path):
    try:
        pins = BIL.read_pins(path)
    except BIL.Refuse as e:
        raise Refuse(str(e))
    if len(pins) < MIN_PINS:
        raise Refuse("pins file %s has %d components, floor %d: the parse is stale, not the fleet smaller" % (path, len(pins), MIN_PINS))
    return pins


def pin_index(pins):
    return {p["name"]: p["version"] for p in pins}


def feature_names(pins):
    out = set()
    for p in pins:
        if isinstance(p.get("feature"), str):
            out.add(p["feature"])
        for f in p.get("alsoFeatures") or []:
            out.add(f)
    return out


def read_core_provider_dep(chart_yaml):
    try:
        with open(chart_yaml) as f:
            doc = yaml.safe_load(f)
        deps = [d for d in doc["dependencies"] if d.get("name") == CORE_PROVIDER]
    except Exception as e:
        raise Refuse("cannot read %s: %s" % (chart_yaml, e))
    if len(deps) != 1:
        raise Refuse("%s declares %d %s dependencies, expected exactly 1" % (chart_yaml, len(deps), CORE_PROVIDER))
    d = deps[0]
    for k in ("version", "repository"):
        if not isinstance(d.get(k), str) or not d[k]:
            raise Refuse("the %s dependency has no string %r" % (CORE_PROVIDER, k))
    return {"chart": CORE_PROVIDER, "version": d["version"], "registry": d["repository"].rstrip("/")}


def load_yaml(path, what):
    try:
        with open(path) as f:
            return yaml.safe_load(f)
    except Exception as e:
        raise Refuse("cannot read %s %s: %s" % (what, path, e))


def validate_ref(ref, where, errs):
    if not isinstance(ref, str) or not ref.strip():
        errs.append("%s: ref is not a non-empty string" % where)
        return False
    if ref != ref.strip() or re.search(r"\s", ref) or "{{" in ref or not BIL.looks_like_ref(ref):
        errs.append("%s: %r is not a plain image reference" % (where, ref))
        return False
    if not has_version(ref):
        errs.append("%s: %r names no tag and no digest (a lock entry must be exact)" % (where, ref))
        return False
    if tag_of(ref) == "latest":
        errs.append("%s: %r uses the tag `latest`, which is not a version" % (where, ref))
        return False
    return True


def validate_entry(e, where, pins, errs, stale, allowed_keys=ENTRY_KEYS, derived=False):
    if not isinstance(e, dict):
        errs.append("%s: entry is not a mapping" % where)
        return
    extra = sorted(set(e) - allowed_keys)
    if extra:
        errs.append("%s: unknown key(s) %s" % (where, ", ".join(extra)))
    missing = sorted((ENTRY_REQUIRED - ({"observedOn", "pins"} if derived else set())) - set(e))
    if missing:
        errs.append("%s: missing key(s) %s" % (where, ", ".join(missing)))
    validate_ref(e.get("ref"), where, errs)
    cat, mech = e.get("category"), e.get("mechanism")
    if cat not in CATEGORIES:
        errs.append("%s: category %r is not one of %s" % (where, cat, ", ".join(sorted(CATEGORIES))))
    elif mech not in CATEGORIES[cat]:
        errs.append("%s: mechanism %r is not valid for category %s (%s)" % (where, mech, cat, ", ".join(sorted(CATEGORIES[cat]))))
    cov = e.get("coverage")
    if cov not in COVERAGE:
        errs.append("%s: coverage %r is not one of %s" % (where, cov, ", ".join(COVERAGE)))
    via = e.get("via")
    if cov == "chart-sweep-covers" and not via:
        errs.append("%s: coverage chart-sweep-covers needs `via`, the component whose render holds it" % where)
    if via is not None and via not in pins:
        errs.append("%s: via %r is not a component in the pins file" % (where, via))
    if not isinstance(e.get("source"), str) or len(e["source"].strip()) < 20:
        errs.append("%s: source must be a sentence naming the mechanism (>= 20 chars)" % where)
    if not derived:
        if not isinstance(e.get("observedOn"), str) or not DATE.match(e.get("observedOn") or ""):
            errs.append("%s: observedOn must be a YYYY-MM-DD string" % where)
        ps = e.get("pins")
        if not isinstance(ps, list):
            errs.append("%s: pins must be a list (empty when the source is not a pinned component)" % where)
        else:
            for p in ps:
                if not isinstance(p, dict) or set(p) != {"component", "version"}:
                    errs.append("%s: each pins item must be {component, version}" % where)
                elif p["component"] not in pins:
                    errs.append("%s: pins names %r, which is not in the pins file" % (where, p["component"]))
                elif str(p["version"]) != pins[p["component"]]:
                    stale.append("%s: verified at %s %s, pins file now has %s" % (where, p["component"], p["version"], pins[p["component"]]))


def validate_exclusions(ex, errs):
    if not isinstance(ex, dict) or set(ex) != {"gkeSystem", "tenantSyncedPods"}:
        errs.append("exclusions: must hold exactly gkeSystem and tenantSyncedPods")
        return
    g, t = ex["gkeSystem"], ex["tenantSyncedPods"]
    if not isinstance(g, dict) or set(g) != {"reason", "registryHostSuffix", "repositoryPathPrefix", "repositories"}:
        errs.append("exclusions.gkeSystem: keys must be reason, registryHostSuffix, repositoryPathPrefix, repositories")
    else:
        if not isinstance(g["reason"], str) or len(g["reason"].strip()) < 20:
            errs.append("exclusions.gkeSystem: reason must be a sentence")
        suf, pre, repos = g["registryHostSuffix"], g["repositoryPathPrefix"], g["repositories"]
        if not (isinstance(suf, str) and suf.startswith("-") and "." in suf and not GLOB.search(suf)):
            errs.append("exclusions.gkeSystem.registryHostSuffix must be a literal like -artifactregistry.gcr.io")
        if not (isinstance(pre, str) and pre.endswith("/") and not pre.startswith("/") and not GLOB.search(pre)):
            errs.append("exclusions.gkeSystem.repositoryPathPrefix must be a literal path ending in /")
        if not isinstance(repos, list) or len(repos) < MIN_GKE_REPOS:
            errs.append("exclusions.gkeSystem.repositories: %s entries, floor %d (the list was truncated or emptied)"
                        % (len(repos) if isinstance(repos, list) else "no", MIN_GKE_REPOS))
        else:
            seen = set()
            for r in repos:
                if not isinstance(r, str) or not r or r != r.strip() or r.startswith("/") or r.endswith("/"):
                    errs.append("exclusions.gkeSystem.repositories: %r is not a clean path" % (r,))
                elif GLOB.search(r):
                    errs.append("exclusions.gkeSystem.repositories: %r contains a wildcard; an exclusion is an exact repository name" % r)
                elif "krateo" in r.lower():
                    errs.append("exclusions.gkeSystem.repositories: %r names Krateo; it cannot be a GKE system image" % r)
                elif ":" in r or "@" in r:
                    errs.append("exclusions.gkeSystem.repositories: %r carries a tag or digest; list the repository only" % r)
                elif r in seen:
                    errs.append("exclusions.gkeSystem.repositories: %r is listed twice" % r)
                seen.add(r)
    if not isinstance(t, dict) or set(t) != {"reason", "markerKey"}:
        errs.append("exclusions.tenantSyncedPods: keys must be reason, markerKey")
    else:
        if not isinstance(t["reason"], str) or len(t["reason"].strip()) < 20:
            errs.append("exclusions.tenantSyncedPods: reason must be a sentence")
        k = t["markerKey"]
        if not (isinstance(k, str) and "/" in k and not GLOB.search(k) and k == k.strip()):
            errs.append("exclusions.tenantSyncedPods.markerKey must be one literal label/annotation key")


def gke_excludes(ref, g):
    """True when the reference is on the explicit GKE-system list: host suffix AND path prefix AND exact repo."""
    r = repo_of(ref)
    host, _, path = r.partition("/")
    suf = g["registryHostSuffix"]
    if not host.endswith(suf) or not REGION.match(host[:-len(suf)]):
        return False
    pre = g["repositoryPathPrefix"]
    return path.startswith(pre) and path[len(pre):] in set(g["repositories"])


def validate_declared(doc, pins):
    """-> (errors, stale). Pure."""
    errs, stale = [], []
    if not isinstance(doc, dict) or set(doc) - {"schema", "entries", "exclusions"} or doc.get("schema") != 1:
        return ["declared file: top level must be {schema: 1, entries, exclusions} and nothing else"], stale
    entries = doc.get("entries")
    if not isinstance(entries, list) or len(entries) < MIN_DECLARED:
        errs.append("declared file: %s entries, floor %d (the file was truncated or emptied)"
                    % (len(entries) if isinstance(entries, list) else "no", MIN_DECLARED))
        entries = entries if isinstance(entries, list) else []
    seen = {}
    for i, e in enumerate(entries):
        where = "entries[%d]%s" % (i, (" " + e["ref"]) if isinstance(e, dict) and isinstance(e.get("ref"), str) else "")
        validate_entry(e, where, pins, errs, stale)
        if isinstance(e, dict) and isinstance(e.get("ref"), str):
            c = canon(e["ref"])
            if c in seen:
                errs.append("%s: duplicates %s" % (where, seen[c]))
            seen[c] = where
    validate_exclusions(doc.get("exclusions"), errs)
    g = (doc.get("exclusions") or {}).get("gkeSystem") if isinstance(doc.get("exclusions"), dict) else None
    if isinstance(g, dict) and isinstance(g.get("repositories"), list) and isinstance(g.get("registryHostSuffix"), str):
        for i, e in enumerate(entries):
            if isinstance(e, dict) and isinstance(e.get("ref"), str):
                try:
                    if gke_excludes(e["ref"], g):
                        errs.append("entries[%d] %s is swallowed by exclusions.gkeSystem; a locked image cannot also be excluded" % (i, e["ref"]))
                except (KeyError, TypeError):
                    pass
    return errs, stale


# ---------------------------------------------------------------- control plane (derived)

def container_refs(spec):
    for key in ("containers", "initContainers"):
        for c in (spec or {}).get(key) or []:
            if isinstance(c, dict) and isinstance(c.get("image"), str):
                yield key, c.get("name", "?"), c["image"]


def derive_control_plane(text, meta):
    """The core-provider render -> sorted lock entries. Fails closed: a missing mechanism, a missing key, or ANY image
    in the render this function did not attribute is a Refuse, so a new image in the chart cannot slip past."""
    try:
        docs = [d for d in yaml.safe_load_all(text) if d]
    except yaml.YAMLError as e:
        raise Refuse("the core-provider render is not valid YAML: %s" % " ".join(str(e).split())[:300])
    found = {}  # canon ref -> (ref, [sources], mechanism)

    def add(ref, mech, src):
        if not BIL.looks_like_ref(ref):
            raise Refuse("control-plane image %r (%s) is not a resolved reference" % (ref, src))
        k = canon(ref)
        if k in found and found[k][2] != mech:
            raise Refuse("%s is produced by two different mechanisms (%s, %s)" % (ref, found[k][2], mech))
        found.setdefault(k, (ref, [], mech))[1].append(src)

    ver = meta["version"]
    cdc_cms = 0
    for d in docs:
        if not isinstance(d, dict):
            continue
        kind, name = d.get("kind"), (d.get("metadata") or {}).get("name", "?")
        if kind == "Deployment":
            spec = (((d.get("spec") or {}).get("template") or {}).get("spec"))
            for key, cname, ref in container_refs(spec):
                add(ref, "core-provider-pod-spec", "Deployment/%s %s %s of the %s chart %s" % (name, key[:-1] if key == "containers" else "initContainer", cname, CORE_PROVIDER, ver))
        elif kind == "ConfigMap" and CDC_CM.search(name):
            cdc_cms += 1
            data = d.get("data") or {}
            for key in CDC_KEYS:
                if key not in data:
                    raise Refuse("ConfigMap %s has no %s: the cdc template mechanism changed; refusing to guess" % (name, key))
                refs = sorted({m.group(1) for m in BIL.TEXT_IMAGE.finditer(data[key]) if BIL.looks_like_ref(m.group(1))})
                if len(refs) != 1:
                    raise Refuse("ConfigMap %s key %s holds %d resolved image lines (%s), expected exactly 1" % (name, key, len(refs), ", ".join(refs) or "none"))
                add(refs[0], "core-provider-cdc-template",
                    "ConfigMap/%s key %s of the %s chart %s: the image core-provider writes into each per-CD controller Deployment" % (re.sub(r"-[0-9a-f]+$", "-<hash>", name), key, CORE_PROVIDER, ver))
    if cdc_cms != 1:
        raise Refuse("the render holds %d cdc-deployment ConfigMaps, expected exactly 1" % cdc_cms)
    if not any(v[2] == "core-provider-pod-spec" for v in found.values()):
        raise Refuse("no pod-spec image in any Deployment of the core-provider render")
    imgs, other, emb, _n = BIL.extract_rendered(text)
    loose = sorted({canon(r) for r in imgs | other | emb} - set(found))
    if loose:
        raise Refuse("the core-provider render holds image(s) this script did not attribute to a mechanism: %s. "
                     "Add the mechanism here and to the lock; do not silence this." % ", ".join(loose))
    out = []
    for k in sorted(found):
        ref, srcs, mech = found[k]
        out.append({"ref": ref, "category": "control-plane", "mechanism": mech, "coverage": "runtime-only",
                    "via": None, "derived": True, "source": "; ".join(sorted(set(srcs)))})
    return out


def build_lock(declared, control, meta):
    entries = [dict(e, derived=False, via=e.get("via")) for e in declared["entries"]] + control
    keys = {}
    for e in entries:
        k = canon(e["ref"])
        if k in keys:
            raise Refuse("%s is both a declared entry and a derived control-plane entry; remove the declared one" % e["ref"])
        keys[k] = e
    entries.sort(key=lambda e: canon(e["ref"]))
    return {"schema": 1, "controlPlane": meta, "entries": entries, "exclusions": declared["exclusions"]}


def dump(obj):
    return json.dumps(obj, sort_keys=True, indent=2) + "\n"


def do_build(declared_path, pins_path, chart_yaml, values_yaml, cache, chart_dir, runner=None):
    pins = read_pins(pins_path)
    declared = load_yaml(declared_path, "declared file")
    errs, _stale = validate_declared(declared, pin_index(pins))
    if errs:
        raise Refuse("the declared file is invalid; run `check`:\n  " + "\n  ".join(errs))
    meta = read_core_provider_dep(chart_yaml)
    values = (load_yaml(values_yaml, "values") or {}).get(CORE_PROVIDER) or {}
    if not isinstance(values, dict):
        raise Refuse("%s: the %s key is not a mapping" % (values_yaml, CORE_PROVIDER))
    if chart_dir is None:
        dest = cache or tempfile.mkdtemp(prefix="runtime-image-lock-")
        sub = [os.path.join(dest, x) for x in sorted(os.listdir(dest)) if os.path.isdir(os.path.join(dest, x))] if os.path.isdir(dest) else []
        if len(sub) == 1:
            chart_dir = sub[0]
        else:
            chart_dir, err = BIL.pull_chart((meta["registry"], CORE_PROVIDER, meta["version"]), dest, **({"runner": runner} if runner else {}))
            if err:
                raise Refuse("cannot pull the core-provider chart: %s" % err)
    text, err = BIL.render_chart(RELEASE, chart_dir, [], values=values, **({"runner": runner} if runner else {}))
    if err:
        raise Refuse("cannot render the core-provider chart: %s" % err)
    meta = dict(meta, valuesSource="%s#%s" % (values_yaml, CORE_PROVIDER))
    return build_lock(declared, derive_control_plane(text, meta), meta)


# ---------------------------------------------------------------- offline check

def read_chart_lock(path):
    """build-image-lock.py's output -> {canon ref: sorted components}. Refuses a failed or implausibly small lock."""
    doc = load_yaml(path, "chart lock")
    comps = doc.get("components") if isinstance(doc, dict) else None
    if not isinstance(comps, dict) or not comps:
        raise Refuse("chart lock %s has no components" % path)
    bad = sorted(n for n, c in comps.items() if c.get("status") != "rendered")
    if bad:
        raise Refuse("chart lock %s has components that did not render (%s); a lock with holes is not a lock" % (path, ", ".join(bad[:5])))
    refs = {}
    for n, c in comps.items():
        for k in ("images", "otherImageRefs", "embeddedImageRefs"):
            for r in c.get(k) or []:
                refs.setdefault(canon(r), set()).add(n)
    if len(refs) < MIN_CHART_LOCK_REFS:
        raise Refuse("chart lock %s has %d distinct refs, floor %d" % (path, len(refs), MIN_CHART_LOCK_REFS))
    return {k: sorted(v) for k, v in refs.items()}


def validate_lock(lock, declared, pins, dep):
    errs, stale = [], []
    if not isinstance(lock, dict) or set(lock) != {"schema", "controlPlane", "entries", "exclusions"} or lock.get("schema") != 1:
        return ["lock: top level must be exactly {schema: 1, controlPlane, entries, exclusions}"]
    cp = lock["controlPlane"]
    if not isinstance(cp, dict) or cp.get("chart") != CORE_PROVIDER:
        errs.append("lock.controlPlane: not a %s record" % CORE_PROVIDER)
    else:
        if cp.get("version") != dep["version"] or cp.get("registry") != dep["registry"]:
            errs.append("lock.controlPlane is %s %s from %s but chart/Chart.yaml depends on %s %s from %s: the lock is STALE, rebuild it"
                        % (cp.get("chart"), cp.get("version"), cp.get("registry"), CORE_PROVIDER, dep["version"], dep["registry"]))
    ents = lock["entries"]
    if not isinstance(ents, list) or len(ents) < MIN_LOCK_ENTRIES:
        errs.append("lock: %s entries, floor %d" % (len(ents) if isinstance(ents, list) else "no", MIN_LOCK_ENTRIES))
        return errs
    seen, order = set(), []
    for i, e in enumerate(ents):
        where = "lock.entries[%d]%s" % (i, (" " + e["ref"]) if isinstance(e, dict) and isinstance(e.get("ref"), str) else "")
        validate_entry(e, where, pins, errs, stale, LOCK_ENTRY_KEYS, derived=bool(isinstance(e, dict) and e.get("derived")))
        if isinstance(e, dict) and isinstance(e.get("ref"), str):
            k = canon(e["ref"])
            if k in seen:
                errs.append("%s: duplicate reference" % where)
            seen.add(k)
            order.append(k)
            if e.get("derived") and e.get("category") != "control-plane":
                errs.append("%s: a derived entry must be category control-plane" % where)
            if e.get("category") == "control-plane" and not e.get("derived"):
                errs.append("%s: a control-plane entry must be derived, not declared" % where)
    if order != sorted(order):
        errs.append("lock.entries are not sorted by reference (a lock must be canonical)")
    derived = [e for e in ents if isinstance(e, dict) and e.get("derived")]
    names = {repo_of(e["ref"]).rsplit("/", 1)[-1] for e in derived if isinstance(e.get("ref"), str)}
    for need in (CORE_PROVIDER, "chart-inspector", "composition-dynamic-controller"):
        if need not in names:
            errs.append("lock has no derived control-plane entry for %s" % need)
    if declared is not None:
        mine = [{k: v for k, v in e.items() if k != "derived"} for e in ents if isinstance(e, dict) and not e.get("derived")]
        want = [{k: v for k, v in dict(e, via=e.get("via")).items()} for e in declared["entries"]]
        key = lambda e: canon(e["ref"])
        if sorted(mine, key=key) != sorted(want, key=key):
            errs.append("lock's declared entries differ from %s: the lock is STALE, rebuild it" % os.path.basename(DECLARED))
        if lock["exclusions"] != declared["exclusions"]:
            errs.append("lock's exclusions differ from the declared file: the lock is STALE, rebuild it")
    return errs


def cross_check_chart_lock(entries, chart_lock):
    """-> (errors, warnings). A covers claim must be true; a runtime-only claim that is false is only a mislabel."""
    errs, warns = [], []
    for e in entries:
        k = canon(e["ref"])
        comps = chart_lock.get(k)
        if e["coverage"] == "chart-sweep-covers":
            if not comps:
                errs.append("%s claims chart-sweep-covers via %s but the chart lock does not contain it" % (e["ref"], e["via"]))
            elif e.get("via") not in comps:
                errs.append("%s claims chart-sweep-covers via %s but the chart lock has it under %s" % (e["ref"], e["via"], ", ".join(comps)))
        elif comps:
            warns.append("%s is marked runtime-only but the chart lock also has it (%s): relabel it chart-sweep-covers" % (e["ref"], ", ".join(comps)))
    return errs, warns


def check_offline(pins_path, chart_yaml, declared_path, lock_path=None, chart_lock_path=None, strict=False):
    """-> (exit code, lines)."""
    pins = read_pins(pins_path)
    pidx = pin_index(pins)
    declared = load_yaml(declared_path, "declared file")
    errs, stale = validate_declared(declared, pidx)
    notes = ["pins read: %d" % len(pins),
             "declared entries: %d; gkeSystem repositories: %d"
             % (len(declared.get("entries") or []) if isinstance(declared, dict) else 0,
                len(((declared or {}).get("exclusions") or {}).get("gkeSystem", {}).get("repositories") or []) if isinstance(declared, dict) else 0)]
    entries = list(declared.get("entries") or []) if isinstance(declared, dict) and isinstance(declared.get("entries"), list) else []
    warns = []
    if lock_path:
        dep = read_core_provider_dep(chart_yaml)
        lock = load_yaml(lock_path, "lock")
        lerrs = validate_lock(lock, declared if not errs else None, pidx, dep)
        errs += lerrs
        notes.append("lock checked: %s entries" % (len(lock.get("entries") or []) if isinstance(lock, dict) else "?"))
        if isinstance(lock, dict) and isinstance(lock.get("entries"), list) and not lerrs:
            entries = lock["entries"]
    else:
        notes.append("NOT CHECKED: lock (no --lock): control-plane derivation, lock staleness vs chart/Chart.yaml")
    if chart_lock_path:
        cl = read_chart_lock(chart_lock_path)
        e2, w2 = cross_check_chart_lock([e for e in entries if isinstance(e, dict) and isinstance(e.get("ref"), str)], cl)
        errs += e2
        warns += w2
        notes.append("coverage claims cross-checked against the chart lock (%d distinct refs)" % len(cl))
    else:
        notes.append("NOT CHECKED: `chart-sweep-covers` claims (no --chart-lock): they are DECLARATIONS until run with the chart lock")
    for s in stale:
        (errs if strict else warns).append("STALE " + s)
    out = list(notes)
    out += ["ERROR  " + e for e in errs] + ["WARN   " + w for w in sorted(warns)]
    out.append("RESULT: %s (%d error(s), %d warning(s)%s)" % ("FAIL" if errs else "PASS", len(errs), len(warns), ", strict" if strict else ""))
    return (1 if errs else 0), out


# ---------------------------------------------------------------- cluster mode

def fetch_snapshot(context, runner=None):
    """READ-ONLY. The argv is built from constants plus the context; `get` is the only verb that can appear."""
    argv = ["kubectl", "--context", context, "get", SNAPSHOT_KINDS, "-A", "-o", "json"]
    assert argv[3] == "get" and "-A" in argv
    p = (runner or subprocess.run)(argv, capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise Refuse("kubectl get failed (exit %d): %s" % (p.returncode, " ".join(p.stderr.split())[:300]))
    try:
        return json.loads(p.stdout)
    except ValueError as e:
        raise Refuse("kubectl output is not JSON: %s" % e)


def fetch_cds(context, runner=None):
    """READ-ONLY, same shape as fetch_snapshot."""
    argv = ["kubectl", "--context", context, "get", "compositiondefinitions.core.krateo.io", "-A", "-o", "json"]
    assert argv[3] == "get"
    p = (runner or subprocess.run)(argv, capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise Refuse("kubectl get compositiondefinitions failed (exit %d): %s" % (p.returncode, " ".join(p.stderr.split())[:300]))
    try:
        return json.loads(p.stdout)
    except ValueError as e:
        raise Refuse("kubectl output is not JSON: %s" % e)


def spec_refs(spec):
    """(ref, field) for every image a pod spec names: containers, initContainers, ephemeralContainers, image volumes."""
    spec = spec or {}
    for key in ("containers", "initContainers", "ephemeralContainers"):
        for c in spec.get(key) or []:
            if isinstance(c, dict) and isinstance(c.get("image"), str) and c["image"]:
                yield c["image"], "%s/%s" % (key, c.get("name", "?"))
    for v in spec.get("volumes") or []:
        img = v.get("image") if isinstance(v, dict) else None
        if isinstance(img, dict) and isinstance(img.get("reference"), str) and img["reference"]:
            yield img["reference"], "volumes/%s" % v.get("name", "?")


def pod_template_spec(obj):
    spec = obj.get("spec") or {}
    if obj.get("kind") == "CronJob":
        return ((((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec"))
    return (spec.get("template") or {}).get("spec")


def declared_container_names(spec):
    return {c.get("name") for key in ("containers", "initContainers") for c in (spec or {}).get(key) or [] if isinstance(c, dict)}


def build_lookup(lock, chart_lock):
    """canon ref -> {"runtime": entry|None, "chart": [components]}; plus the tag-less (repo-only) refs of the chart lock."""
    L, repo_only = {}, {}
    for e in lock["entries"]:
        L.setdefault(canon(e["ref"]), {"runtime": None, "chart": []})["runtime"] = e
    for ref, comps in chart_lock.items():
        if not has_version(ref):
            repo_only[ref] = comps
        else:
            L.setdefault(ref, {"runtime": None, "chart": []})["chart"] = comps
    return L, repo_only


def compare(snapshot, lock, chart_lock, pins, features_off=(), floors=None):
    """-> result dict with `failures`. Raises Refuse on an implausibly small input."""
    fl = dict(MIN_PODS=MIN_PODS, MIN_TEMPLATED=MIN_TEMPLATED, MIN_OBSERVED_REFS=MIN_OBSERVED_REFS,
              MIN_LOCK_ENTRIES=MIN_LOCK_ENTRIES)
    fl.update(floors or {})
    items = snapshot.get("items") if isinstance(snapshot, dict) else None
    if not isinstance(items, list):
        raise Refuse("snapshot has no items list")
    if len(lock.get("entries") or []) < fl["MIN_LOCK_ENTRIES"]:
        raise Refuse("lock has %d entries, floor %d" % (len(lock.get("entries") or []), fl["MIN_LOCK_ENTRIES"]))
    if not any(e.get("category") == "control-plane" for e in lock["entries"]):
        raise Refuse("lock has no control-plane entry: it was not built by `build`")
    known = feature_names(pins)
    unknown = sorted(set(features_off) - known)
    if unknown:
        raise Refuse("--features-off names no feature in the pins file: %s" % ", ".join(unknown))
    ex = lock["exclusions"]
    g, marker = ex["gkeSystem"], ex["tenantSyncedPods"]["markerKey"]
    L, repo_only = build_lookup(lock, chart_lock)
    pidx = {p["name"]: p for p in pins}

    pods = [i for i in items if i.get("kind") == "Pod"]
    templ = {}
    for i in items:
        if i.get("kind") in INJECTION_OWNERS:
            templ[(i["kind"], i["metadata"].get("namespace"), i["metadata"]["name"])] = declared_container_names(pod_template_spec(i))
    if len(pods) < fl["MIN_PODS"]:
        raise Refuse("snapshot has %d pods, floor %d: this is not the whole cluster" % (len(pods), fl["MIN_PODS"]))
    if len(templ) < fl["MIN_TEMPLATED"]:
        raise Refuse("snapshot has %d templated workloads (ReplicaSet/StatefulSet/DaemonSet/Job), floor %d: injection detection would be blind"
                     % (len(templ), fl["MIN_TEMPLATED"]))

    running = {}      # canon -> set of "ns/name" (every pod, including excluded: it is RUNNING)
    checked = {}      # canon -> set of ids, for the unlocked test (non-synced, non-gke)
    gke_refs, gke_pods = set(), set()
    synced_refs, synced_pods = {}, set()
    injected, unattrib, missing_owner = [], {}, 0
    for p in pods:
        md = p["metadata"]
        pid = "%s/%s" % (md.get("namespace"), md["name"])
        syn = marker in (md.get("labels") or {}) or marker in (md.get("annotations") or {})
        refs = list(spec_refs(p.get("spec")))
        for ref, _f in refs:
            running.setdefault(canon(ref), set()).add(pid)
        if syn:
            synced_pods.add(pid)
            for ref, _f in refs:
                synced_refs.setdefault(canon(ref), set()).add(pid)
            continue
        gke_here = False
        for ref, _f in refs:
            if gke_excludes(ref, g):
                gke_here = True
                gke_refs.add(canon(ref))
            else:
                checked.setdefault(canon(ref), set()).add(pid)
        if gke_here:
            gke_pods.add(pid)
        for c in (p.get("spec") or {}).get("ephemeralContainers") or []:
            injected.append({"pod": pid, "container": c.get("name"), "ref": c.get("image"), "why": "ephemeral container"})
        owner = next((o for o in md.get("ownerReferences") or [] if o.get("controller")), None)
        if not owner or owner.get("kind") not in INJECTION_OWNERS:
            unattrib[owner["kind"] if owner else "none"] = unattrib.get(owner["kind"] if owner else "none", 0) + 1
            continue
        names = templ.get((owner["kind"], md.get("namespace"), owner["name"]))
        if names is None:
            missing_owner += 1
            continue
        for c in declared_container_names(p.get("spec")) - names:
            ref = next((c2["image"] for k in ("containers", "initContainers") for c2 in (p["spec"].get(k) or []) if c2.get("name") == c), None)
            injected.append({"pod": pid, "container": c, "ref": ref, "why": "not in the owning %s template" % owner["kind"]})
    # a CronJob between runs has no pod: its template is the only place its images exist
    cron_refs = {}
    for i in items:
        if i.get("kind") == "CronJob":
            for ref, _f in spec_refs(pod_template_spec(i)):
                k = canon(ref)
                cron_refs.setdefault(k, set()).add("CronJob/%s/%s" % (i["metadata"].get("namespace"), i["metadata"]["name"]))
                running.setdefault(k, set()).update(cron_refs[k])
                if not gke_excludes(ref, g):
                    checked.setdefault(k, set()).update(cron_refs[k])
    if len(running) < fl["MIN_OBSERVED_REFS"]:
        raise Refuse("snapshot names %d distinct images, floor %d" % (len(running), fl["MIN_OBSERVED_REFS"]))

    failures = []
    unlocked = sorted(k for k in checked if k not in L)
    for k in unlocked:
        failures.append("running-but-unlocked: %s (%d pod(s))" % (k, len(checked[k])))
    inj_bad = []
    for j in injected:
        ent = L.get(canon(j["ref"] or ""), {}).get("runtime")
        j["locked"] = bool(ent)
        j["declaredInjected"] = bool(ent and ent.get("category") == "admission-injected")
        if not j["declaredInjected"]:
            inj_bad.append(j)
            failures.append("injected container: %s container %s image %s (%s)" % (j["pod"], j["container"], j["ref"], j["why"]))
    rt_missing = sorted(canon(e["ref"]) for e in lock["entries"] if canon(e["ref"]) not in running)
    for k in rt_missing:
        failures.append("runtime-locked-but-not-running: %s" % k)
    off = set(features_off)
    excused, unexplained = [], []
    for k, v in sorted(L.items()):
        if k in running or not v["chart"] or v["runtime"]:
            continue
        feats = set()
        for n in v["chart"]:
            c = pidx.get(n, {})
            feats |= ({c["feature"]} if isinstance(c.get("feature"), str) else set()) | set(c.get("alsoFeatures") or [])
        # every source component must be gated by an excused feature; a component with no feature is never excused
        ok = all(((pidx.get(n, {}).get("feature") in off) if pidx.get(n, {}).get("feature") else False) for n in v["chart"])
        (excused if ok else unexplained).append({"ref": k, "components": v["chart"]})
    return {
        "counts": {"pods": len(pods), "templatedWorkloads": len(templ), "distinctRunningRefs": len(running),
                   "checkedRefs": len(checked), "cronJobRefs": len(cron_refs)},
        "unlocked": [{"ref": k, "pods": sorted(checked[k])} for k in unlocked],
        "injected": sorted(injected, key=lambda j: (j["pod"], j["container"] or "")),
        "runtimeLockedNotRunning": rt_missing,
        "chartLockedNotRunning": {"excused": excused, "unexplained": unexplained,
                                  "repoOnlyNotComparable": sorted(repo_only)},
        "excluded": {"gkeSystem": {"pods": len(gke_pods), "refs": sorted(gke_refs)},
                     "tenantSyncedPods": {"pods": len(synced_pods), "refs": sorted(synced_refs),
                                          "unlockedRefs": sorted(k for k in synced_refs if k not in L)}},
        "unattributablePods": dict(sorted(unattrib.items())),
        "podsWhoseOwnerTemplateIsMissing": missing_owner,
        "failures": failures,
    }


def report(res, fail_on_unexplained=False):
    c = res["counts"]
    L = ["pods scanned: %d (templated workloads: %d, CronJob image refs: %d)" % (c["pods"], c["templatedWorkloads"], c["cronJobRefs"]),
         "distinct running image refs: %d (checked against the lock, after exclusions: %d)" % (c["distinctRunningRefs"], c["checkedRefs"]),
         "EXCLUDED gkeSystem: %d pod(s), %d distinct ref(s)" % (res["excluded"]["gkeSystem"]["pods"], len(res["excluded"]["gkeSystem"]["refs"])),
         "EXCLUDED tenantSyncedPods: %d pod(s), %d distinct ref(s), %d of them UNLOCKED (listed, not failed)"
         % (res["excluded"]["tenantSyncedPods"]["pods"], len(res["excluded"]["tenantSyncedPods"]["refs"]),
            len(res["excluded"]["tenantSyncedPods"]["unlockedRefs"]))]
    for r in res["excluded"]["tenantSyncedPods"]["unlockedRefs"]:
        L.append("  tenant-synced unlocked: %s" % r)
    L.append("pods not attributable to a templated owner (owner kind: count): %s" % (res["unattributablePods"] or "none"))
    L.append("RUNNING-BUT-UNLOCKED: %d" % len(res["unlocked"]))
    for u in res["unlocked"]:
        L.append("  %s  [%d pod(s), e.g. %s]" % (u["ref"], len(u["pods"]), ", ".join(u["pods"][:3])))
    L.append("INJECTED containers (not in the owning template, or ephemeral): %d" % len([j for j in res["injected"] if not j["declaredInjected"]]))
    for j in res["injected"]:
        L.append("  %s %s %s (%s)%s" % (j["pod"], j["container"], j["ref"], j["why"], " declared admission-injected" if j["declaredInjected"] else ""))
    L.append("RUNTIME-LOCKED-BUT-NOT-RUNNING: %d" % len(res["runtimeLockedNotRunning"]))
    for r in res["runtimeLockedNotRunning"]:
        L.append("  %s" % r)
    cl = res["chartLockedNotRunning"]
    L.append("CHART-LOCKED-BUT-NOT-RUNNING: %d excused by --features-off, %d unexplained%s, %d tag-less lock ref(s) not comparable"
             % (len(cl["excused"]), len(cl["unexplained"]), " (FAILS)" if fail_on_unexplained and cl["unexplained"] else " (reported, not failing)",
                len(cl["repoOnlyNotComparable"])))
    for x in cl["excused"]:
        L.append("  excused    %s  <- %s" % (x["ref"], ", ".join(x["components"])))
    for x in cl["unexplained"]:
        L.append("  unexplained %s  <- %s" % (x["ref"], ", ".join(x["components"])))
    for r in cl["repoOnlyNotComparable"]:
        L.append("  tag-less    %s" % r)
    return L


# ---- recorded inventory (status.chartImages) of CompositionDefinitions: OPTIONAL, informational
# core-provider >= 2.13.173 adds status.chartImages.capabilities {source, kubeVersion, unavailableGroups}. A failed
# API discovery leaves the PREVIOUS chartImages in place (well-formed, stale) and sets Synced=False. So a record is
# usable as coverage evidence only when ALL THREE hold; each arm is evaluated independently and named, so a dead
# arm is detectable. apiVersionsDigest is deliberately NOT read or computed: reproducing it needs core-provider's
# exact serialization, and an independently computed digest would manufacture false mismatches.
CD_TRUSTED = "trusted"
CD_UNKNOWN = "unknown"            # chartImages absent (ChartImagesRecorded Unknown): never read as "no images"
CD_NO_CAPABILITIES = "no-capabilities"  # an older core-provider: neither trusted nor a failure, counted separately
CD_UNTRUSTED = "untrusted"


def cond_status(obj, ctype):
    for c in (obj.get("status") or {}).get("conditions") or []:
        if c.get("type") == ctype:
            return c.get("status")
    return None


def classify_cd(cd):
    """-> (state, arms). `arms` lists EVERY failing arm: synced, source, unavailable-groups (state untrusted)."""
    ci = (cd.get("status") or {}).get("chartImages")
    if not isinstance(ci, dict):
        return CD_UNKNOWN, ["chartImages-absent"]
    caps = ci.get("capabilities")
    if not isinstance(caps, dict):
        return CD_NO_CAPABILITIES, ["capabilities-absent"]
    arms = []
    if cond_status(cd, "Synced") != "True":
        arms.append("synced")
    if caps.get("source") != "cluster":
        arms.append("source")
    if caps.get("unavailableGroups"):
        arms.append("unavailable-groups")
    return (CD_UNTRUSTED, arms) if arms else (CD_TRUSTED, [])


def cd_inventory(items):
    out = {"states": {}, "untrusted": [], "trustedRefs": {}, "cds": 0}
    for cd in items:
        if cd.get("kind") not in (None, "CompositionDefinition"):
            continue
        out["cds"] += 1
        name = "%s/%s" % ((cd.get("metadata") or {}).get("namespace"), (cd.get("metadata") or {}).get("name"))
        st, arms = classify_cd(cd)
        out["states"][st] = out["states"].get(st, 0) + 1
        if st == CD_UNTRUSTED:
            out["untrusted"].append({"cd": name, "arms": arms})
        if st == CD_TRUSTED:
            for im in cd["status"]["chartImages"].get("images") or []:
                if isinstance(im, dict) and isinstance(im.get("ref"), str):
                    out["trustedRefs"].setdefault(canon(im["ref"]), []).append(name)
    out["states"] = dict(sorted(out["states"].items()))
    out["untrusted"].sort(key=lambda x: x["cd"])
    return out


def do_cluster(args, runner=None):
    pins = read_pins(args.pins)
    lock = load_yaml(args.lock, "lock")
    if not isinstance(lock, dict) or not isinstance(lock.get("entries"), list) or not isinstance(lock.get("exclusions"), dict):
        raise Refuse("lock %s is not a runtime lock" % args.lock)
    errs = validate_lock(lock, None, pin_index(pins), read_core_provider_dep(args.chart_yaml))
    if errs:
        raise Refuse("the lock is not valid (run `check --lock`):\n  " + "\n  ".join(errs[:10]))
    ex_errs = []
    validate_exclusions(lock["exclusions"], ex_errs)
    if ex_errs:
        raise Refuse("the lock's exclusions are invalid: " + "; ".join(ex_errs[:5]))
    chart_lock = read_chart_lock(args.chart_lock)
    if args.snapshot:
        try:
            with open(args.snapshot) as f:
                snap = json.load(f)
        except (OSError, ValueError) as e:
            raise Refuse("cannot read snapshot %s: %s" % (args.snapshot, e))
        src = "snapshot file"
    else:
        snap = fetch_snapshot(args.context, runner)
        src = "live read (get only)"
    res = compare(snap, lock, chart_lock, pins, args.features_off or ())
    lines = ["cluster-mode source: %s" % src] + report(res, args.fail_on_unexplained)
    cds = None
    if getattr(args, "cds_snapshot", None):
        try:
            with open(args.cds_snapshot) as f:
                cds = json.load(f)
        except (OSError, ValueError) as e:
            raise Refuse("cannot read CD snapshot %s: %s" % (args.cds_snapshot, e))
    elif getattr(args, "with_cds", False):
        cds = fetch_cds(args.context, runner)
    if cds is not None:
        inv = cd_inventory(cds.get("items") or [])
        res["recordedInventory"] = inv
        lines.append("RECORDED INVENTORY (CompositionDefinition status.chartImages), informational, never changes the verdict: %d CD(s), %s"
                     % (inv["cds"], inv["states"] or "none"))
        for u in inv["untrusted"]:
            lines.append("  NOT usable as coverage evidence: %s (failing arm(s): %s)" % (u["cd"], ", ".join(u["arms"])))
        recorded_unlocked = [u["ref"] for u in res["unlocked"] if u["ref"] in inv["trustedRefs"]]
        lines.append("  unlocked refs that a TRUSTED CD records: %d%s" % (len(recorded_unlocked), (" (" + ", ".join(recorded_unlocked) + ")") if recorded_unlocked else ""))
        if inv["states"].get(CD_NO_CAPABILITIES):
            lines.append("  %d CD(s) carry no `capabilities` (older core-provider): not trusted, not a failure" % inv["states"][CD_NO_CAPABILITIES])
    failures = list(res["failures"])
    if args.fail_on_unexplained:
        failures += ["chart-locked-but-not-running (unexplained): %s" % x["ref"] for x in res["chartLockedNotRunning"]["unexplained"]]
    lines.append("RESULT: %s (%d failure(s))" % ("FAIL" if failures else "PASS", len(failures)))
    if args.json_out:
        with open(args.json_out, "w") as f:
            f.write(dump(res))
    return (1 if failures else 0), lines


# ---------------------------------------------------------------- self-test

CDC_RENDER = """\
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: installer-core-provider-cdc-deployment-e94f70416a
data:
  deployment.yaml: |
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: {{ .resource }}-{{ .apiVersion }}-controller
    spec:
      template:
        spec:
          containers:
            - name: {{ .resource }}-{{ .apiVersion }}-controller
              image: "ghcr.io/o/composition-dynamic-controller:2.0.1"
  pool-deployment.yaml: |
    apiVersion: apps/v1
    kind: Deployment
    spec:
      template:
        spec:
          containers:
            - name: pool
              image: "ghcr.io/o/composition-dynamic-controller:2.0.1"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: installer-core-provider-chart-inspector
spec:
  template:
    spec:
      containers:
      - name: chart-inspector
        image: "ghcr.io/o/chart-inspector:2.0.1"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: installer-core-provider
spec:
  template:
    spec:
      containers:
      - name: core-provider
        image: "ghcr.io/o/core-provider:2.0.1"
"""
META = {"chart": CORE_PROVIDER, "version": "2.0.1", "registry": "oci://example.invalid/charts"}


def self_test():
    fails, n = [], [0]

    def check(label, cond, detail=""):
        n[0] += 1
        print("  %s  %s%s" % ("ok  " if cond else "FAIL", label, (" -- " + str(detail)[:300]) if (detail and not cond) else ""))
        if not cond:
            fails.append(label)

    def refuses(fn, needle):
        try:
            fn()
        except Refuse as e:
            return needle in str(e), str(e)
        return False, "no Refuse raised"

    pins = [{"name": "p%03d" % i, "version": "1.0.%d" % i, "chart": "p%03d" % i, "feature": "f%d" % (i % 4)} for i in range(90)]
    pins[1]["feature"] = "gated"
    pins[2]["feature"] = "gated"
    pidx = pin_index(pins)
    gke = ["gke-metrics-agent", "kube-proxy", "netd", "calico/node", "cpvpa"] + ["gke-r%02d" % i for i in range(25)]
    declared = {
        "schema": 1,
        "entries": [{"ref": "ghcr.io/o/op-default:1.%d" % i, "category": "operator-spawned", "mechanism": "operator-builtin-default",
                     "coverage": "runtime-only", "via": "p000", "pins": [{"component": "p000", "version": "1.0.0"}],
                     "source": "the operator compiles this default in, in no chart", "observedOn": "2026-12-13"} for i in range(8)]
                   + [{"ref": "ghcr.io/o/covered-%d:2" % i, "category": "operator-spawned", "mechanism": "operator-env-image",
                       "coverage": "chart-sweep-covers", "via": "p001", "pins": [], "source": "the operator env var injects this into a pod",
                       "observedOn": "2026-12-13"} for i in range(3)]
                   + [{"ref": "ghcr.io/o/tenant-%d:3" % i, "category": "tenant-runtime", "mechanism": "distribution-builtin-default",
                       "coverage": "runtime-only", "pins": [], "source": "the vcluster distribution default for tenants",
                       "observedOn": "2026-12-13"} for i in range(2)],
        "exclusions": {"gkeSystem": {"reason": "images GKE installs itself into system namespaces",
                                     "registryHostSuffix": "-artifactregistry.gcr.io", "repositoryPathPrefix": "gke-release/gke-release/",
                                     "repositories": gke},
                       "tenantSyncedPods": {"reason": "pods the vcluster syncer copies into the host", "markerKey": TENANT_MARKER}},
    }

    def errs_of(doc, p=pidx):
        return validate_declared(doc, p)

    def mut(fn):
        d = copy.deepcopy(declared)
        fn(d)
        return d

    # ---- declared file: structure
    e, st = errs_of(declared)
    check("a well-formed declared file validates clean", not e and not st, e)
    e, _ = errs_of(mut(lambda d: d["entries"].append(dict(d["entries"][0]))))
    check("FALSIFIER duplicate ref: the same reference twice is refused", any("duplicates" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(ref="ghcr.io/o/op:latest")))
    check("FALSIFIER latest: tag `latest` is not a version", any("latest" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(ref="ghcr.io/o/op")))
    check("FALSIFIER tagless: a reference with no tag and no digest is refused", any("no tag" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(mechanism="made-up")))
    check("FALSIFIER mechanism: an unknown mechanism is refused", any("mechanism" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(mechanism="controller-flag")))
    check("FALSIFIER category/mechanism: a mechanism foreign to the category is refused", any("not valid for category" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][8].pop("via")))
    check("FALSIFIER covers-without-via: chart-sweep-covers with no `via` is refused", any("needs `via`" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(via="no-such-component")))
    check("FALSIFIER via: `via` naming no pinned component is refused", any("via 'no-such-component'" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(coverage="maybe")))
    check("FALSIFIER coverage: a coverage state outside the two is refused", any("coverage" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(bogus=1)))
    check("an unknown key on an entry is refused", any("unknown key" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(observedOn="yesterday")))
    check("a malformed observedOn is refused", any("observedOn" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(pins=[{"component": "ghost", "version": "1"}])))
    check("pins naming a component absent from the pins file is refused", any("'ghost'" in x for x in e), e)
    e, st = errs_of(mut(lambda d: d["entries"][0].update(pins=[{"component": "p000", "version": "0.9.9"}])))
    check("a moved pin makes the entry STALE (reported, separate from errors)", not e and len(st) == 1 and "p000" in st[0], (e, st))
    e, _ = errs_of(mut(lambda d: d.update(entries=d["entries"][:3])))
    check("FLOOR: a truncated entries list is refused, not passed", any("floor" in x for x in e), e)
    # ---- declared file: exclusions
    e, _ = errs_of(mut(lambda d: d["exclusions"]["gkeSystem"]["repositories"].append("gke-*")))
    check("FALSIFIER glob: a wildcard in the GKE exclusion list is refused", any("wildcard" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["exclusions"]["gkeSystem"]["repositories"].append("krateo-platformops/core-provider")))
    check("FALSIFIER krateo: a Krateo repository cannot be excluded as GKE system", any("names Krateo" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["exclusions"]["gkeSystem"].update(repositories=gke[:5])))
    check("FLOOR: a truncated GKE exclusion list is refused", any("floor" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["exclusions"]["gkeSystem"].update(registryHostSuffix=".gcr.io*")))
    check("a non-literal host suffix is refused", any("registryHostSuffix" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["entries"][0].update(ref="us-east1-artifactregistry.gcr.io/gke-release/gke-release/netd:v1")))
    check("FALSIFIER overlap: a locked image that the GKE exclusion would swallow is refused", any("swallowed" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["exclusions"]["tenantSyncedPods"].update(markerKey="vcluster*")))
    check("a wildcard marker key is refused", any("markerKey" in x for x in e), e)
    e, _ = errs_of(mut(lambda d: d["exclusions"].pop("tenantSyncedPods")))
    check("a missing exclusion section is refused", any("exactly gkeSystem" in x for x in e), e)

    # ---- GKE exclusion matching
    g = declared["exclusions"]["gkeSystem"]
    P = "us-east1-artifactregistry.gcr.io/gke-release/gke-release/"
    check("GKE exclusion matches host suffix + prefix + exact repo", gke_excludes(P + "kube-proxy:v1@sha256:ab", g))
    check("FALSIFIER: an unlisted repository on the GKE host is NOT excluded", not gke_excludes(P + "krateo-thing:v1", g))
    check("FALSIFIER: a listed repo name on a different host is NOT excluded", not gke_excludes("ghcr.io/gke-release/gke-release/kube-proxy:v1", g))
    check("FALSIFIER: a listed repo name outside the path prefix is NOT excluded",
          not gke_excludes("us-east1-artifactregistry.gcr.io/other/kube-proxy:v1", g))
    check("FALSIFIER: a host that ends with the suffix but whose prefix is not a region is NOT excluded",
          not gke_excludes("evil-artifactregistry.gcr.io/gke-release/gke-release/kube-proxy:v1", g))
    check("canon folds Docker Hub spellings and keeps tag and digest",
          canon("docker.io/library/postgres:16") == "postgres:16" == canon("postgres:16") and canon("a/b:1@sha256:x") == "a/b:1@sha256:x")

    # ---- control-plane derivation
    cp = derive_control_plane(CDC_RENDER, META)
    check("control plane: core-provider, chart-inspector AND the cdc template image are derived",
          [e["ref"] for e in cp] == ["ghcr.io/o/chart-inspector:2.0.1", "ghcr.io/o/composition-dynamic-controller:2.0.1", "ghcr.io/o/core-provider:2.0.1"], cp)
    cdc = [e for e in cp if "composition-dynamic" in e["ref"]][0]
    check("the cdc entry carries the template mechanism and BOTH keys it came from",
          cdc["mechanism"] == "core-provider-cdc-template" and "key deployment.yaml" in cdc["source"] and "key pool-deployment.yaml" in cdc["source"], cdc)
    check("the pod-spec entries carry the pod-spec mechanism",
          {e["mechanism"] for e in cp if "composition" not in e["ref"]} == {"core-provider-pod-spec"})
    check("FALSIFIER: a render with no cdc ConfigMap is refused, not read as 2 images",
          refuses(lambda: derive_control_plane(CDC_RENDER.split("---")[2] + "---" + CDC_RENDER.split("---")[3], META), "cdc-deployment ConfigMaps")[0])
    check("FALSIFIER: a cdc ConfigMap missing pool-deployment.yaml is refused",
          refuses(lambda: derive_control_plane(CDC_RENDER.replace("pool-deployment.yaml", "pool-other.yaml"), META), "pool-deployment.yaml")[0])
    check("FALSIFIER: an image in the render that no mechanism claims is refused",
          refuses(lambda: derive_control_plane(CDC_RENDER + "---\napiVersion: batch/v1\nkind: Job\nspec:\n  template:\n    spec:\n      containers:\n      - name: x\n        image: ghcr.io/o/surprise:9\n", META), "surprise")[0])
    check("FALSIFIER: a cdc key whose image line is an unresolved placeholder is refused",
          refuses(lambda: derive_control_plane(CDC_RENDER.replace('image: "ghcr.io/o/composition-dynamic-controller:2.0.1"', 'image: "{{ .image }}"', 1), META), "expected exactly 1")[0])
    check("FALSIFIER: two different cdc images in the two keys are both locked, not collapsed",
          len(derive_control_plane(CDC_RENDER.replace("composition-dynamic-controller:2.0.1", "composition-dynamic-controller:2.0.9", 1), META)) == 4)
    lock = build_lock(declared, cp, META)
    check("the lock holds derived AND declared entries, sorted, each with a category and mechanism",
          len(lock["entries"]) == 16 and [canon(e["ref"]) for e in lock["entries"]] == sorted(canon(e["ref"]) for e in lock["entries"])
          and all(e["category"] and e["mechanism"] for e in lock["entries"]))
    check("a declared entry duplicating a derived one is refused",
          refuses(lambda: build_lock(mut(lambda d: d["entries"][0].update(ref="ghcr.io/o/core-provider:2.0.1")), cp, META), "both")[0])
    check("DETERMINISM: two builds from the same inputs are byte-identical (no clock, no cache involved)",
          dump(build_lock(declared, cp, META)) == dump(build_lock(copy.deepcopy(declared), derive_control_plane(CDC_RENDER, META), dict(META))))
    check("DETERMINISM: declared-entry order does not change the lock",
          dump(lock) == dump(build_lock(mut(lambda d: d["entries"].reverse()), cp, META)))

    # ---- lock validation + chart-lock cross-check
    dep = dict(META)
    check("a freshly built lock validates", not validate_lock(lock, declared, pidx, dep), validate_lock(lock, declared, pidx, dep))
    check("FALSIFIER stale lock: Chart.yaml core-provider moved past the lock's version",
          any("STALE" in x for x in validate_lock(lock, declared, pidx, dict(dep, version="2.0.2"))))
    check("FALSIFIER stale lock: the declared file gained an entry the lock lacks",
          any("differ" in x for x in validate_lock(lock, mut(lambda d: d["entries"].append(dict(d["entries"][0], ref="ghcr.io/o/new:1"))), pidx, dep)))
    nolock = copy.deepcopy(lock)
    nolock["entries"] = [e for e in nolock["entries"] if "chart-inspector" not in e["ref"]]
    check("FALSIFIER: a lock missing a control-plane image is refused",
          any("chart-inspector" in x for x in validate_lock(nolock, None, pidx, dep)))
    unsorted_ = copy.deepcopy(lock)
    unsorted_["entries"].reverse()
    check("an unsorted lock is refused (canonical form)", any("not sorted" in x for x in validate_lock(unsorted_, None, pidx, dep)))
    chart_lock = {"ghcr.io/o/covered-%d:2" % i: ["p001"] for i in range(3)}
    ents = lock["entries"]
    e, w = cross_check_chart_lock(ents, chart_lock)
    check("cross-check: every chart-sweep-covers claim present in the chart lock under `via` passes", not e and not w, (e, w))
    e, _ = cross_check_chart_lock(ents, {k: v for k, v in chart_lock.items() if k != "ghcr.io/o/covered-1:2"})
    check("FALSIFIER: a covers claim the chart lock no longer holds is an ERROR", len(e) == 1 and "covered-1" in e[0], e)
    e, _ = cross_check_chart_lock(ents, dict(chart_lock, **{"ghcr.io/o/covered-1:2": ["other"]}))
    check("FALSIFIER: a covers claim held under a DIFFERENT component than `via` is an ERROR", len(e) == 1, e)
    e, w = cross_check_chart_lock(ents, dict(chart_lock, **{"ghcr.io/o/op-default:1.0": ["p000"]}))
    check("a runtime-only entry the chart lock turns out to hold is a WARNING (mislabel), not an error", not e and len(w) == 1, (e, w))

    # ---- cluster mode
    def pod(name, images, ns="krateo-system", owner=("ReplicaSet", "rs1"), labels=None, extra=None):
        spec = {"containers": [{"name": "c%d" % i, "image": im} for i, im in enumerate(images)]}
        spec.update(extra or {})
        md = {"name": name, "namespace": ns, "labels": labels or {}}
        if owner:
            md["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "controller": True}]
        return {"kind": "Pod", "metadata": md, "spec": spec}

    def rs(name, n=1, ns="krateo-system"):
        return {"kind": "ReplicaSet", "metadata": {"name": name, "namespace": ns},
                "spec": {"template": {"spec": {"containers": [{"name": "c%d" % i, "image": "x"} for i in range(n)]}}}}

    locked = sorted({e["ref"] for e in lock["entries"]})
    chart_refs = {"ghcr.io/o/chart-%d:1" % i: ["p%03d" % (3 + i)] for i in range(60)}
    chart_refs.update(chart_lock)
    chart_refs["ghcr.io/o/gated-img:1"] = ["p001", "p002"]

    def clean_snapshot():
        its = []
        for i, r in enumerate(list(chart_refs)[:40] + locked):
            its.append(pod("pod-%d" % i, [r], owner=("ReplicaSet", "rs%d" % i)))
            its.append(rs("rs%d" % i))
        for i in range(60):
            its.append(pod("gke-%d" % i, [P + "kube-proxy:v1.36@sha256:aa"], ns="kube-system", owner=("DaemonSet", "ds")))
        its.append({"kind": "DaemonSet", "metadata": {"name": "ds", "namespace": "kube-system"},
                    "spec": {"template": {"spec": {"containers": [{"name": "c0", "image": "x"}]}}}})
        return {"items": its}

    fl = dict(MIN_PODS=20, MIN_TEMPLATED=5, MIN_OBSERVED_REFS=10, MIN_LOCK_ENTRIES=5)

    def run_c(snap, off=(), fl_=None):
        return compare(snap, lock, chart_refs, pins, off, fl_ or fl)

    res = run_c(clean_snapshot())
    check("CONTROL (clean): a cluster whose every image is locked or on the GKE list PASSES", not res["failures"], res["failures"][:3])
    check("the clean control really exercised the GKE exclusion and every direction",
          res["excluded"]["gkeSystem"]["pods"] == 60 and not res["unlocked"] and not res["injected"], res["excluded"]["gkeSystem"])
    s = clean_snapshot()
    s["items"].append(pod("planted", ["ghcr.io/example/planted:1"], owner=("ReplicaSet", "rs0")))
    s["items"].append(rs("rs0"))
    res = run_c(s)
    check("CONTROL (planted unlocked): one unlocked image FAILS and is named",
          any("running-but-unlocked: ghcr.io/example/planted:1" in f for f in res["failures"]), res["failures"][:3])
    s = clean_snapshot()
    s["items"].append(pod("planted-gke", [P + "krateo-sidecar:v1"], ns="kube-system", owner=("DaemonSet", "ds")))
    check("FALSIFIER: an unlisted repo on the GKE host is NOT swallowed by the GKE exclusion",
          any("krateo-sidecar" in f for f in run_c(s)["failures"]))
    s = clean_snapshot()
    s["items"].append(pod("planted-ephemeral", [locked[0]], owner=("ReplicaSet", "rs0"), extra={"ephemeralContainers": [{"name": "dbg", "image": "ghcr.io/example/dbg:1"}]}))
    res = run_c(s)
    check("an ephemeral container's image is walked (unlocked) AND reported as injected",
          "ghcr.io/example/dbg:1" in [u["ref"] for u in res["unlocked"]] and any(j["why"] == "ephemeral container" for j in res["injected"]), res["failures"][:4])
    s = clean_snapshot()
    s["items"].append(pod("planted-vol", [locked[0]], owner=("ReplicaSet", "rs0"), extra={"volumes": [{"name": "v", "image": {"reference": "ghcr.io/example/vol:7"}}]}))
    check("an image VOLUME's reference is walked", "ghcr.io/example/vol:7" in [u["ref"] for u in run_c(s)["unlocked"]])
    s = clean_snapshot()
    s["items"].append(pod("planted-init", [locked[0]], owner=("ReplicaSet", "rs0"), extra={"initContainers": [{"name": "i", "image": "ghcr.io/example/init:3"}]}))
    check("an initContainer's image is walked", "ghcr.io/example/init:3" in [u["ref"] for u in run_c(s)["unlocked"]])
    s = clean_snapshot()
    s["items"].append({"kind": "CronJob", "metadata": {"name": "cj", "namespace": "krateo-system"},
                       "spec": {"jobTemplate": {"spec": {"template": {"spec": {"containers": [{"name": "c", "image": "ghcr.io/example/cron:5"}]}}}}}})
    res = run_c(s)
    check("FALSIFIER: a CronJob template's image (no pod exists between runs) is found via the extra hop",
          "ghcr.io/example/cron:5" in [u["ref"] for u in res["unlocked"]] and "CronJob/krateo-system/cj" in res["unlocked"][0]["pods"], res["failures"][:3])
    s = clean_snapshot()
    s["items"].append(pod("sidecar-pod", [locked[0], locked[1]], owner=("ReplicaSet", "rs0")))
    s["items"].append(rs("rs0", n=1))
    res = run_c(s)
    check("FALSIFIER injected: a container the owner template lacks, using an image that IS locked, still FAILS",
          any(f.startswith("injected container: krateo-system/sidecar-pod") for f in res["failures"]) and not res["unlocked"], res["failures"][:3])
    lk2 = copy.deepcopy(lock)
    for e in lk2["entries"]:
        if e["ref"] == locked[1]:
            e.update(category="admission-injected", mechanism="admission-injection")
    res = compare(s, lk2, chart_refs, pins, (), fl)
    check("an injected container whose image is a declared admission-injected entry PASSES that arm",
          not any(f.startswith("injected container") for f in res["failures"]), res["failures"][:3])
    s = clean_snapshot()
    s["items"].append(pod("tenant-pod", ["ghcr.io/example/tenant-workload:1"], ns="tenant-a", owner=("Service", "svc"), labels={TENANT_MARKER: "acme"}))
    res = run_c(s)
    check("a tenant-synced pod's UNLOCKED image is excluded from the verdict but LISTED with the exclusion",
          not res["failures"] and res["excluded"]["tenantSyncedPods"]["unlockedRefs"] == ["ghcr.io/example/tenant-workload:1"], res["failures"][:3])
    s2 = clean_snapshot()
    victim = locked[4]
    s2["items"] = [i for i in s2["items"] if not (i["kind"] == "Pod" and victim in [c["image"] for c in i["spec"]["containers"]])]
    res = run_c(s2)
    check("FALSIFIER locked-not-running: a RUNTIME-lock entry no pod runs FAILS and is named",
          ("runtime-locked-but-not-running: %s" % canon(victim)) in res["failures"], res["failures"][:3])
    s3 = clean_snapshot()
    s3["items"] = [i for i in s3["items"] if not (i["kind"] == "Pod" and "gated-img" in i["spec"]["containers"][0]["image"])]
    res = run_c(s3)
    check("a chart-locked image not running is UNEXPLAINED by default, reported, and does not fail",
          any(x["ref"] == "ghcr.io/o/gated-img:1" for x in res["chartLockedNotRunning"]["unexplained"]) and not res["failures"])
    res = run_c(s3, ("gated",))
    check("naming the feature in --features-off moves exactly that image to EXCUSED (every source component gated)",
          [x["ref"] for x in res["chartLockedNotRunning"]["excused"]] == ["ghcr.io/o/gated-img:1"], res["chartLockedNotRunning"])
    chart_refs["ghcr.io/o/half-gated:1"] = ["p001", "p003"]
    res = run_c(s3, ("gated",))
    check("FALSIFIER: an image sourced by one gated and one UNgated component is NOT excused",
          any(x["ref"] == "ghcr.io/o/half-gated:1" for x in res["chartLockedNotRunning"]["unexplained"]))
    del chart_refs["ghcr.io/o/half-gated:1"]
    check("FALSIFIER: --features-off naming no feature in the pins is refused",
          refuses(lambda: run_c(clean_snapshot(), ("no-such-feature",)), "no-such-feature")[0])
    check("FLOOR: a snapshot with too few pods is REFUSED, never passed",
          refuses(lambda: run_c({"items": clean_snapshot()["items"][:16]}), "pods, floor")[0])
    check("FLOOR: a snapshot with pods but no templated workloads is REFUSED (injection detection would be blind)",
          refuses(lambda: run_c({"items": [i for i in clean_snapshot()["items"] if i["kind"] == "Pod"]}), "templated")[0])
    check("FLOOR: a lock with no control-plane entry is REFUSED",
          refuses(lambda: compare(clean_snapshot(), dict(lock, entries=[e for e in lock["entries"] if e["category"] != "control-plane"]), chart_refs, pins, (), fl), "control-plane")[0])
    check("FLOOR: a snapshot that is not a list is refused", refuses(lambda: run_c({"nope": 1}), "no items")[0])

    # ---- recorded inventory: the three-part predicate, one falsifier per arm
    def mkcd(name, synced="True", caps="ok", images=("ghcr.io/o/chart-0:1",)):
        ci = {"images": [{"ref": r} for r in images], "renderedWith": "defaults"}
        if caps == "ok":
            ci["capabilities"] = {"source": "cluster", "kubeVersion": "v1.36.0"}
        elif caps == "default":
            ci["capabilities"] = {"source": "default", "kubeVersion": "v1.36.0"}
        elif caps == "unavailable":
            ci["capabilities"] = {"source": "cluster", "kubeVersion": "v1.36.0", "unavailableGroups": ["x.example/v1"]}
        st = {"conditions": [{"type": "Synced", "status": synced}]}
        if caps != "absentci":
            st["chartImages"] = ci
        return {"kind": "CompositionDefinition", "metadata": {"namespace": "ns", "name": name}, "status": st}

    check("CD arm: synced+cluster+no unavailableGroups is TRUSTED", classify_cd(mkcd("a")) == (CD_TRUSTED, []))
    check("FALSIFIER arm SYNCED: well-formed chartImages but Synced=False is NOT covered, rejected by `synced` ALONE",
          classify_cd(mkcd("a", synced="False")) == (CD_UNTRUSTED, ["synced"]), classify_cd(mkcd("a", synced="False")))
    check("FALSIFIER arm SOURCE: capabilities.source `default` is NOT covered, rejected by `source` ALONE",
          classify_cd(mkcd("a", caps="default")) == (CD_UNTRUSTED, ["source"]), classify_cd(mkcd("a", caps="default")))
    check("FALSIFIER arm UNAVAILABLE: a non-empty unavailableGroups is NOT covered, rejected by `unavailable-groups` ALONE",
          classify_cd(mkcd("a", caps="unavailable")) == (CD_UNTRUSTED, ["unavailable-groups"]), classify_cd(mkcd("a", caps="unavailable")))
    check("a record failing two arms names BOTH (arms are evaluated independently, not first-wins)",
          classify_cd(mkcd("a", synced="False", caps="unavailable")) == (CD_UNTRUSTED, ["synced", "unavailable-groups"]))
    check("FALSIFIER: an ABSENT chartImages is `unknown`, never `trusted` and never read as zero images",
          classify_cd(mkcd("a", caps="absentci")) == (CD_UNKNOWN, ["chartImages-absent"]))
    check("an older core-provider (no capabilities) is its own state: not trusted, not untrusted-by-failure",
          classify_cd(mkcd("a", caps="none")) == (CD_NO_CAPABILITIES, ["capabilities-absent"]))
    check("a missing Synced condition is NOT Synced=True (rejected by `synced`)",
          classify_cd(dict(mkcd("a"), status={"chartImages": {"images": [], "capabilities": {"source": "cluster"}}})) == (CD_UNTRUSTED, ["synced"]))
    inv = cd_inventory([mkcd("t", images=("ghcr.io/o/only-trusted:1",)), mkcd("s", synced="False", images=("ghcr.io/o/only-stale:1",)),
                        mkcd("n", caps="none", images=("ghcr.io/o/only-legacy:1",)), mkcd("u", caps="absentci")])
    check("FALSIFIER: refs recorded ONLY by an untrusted, legacy or unknown CD never enter the trusted set",
          list(inv["trustedRefs"]) == ["ghcr.io/o/only-trusted:1"] and inv["states"] == {CD_NO_CAPABILITIES: 1, CD_TRUSTED: 1, CD_UNTRUSTED: 1, CD_UNKNOWN: 1}, inv)
    seen2 = {}
    fetch_cds("ctx-y", runner=lambda argv, **k: (seen2.update(argv=argv) or type("P", (), {"returncode": 0, "stdout": "{\"items\": []}", "stderr": ""})()))
    check("READ-ONLY: the CD read is a `get` too", seen2["argv"][3] == "get")

    # ---- read-only guarantee
    seen = {}
    fetch_snapshot("ctx-x", runner=lambda argv, **k: (seen.update(argv=argv) or type("P", (), {"returncode": 0, "stdout": "{\"items\": []}", "stderr": ""})()))
    check("READ-ONLY: the only kubectl verb ever built is `get`, with -A and an explicit --context",
          seen["argv"][:4] == ["kubectl", "--context", "ctx-x", "get"] and not {"apply", "delete", "patch", "create", "replace", "edit", "exec", "port-forward"} & set(seen["argv"]), seen)
    check("a failing kubectl is a Refuse, not an empty cluster",
          refuses(lambda: fetch_snapshot("c", runner=lambda argv, **k: type("P", (), {"returncode": 1, "stdout": "", "stderr": "nope"})()), "kubectl get failed")[0])

    # ---- run()-level: a temp tree through the real command entry points
    with tempfile.TemporaryDirectory() as d:
        def w(name, obj):
            p = os.path.join(d, name)
            with open(p, "w") as f:
                yaml.safe_dump(obj, f) if not name.endswith(".json") else f.write(dump(obj))
            return p
        pp = w("pins.yaml", {"components": pins})
        cy = w("Chart.yaml", {"dependencies": [{"name": CORE_PROVIDER, "version": "2.0.1", "repository": "oci://example.invalid/charts"}]})
        dp = w("declared.yaml", declared)
        lp = w("lock.json", lock)
        by_comp = {}
        for r, comps in chart_refs.items():
            by_comp.setdefault(comps[0], []).append(r)
        clp = w("chart-lock.json", {"components": {n: {"status": "rendered", "images": rs_, "otherImageRefs": [], "embeddedImageRefs": []}
                                                    for n, rs_ in by_comp.items()}})
        with contextlib.redirect_stdout(io.StringIO()):
            rc, _ = check_offline(pp, cy, dp)
        check("run() OFFLINE clean tree: exit 0", rc == 0, rc)
        with contextlib.redirect_stdout(io.StringIO()):
            rc, _ = check_offline(pp, cy, dp, lp)
        check("run() OFFLINE clean tree with the lock: exit 0", rc == 0, rc)
        bad = copy.deepcopy(declared)
        bad["entries"][0]["ref"] = "ghcr.io/o/op:latest"
        bp = w("declared-bad.yaml", bad)
        rc, out = check_offline(pp, cy, bp)
        check("CONTROL (planted, OFFLINE): a planted `latest` entry exits 1 and names it",
              rc == 1 and any("latest" in x for x in out), out[-3:])
        stale = copy.deepcopy(declared)
        stale["entries"][0]["pins"] = [{"component": "p000", "version": "0.0.1"}]
        sp_ = w("declared-stale.yaml", stale)
        rc1, _ = check_offline(pp, cy, sp_)
        rc2, o2 = check_offline(pp, cy, sp_, strict=True)
        check("a moved pin is a warning by default (exit 0) and an error under --strict (exit 1)", rc1 == 0 and rc2 == 1 and any("STALE" in x for x in o2))
        rc, out = check_offline(pp, w("Chart2.yaml", {"dependencies": [{"name": CORE_PROVIDER, "version": "2.0.9", "repository": "oci://example.invalid/charts"}]}), dp, lp)
        check("run() OFFLINE: a lock older than Chart.yaml's core-provider exits 1 as STALE", rc == 1 and any("STALE" in x for x in out), out[-3:])
        check("OFFLINE with no lock and no chart lock SAYS what it did not check",
              any("NOT CHECKED: lock" in x for x in check_offline(pp, cy, dp)[1]) and any("NOT CHECKED: `chart-sweep-covers`" in x for x in check_offline(pp, cy, dp)[1]))
        try:
            check_offline(w("tinypins.yaml", {"components": pins[:5]}), cy, dp)
            check("FLOOR: a pins file with 5 components is refused", False, "no Refuse")
        except Refuse as e:
            check("FLOOR: a pins file with 5 components is refused", "floor" in str(e))
        snap = w("snap.json", clean_snapshot())
        ns = argparse.Namespace(pins=pp, chart_yaml=cy, lock=lp, chart_lock=clp, snapshot=snap, context=None, features_off=[], fail_on_unexplained=False, json_out=None)
        try:
            import unittest.mock as _m
            with _m.patch.dict(globals(), {"MIN_PODS": 20, "MIN_TEMPLATED": 5, "MIN_OBSERVED_REFS": 10, "MIN_CHART_LOCK_REFS": 5}):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc, lines = do_cluster(ns)
                check("run() CLUSTER clean snapshot through the real entry point: exit 0", rc == 0, lines[-4:])
                ps = clean_snapshot()
                ps["items"].append(pod("planted", ["ghcr.io/example/planted:1"], owner=("ReplicaSet", "rs0")))
                ns2 = argparse.Namespace(**dict(vars(ns), snapshot=w("snap2.json", ps)))
                rc, lines = do_cluster(ns2)
                check("CONTROL (planted, CLUSTER, run() level): the planted image makes the real entry point exit 1",
                      rc == 1 and any("planted:1" in x for x in lines), lines[-4:])
                cp_ = w("cds.json", {"items": [mkcd("s", synced="False")]})
                ns3 = argparse.Namespace(**dict(vars(ns), cds_snapshot=cp_, snapshot=w("snap3.json", clean_snapshot())))
                rc3, l3 = do_cluster(ns3)
                check("run() level: a stale CD is REPORTED with its arm, and does NOT change the verdict (exit stays 0)",
                      rc3 == 0 and any("failing arm(s): synced" in x for x in l3), l3[-4:])
                ns4 = argparse.Namespace(**dict(vars(ns), cds_snapshot=None, with_cds=False, snapshot=w("snap4.json", clean_snapshot())))
                rc4, l4 = do_cluster(ns4)
                check("the CD read being ABSENT neither fails the gate nor adds a coverage claim (no RECORDED INVENTORY line)",
                      rc4 == 0 and not any("RECORDED INVENTORY" in x for x in l4))
        except Refuse as e:
            check("run() CLUSTER entry point ran", False, e)

    print("self-test: %d case(s), %d failure(s)" % (n[0], len(fails)))
    return 1 if fails else 0


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--pins", default=PINS)
    common.add_argument("--chart-yaml", default=CHART_YAML)
    b = sub.add_parser("build", parents=[common])
    b.add_argument("--out")
    b.add_argument("--cache", help="directory holding the pulled core-provider chart (reused if present)")
    b.add_argument("--chart-dir", help="an already-pulled core-provider chart directory (no network)")
    b.add_argument("--declared", default=DECLARED)
    b.add_argument("--values", default=VALUES_YAML)
    c = sub.add_parser("check", parents=[common])
    c.add_argument("--declared", default=DECLARED)
    c.add_argument("--lock")
    c.add_argument("--chart-lock")
    c.add_argument("--strict", action="store_true", help="a moved pin fails instead of warning")
    k = sub.add_parser("cluster", parents=[common])
    k.add_argument("--lock", required=True)
    k.add_argument("--chart-lock", required=True)
    g = k.add_mutually_exclusive_group(required=True)
    g.add_argument("--context", help="kube context; there is deliberately no default")
    g.add_argument("--snapshot", help="a saved `kubectl get ... -A -o json` instead of a live read")
    k.add_argument("--features-off", action="append", default=[], metavar="FEATURE")
    k.add_argument("--fail-on-unexplained", action="store_true")
    k.add_argument("--with-cds", action="store_true", help="also read CompositionDefinitions (live) and report how many recorded inventories are usable")
    k.add_argument("--cds-snapshot", help="a saved `kubectl get compositiondefinitions -A -o json`")
    k.add_argument("--json-out")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not a.cmd:
        ap.print_usage(sys.stderr)
        return 2
    try:
        if a.cmd == "build":
            lock = do_build(a.declared, a.pins, a.chart_yaml, a.values, a.cache, a.chart_dir)
            text = dump(lock)
            if a.out:
                with open(a.out, "w") as f:
                    f.write(text)
            else:
                sys.stdout.write(text)
            n_d = sum(1 for e in lock["entries"] if e["derived"])
            print("lock: %d entries (%d derived control-plane, %d declared), core-provider %s"
                  % (len(lock["entries"]), n_d, len(lock["entries"]) - n_d, lock["controlPlane"]["version"]), file=sys.stderr)
            return 0
        if a.cmd == "check":
            rc, lines = check_offline(a.pins, a.chart_yaml, a.declared, a.lock, a.chart_lock, a.strict)
        else:
            rc, lines = do_cluster(a)
        print("\n".join(lines))
        return rc
    except Refuse as e:
        print("REFUSED (exit 2): %s" % e, file=sys.stderr)
        return 2
    except Exception:
        import traceback
        traceback.print_exc()
        return 4


if __name__ == "__main__":
    sys.exit(main())
