#!/usr/bin/env python3
"""Render-path image sweep: every container image the PINNED charts actually produce.

WHY. check-private-image-wiring.py reads image repositories out of values.yaml and says so in its
own header: "an image built inside a template from a non-values source is not seen". The live
ChartImagesRecorded condition has the same blind spot. This script closes it by RENDERING each chart
(`helm template`) and reading the images out of the rendered manifests.

WHAT IT DOES, for every component in chart/files/component-pins.min.yaml:
  1. `helm pull --untar` the pinned chart from the registry named by the pin's `repo` key (the repo key
     is the registry authority; the default registry is used only when the key is absent);
  2. builds ONE generous --api-versions list (see API VERSIONS) and renders `helm template`;
  3. extracts images from the RENDERED output, three ways:
       images        every `image:` field in a parsed manifest (containers, initContainers, sidecars,
                     ephemeralContainers, CRs that embed a pod template, `image: {repository, tag}` dicts)
       otherImageRefs  fields named `*Image` and env vars named `*IMAGE*` whose value looks like a ref
       embeddedImageRefs  `image:` lines found in the RAW text but NOT in a parsed manifest field, i.e.
                     YAML carried inside a ConfigMap/Secret string or a template-composed block
  4. compares the render against the values-declared images (check-private-image-wiring.extract_images,
     imported, not rewritten) and reports render-only and values-only images per component;
  5. writes a deterministic lock.

OUTPUT FORMAT. JSON, keys sorted, 2-space indent, trailing newline: stdlib only, canonical by
construction (sort_keys), byte-stable across runs and Python versions, and diff-friendly. YAML dumpers
vary in quoting and line folding between PyYAML versions.

STATUS PER COMPONENT. `rendered` (images may legitimately be [] for CRD-only/config charts),
`render-failed` (carries the helm error), `pull-failed` (carries the helm error). A failure is never
folded into "zero images": the lock records it, the report names it, and the exit code is 3.

API VERSIONS. `helm template` has no cluster, so .Capabilities.APIVersions.Has is vacuous: a chart that
gates on a kind refuses to render or silently omits resources. Grepping templates for `APIVersions.Has`
undercounts (charts gate through helpers), so the list is the UNION of: every `group/version` and
`group/version/Kind` mentioned anywhere in any pulled chart (templates, crds, values, helpers), every
apiVersion+kind pair in a manifest, and for each pin `requiresApiGroups` group the versions seen for
it, else v1, v1alpha1, v1beta1. A superset is the safe direction: it can only turn gated resources ON.
It is passed as repeated flags built as an ARRAY, never a word-split string.

EXIT CODES. 0 every component pulled and rendered; 2 inputs unreadable / duplicate component name;
3 at least one pull or render failed (the lock is still written, failures included); 4 internal error.

    python3 .github/scripts/build-image-lock.py --out lock.json [--cache DIR] [--jobs N]
    python3 .github/scripts/build-image-lock.py --self-test
"""
import argparse
import concurrent.futures
import glob
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("PyYAML is required by build-image-lock.py", file=sys.stderr)
    sys.exit(4)

HERE = os.path.dirname(os.path.abspath(__file__))
PINS = "chart/files/component-pins.min.yaml"
KUBE_VERSION = "1.40.0"  # generous: oasgen-provider requires kubeVersion >=1.36
RENDER_VALUES = os.path.join(HERE, "image-lock-render-values.yaml")

import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("chart_price_sets", os.path.join(HERE, "chart_price_sets.py"))
_price_sets = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_price_sets)

NAMESPACE = "krateo-system"


class Refuse(Exception):
    """Exit 2."""


def load_wiring():
    """Import check-private-image-wiring.py (hyphenated name) to reuse read_pins/extract_images/norm_image."""
    spec = importlib.util.spec_from_file_location("wiring", os.path.join(HERE, "check-private-image-wiring.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


W = load_wiring()


# ---------------------------------------------------------------- pins

def read_pins(path):
    try:
        pins = W.read_pins(path)
    except W.Refuse as e:
        raise Refuse(str(e))
    seen = set()
    for c in pins:
        if c["name"] in seen:
            raise Refuse("duplicate component name %r in %s" % (c["name"], path))
        seen.add(c["name"])
    return pins


def chart_key(c):
    return ((c.get("repo") or W.DEFAULT_REPO).rstrip("/"), c["chart"], c["version"])


# ---------------------------------------------------------------- api versions

GV = re.compile(r"(?<![\w./-])([a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)+)/(v\d+(?:alpha\d+|beta\d+)?)(?:/([A-Z]\w+))?(?![\w-])")
GV_CORE = re.compile(r"""["'](v1|apps/v1|batch/v1|networking\.k8s\.io/v1|rbac\.authorization\.k8s\.io/v1|policy/v1)(?:/([A-Z]\w+))?["']""")
APIKIND = re.compile(r"apiVersion:\s*[\"']?([\w./-]+/v\d+\w*)[\"']?\s*\n\s*kind:\s*[\"']?(\w+)")


def scan_text_for_apis(text, gv, kinds):
    for m in GV.finditer(text):
        gv.add("%s/%s" % (m.group(1), m.group(2)))
        if m.group(3):
            kinds.add("%s/%s/%s" % (m.group(1), m.group(2), m.group(3)))
    for m in APIKIND.finditer(text):
        if "/" in m.group(1) and "{{" not in m.group(1):
            gv.add(m.group(1))
            kinds.add("%s/%s" % (m.group(1), m.group(2)))


def build_api_versions(chart_dirs, pins):
    gv, kinds = set(), set()
    for d in chart_dirs:
        for root, _dirs, files in os.walk(d):
            for f in files:
                if f.endswith((".yaml", ".yml", ".tpl", ".txt", ".json")):
                    try:
                        with open(os.path.join(root, f), errors="replace") as fh:
                            scan_text_for_apis(fh.read(), gv, kinds)
                    except OSError:
                        pass
    for c in pins:
        for g in c.get("requiresApiGroups") or []:
            if not any(x.startswith(g + "/") for x in gv):
                for v in ("v1", "v1alpha1", "v1beta1"):
                    gv.add("%s/%s" % (g, v))
    return sorted(gv | kinds)


# ---------------------------------------------------------------- helm

def run_helm(args, timeout=300):
    p = subprocess.run(["helm"] + args, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def pull_chart(key, dest, runner=run_helm):
    repo, chart, version = key
    os.makedirs(dest, exist_ok=True)
    rc, _o, e = runner(["pull", "%s/%s" % (repo, chart), "--version", version, "--untar", "--untardir", dest])
    if rc != 0:
        return None, "helm pull exit %d: %s" % (rc, e.strip()[:400])
    sub = [p for p in sorted(glob.glob(os.path.join(dest, "*"))) if os.path.isdir(p)]
    if len(sub) != 1:
        return None, "helm pull produced %d directories, expected 1" % len(sub)
    return sub[0], None


def render_chart(name, chart_dir, api_versions, runner=run_helm, values=None):
    """-> (text, None) | (None, reason). The flag list is an ARRAY: zsh/word-split bugs cannot happen.
    `values` (a dict) is written to a temp file and passed with -f: render-only placeholders."""
    args = ["template", name, chart_dir, "--namespace", NAMESPACE, "--kube-version", KUBE_VERSION]
    try:
        values = _price_sets.resolve(values, chart_dir)
    except ValueError as e:
        return None, str(e)
    for a in api_versions:
        args += ["--api-versions", a]
    vf = None
    if values:
        vf = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        yaml.safe_dump(values, vf)
        vf.close()
        args += ["-f", vf.name]
    try:
        rc, out, err = runner(args)
    finally:
        if vf:
            os.unlink(vf.name)
    if rc != 0:
        return None, "helm template exit %d: %s" % (rc, " ".join(err.strip().split())[:500])
    return out, None


# ---------------------------------------------------------------- image extraction

REF_OK = re.compile(r"^[A-Za-z0-9][\w.\-/:@]*$")
TEXT_IMAGE = re.compile(r"""(?m)^[ \t]*(?:-[ \t]+)?image:[ \t]*["']?([^\s"'#]+)""")
# the same field spelled as JSON/CEL inside a string: "image": "repo:tag"
TEXT_IMAGE_JSON = re.compile(r"""\\?"image\\?"[ \t]*:[ \t]*\\?"([^\s"\\]+)""")


def looks_like_ref(s):
    return isinstance(s, str) and bool(REF_OK.match(s)) and "{{" not in s and ("/" in s or ":" in s or "@" in s)


def compose(d):
    """image: {registry?, repository, tag?, digest?} -> one reference string, or None."""
    repo = d.get("repository")
    if not isinstance(repo, str) or not repo.strip():
        return None
    ref = repo.strip()
    reg = d.get("registry")
    if isinstance(reg, str) and reg.strip():
        ref = reg.strip().rstrip("/") + "/" + ref
    if d.get("digest"):
        ref += "@" + str(d["digest"])
    elif d.get("tag") not in (None, ""):
        ref += ":" + str(d["tag"])
    return ref


def walk(node, images, other):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "image":
                if isinstance(v, str) and v.strip():
                    images.add(v.strip())
                elif isinstance(v, dict):
                    r = compose(v)
                    if r:
                        images.add(r)
                    # an image VOLUME (spec.volumes[].image.reference, k8s 1.31+) is neither a container
                    # nor an initContainer; the walk is recursive, so a CronJob's nested podSpec is covered
                    ref = v.get("reference")
                    if isinstance(ref, str) and looks_like_ref(ref):
                        images.add(ref)
                    walk(v, images, other)
            elif isinstance(k, str) and k.lower().endswith("image") and isinstance(v, str) and looks_like_ref(v):
                other.add(v)
            else:
                walk(v, images, other)
        if isinstance(node.get("name"), str) and "IMAGE" in node["name"].upper() \
                and looks_like_ref(node.get("value")):
            other.add(node["value"])
    elif isinstance(node, list):
        for v in node:
            walk(v, images, other)


def extract_rendered(text):
    """-> (images, other, embedded). Raises ValueError when the output is not parseable YAML."""
    images, other = set(), set()
    try:
        docs = [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as e:
        raise ValueError("rendered output is not valid YAML: %s" % " ".join(str(e).split())[:300])
    for d in docs:
        walk(d, images, other)
    textual = {m.group(1) for rx in (TEXT_IMAGE, TEXT_IMAGE_JSON) for m in rx.finditer(text)
               if looks_like_ref(m.group(1))}
    embedded = textual - images - other
    return images, other, embedded, len(docs)


def values_images(chart_dir):
    """Repositories the chart's values.yaml files declare (the existing tool's method), as (host, path)."""
    out = set()
    for f in glob.glob(os.path.join(chart_dir, "**", "values.yaml"), recursive=True):
        with open(f) as fh:
            W.extract_images(yaml.safe_load(fh) or {}, out)
    return out


def identity(ref):
    """(host, path) with tag/digest stripped; Docker Hub spellings (docker.io/, library/) folded together."""
    h, p = W.norm_image(ref)
    if h in ("docker.io", "index.docker.io", "registry-1.docker.io"):
        h = None
    if h is None and p.startswith("library/"):
        p = p[len("library/"):]
    return h, p


def covered(i, vals):
    """A rendered identity is covered by values when equal, or when values name the same path without a host
    (registry and repository split across two keys, which the values extractor cannot join)."""
    return i in vals or (i[0], i[1]) in vals or (None, i[1]) in vals


# ---------------------------------------------------------------- sweep

def sweep(pins, pull, render, values_of, api_versions_of, render_values=None):
    """Pure orchestration over injected callables.
    pull(key) -> (dir, err); render(name, dir, apis) -> (text, err); values_of(dir) -> set of (host, path).
    -> lock dict (components only) and per-component diff report."""
    render_values = render_values or {}
    stale = sorted(set(render_values) - {c["name"] for c in pins})
    if stale:
        raise Refuse("render-values entries name no pinned component: %s" % ", ".join(stale))
    keys = sorted({chart_key(c) for c in pins})
    dirs, perr = {}, {}
    for k in keys:
        d, e = pull(k)
        if e:
            perr[k] = e
        else:
            dirs[k] = d
    apis = api_versions_of(sorted(dirs.values()), pins)
    comps, diffs = {}, {}
    for c in sorted(pins, key=lambda c: c["name"]):
        k = chart_key(c)
        entry = {"chart": c["chart"], "version": c["version"], "registry": k[0],
                 "renderValues": c["name"] in render_values}
        if k in perr:
            entry.update(status="pull-failed", error=perr[k], images=[], otherImageRefs=[], embeddedImageRefs=[])
            comps[c["name"]] = entry
            continue
        rv = render_values.get(c["name"]) or {}
        drop = set(rv.get("omitApiVersions") or [])
        text, err = render(c["name"], dirs[k], [a for a in apis if a not in drop], rv.get("values"))
        if err:
            entry.update(status="render-failed", error=err, images=[], otherImageRefs=[], embeddedImageRefs=[])
            comps[c["name"]] = entry
            continue
        try:
            imgs, other, emb, ndocs = extract_rendered(text)
        except ValueError as e:
            entry.update(status="render-failed", error=str(e), images=[], otherImageRefs=[], embeddedImageRefs=[])
            comps[c["name"]] = entry
            continue
        entry.update(status="rendered", manifests=ndocs, images=sorted(imgs), otherImageRefs=sorted(other),
                     embeddedImageRefs=sorted(emb))
        comps[c["name"]] = entry
        rend = {identity(r) for r in imgs | other | emb}
        vals = {identity("/".join(filter(None, v))) for v in values_of(dirs[k])}
        diffs[c["name"]] = {
            "renderOnly": sorted("/".join(filter(None, i)) for i in rend if not covered(i, vals)),
            "valuesOnly": sorted("/".join(filter(None, i)) for i in vals
                                 if i not in rend and not any(r[1] == i[1] for r in rend)),
        }
    return {"apiVersionsPassed": len(apis), "components": comps}, diffs


def dump_lock(lock):
    return json.dumps(lock, sort_keys=True, indent=2) + "\n"


def summarize(pins, lock, diffs):
    comps = lock["components"]
    st = {n: c["status"] for n, c in comps.items()}
    pulled = sum(1 for s in st.values() if s != "pull-failed")
    rendered = sum(1 for s in st.values() if s == "rendered")
    failed = sorted(n for n, s in st.items() if s != "rendered")
    distinct = sorted({r for c in comps.values() for r in c["images"] + c["otherImageRefs"] + c["embeddedImageRefs"]})
    distinct_repos = sorted({"/".join(filter(None, identity(r))) for r in distinct})
    zero = sorted(n for n, c in comps.items() if c["status"] == "rendered"
                  and not (c["images"] or c["otherImageRefs"] or c["embeddedImageRefs"]))
    L = ["components read: %d" % len(pins),
         "charts pulled: %d" % pulled,
         "charts rendered: %d" % rendered,
         "charts FAILED (pull or render): %d" % len(failed),
         "api-version entries passed: %d" % lock["apiVersionsPassed"],
         "distinct image references: %d (%d distinct repositories, tag-insensitive)" % (len(distinct), len(distinct_repos)),
         "rendered with ZERO images (rendered fine, no image): %d" % len(zero)]
    for n in failed:
        L.append("  FAILED %s [%s]: %s" % (n, comps[n]["status"], comps[n]["error"]))
    ro = {n: d["renderOnly"] for n, d in diffs.items() if d["renderOnly"]}
    vo = {n: d["valuesOnly"] for n, d in diffs.items() if d["valuesOnly"]}
    L.append("render-only images (render found, values extraction missed): %d component(s)" % len(ro))
    for n in sorted(ro):
        L.append("  RENDER-ONLY %s: %s" % (n, ", ".join(ro[n])))
    L.append("values-only images (values declare, render never emits): %d component(s)" % len(vo))
    for n in sorted(vo):
        L.append("  VALUES-ONLY %s: %s" % (n, ", ".join(vo[n])))
    return failed, L


def real_sweep(pins, cache, jobs):
    cache = cache or tempfile.mkdtemp(prefix="image-lock-")
    paths = {}

    def pull(k):
        if k not in paths:
            paths[k] = os.path.join(cache, "%d" % len(paths))
        dest = paths[k]
        if os.path.isdir(dest):
            sub = [p for p in sorted(glob.glob(os.path.join(dest, "*"))) if os.path.isdir(p)]
            if len(sub) == 1:
                return sub[0], None
        return pull_chart(k, dest)

    # pulls are network-bound: pre-warm them in a small pool, in a deterministic slot order
    keys = sorted({chart_key(c) for c in pins})
    for k in keys:
        paths[k] = os.path.join(cache, "%03d" % keys.index(k))
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        results = dict(zip(keys, ex.map(pull, keys)))
    with open(RENDER_VALUES) as f:
        rv = yaml.safe_load(f) or {}
    return sweep(pins, lambda k: results[k], lambda n, d, a, v: render_chart(n, d, a, values=v), values_images, build_api_versions, rv)


# ---------------------------------------------------------------- self-test

def self_test():
    fails = []

    def check(label, cond, detail=""):
        print("  %s  %s%s" % ("ok  " if cond else "FAIL", label, (" -- " + detail) if (detail and not cond) else ""))
        if not cond:
            fails.append(label)

    pins = [{"name": "a", "chart": "a", "version": "1.0.0"},
            {"name": "b", "chart": "b", "version": "1.0.0", "repo": "oci://example.invalid/x"},
            {"name": "c", "chart": "c", "version": "1.0.0"}]
    fake_text = {
        "a": "apiVersion: v1\nkind: Pod\nspec:\n  containers:\n  - name: m\n    image: ghcr.io/o/a:1\n",
        "b": ("apiVersion: apps/v1\nkind: Deployment\nspec:\n  template:\n    spec:\n"
              "      initContainers:\n      - name: i\n        image: ghcr.io/o/b-init:2\n"
              "      containers:\n      - name: m\n        image: ghcr.io/o/b:2\n"
              "      - name: sc\n        image: {repository: ghcr.io/o/b-side, tag: '3'}\n"),
        "c": "apiVersion: v1\nkind: ConfigMap\ndata:\n  x: |\n    image: ghcr.io/o/embedded:9\n",
    }
    declared = {"a": {(  "ghcr.io", "o/a")}, "b": {("ghcr.io", "o/b")}, "c": set()}

    def run(pins_, text, pull_err=None, render_err=None):
        dirs = {}

        def pull(k):
            if pull_err and k[1] in pull_err:
                return None, pull_err[k[1]]
            return "dir-" + k[1], None

        def render(name, d, apis, vals=None):
            if render_err and name in render_err:
                return None, render_err[name]
            return text[name], None
        return sweep(pins_, pull, render, lambda d: declared[d[4:]], lambda ds, p: ["x/v1"])

    lock, diffs = run(pins, fake_text)
    c = lock["components"]
    check("initContainer, sidecar dict-image and plain container all extracted",
          c["b"]["images"] == ["ghcr.io/o/b-init:2", "ghcr.io/o/b-side:3", "ghcr.io/o/b:2"], str(c["b"]["images"]))
    check("FALSIFIER 1: chart whose render adds an image is reported render-only",
          diffs["b"]["renderOnly"] == ["ghcr.io/o/b-init", "ghcr.io/o/b-side"], str(diffs["b"]))
    check("image declared in values and rendered is NOT reported", diffs["a"]["renderOnly"] == [])
    check("image only inside an embedded string is caught as embedded and render-only",
          c["c"]["embeddedImageRefs"] == ["ghcr.io/o/embedded:9"] and diffs["c"]["renderOnly"] == ["ghcr.io/o/embedded"])
    imgs, _o, emb, _n = extract_rendered('apiVersion: v1\nkind: ConfigMap\ndata:\n  p: |\n    {"image": "ghcr.io/o/cel:4"}\n')
    check("an image spelled as JSON/CEL inside a string is caught as embedded", emb == {"ghcr.io/o/cel:4"}, str(emb))
    vol = ("apiVersion: batch/v1\nkind: CronJob\nspec:\n  jobTemplate:\n    spec:\n      template:\n        spec:\n"
           "          containers:\n          - {name: c, image: 'q/curl:1'}\n          volumes:\n"
           "          - name: jq\n            image: {reference: 'ghcr.io/jqlang/jq:1.8.1@sha256:abc', pullPolicy: IfNotPresent}\n"
           "          - {name: w, emptyDir: {}}\n")
    vi, _o, _e, _n = extract_rendered(vol)
    check("FALSIFIER: a CronJob's nested image volume yields 2 refs (container + volume), not 1",
          vi == {"q/curl:1", "ghcr.io/jqlang/jq:1.8.1@sha256:abc"}, str(vi))
    check("pin repo key is the registry authority", c["b"]["registry"] == "oci://example.invalid/x"
          and c["a"]["registry"] == W.DEFAULT_REPO.rstrip("/"))

    lock2, d2 = run(pins, fake_text, render_err={"b": "helm template exit 1: needs the kind x/v1/Y"})
    failed, lines = summarize(pins, lock2, d2)
    check("FALSIFIER 2: a chart that fails to render is status render-failed, not zero images",
          lock2["components"]["b"]["status"] == "render-failed" and failed == ["b"])
    check("failure carries its error and the report names it",
          any("FAILED b" in l and "needs the kind" in l for l in lines))
    lock3, d3 = run(pins, fake_text, pull_err={"a": "helm pull exit 1: 401"})
    f3, _l = summarize(pins, lock3, d3)
    check("a pull failure is a distinct status", lock3["components"]["a"]["status"] == "pull-failed" and f3 == ["a"])
    z = dict(fake_text, a="apiVersion: v1\nkind: ConfigMap\ndata: {}\n")
    lock4, d4 = run(pins, z)
    f4, l4 = summarize(pins, lock4, d4)
    check("a chart that renders zero images is `rendered`, listed as zero-image, and is NOT a failure",
          lock4["components"]["a"]["status"] == "rendered" and "a" not in f4
          and any(l.startswith("rendered with ZERO images") and l.endswith(": 1") for l in l4))
    bad = dict(fake_text, a="{{ not yaml: [")
    lock5, _d = run(pins, bad)
    check("unparseable render output is a failure, not zero images", lock5["components"]["a"]["status"] == "render-failed")

    try:
        read_dup = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        read_dup.write("components:\n- {name: a, version: 1.0.0}\n- {name: a, version: 2.0.0}\n")
        read_dup.close()
        try:
            read_pins(read_dup.name)
            check("FALSIFIER 3: duplicate component name is refused", False, "no Refuse raised")
        except Refuse as e:
            check("FALSIFIER 3: duplicate component name is refused", "duplicate component name" in str(e))
    finally:
        os.unlink(read_dup.name)

    a = dump_lock(run(pins, fake_text)[0])
    b = dump_lock(run(list(reversed(pins)), fake_text)[0])
    check("lock is byte-identical regardless of pin order", a == b)

    gv, kinds = set(), set()
    scan_text_for_apis('{{ if .Capabilities.APIVersions.Has "kagent.dev/v1alpha2/Agent" }}\n'
                       'apiVersion: policies.kyverno.io/v1\nkind: ClusterPolicy\n', gv, kinds)
    check("api scan finds a Has-literal Kind and an apiVersion+kind pair",
          "kagent.dev/v1alpha2/Agent" in kinds and "policies.kyverno.io/v1/ClusterPolicy" in kinds
          and "kagent.dev/v1alpha2" in gv, "%s %s" % (gv, kinds))
    ap = build_api_versions([], [{"name": "z", "requiresApiGroups": ["nothing.example.io"]}])
    check("a required group with no version seen still gets candidate versions",
          "nothing.example.io/v1" in ap and "nothing.example.io/v1alpha1" in ap)

    # the render args are a real argv ARRAY with every api version as its own element
    seen = {}
    render_chart("n", "dir", ["a.io/v1", "b.io/v1beta1"], runner=lambda args: (seen.update(a=args) or (0, "", "")))
    check("each api version is its own argv element after --api-versions",
          seen["a"].count("--api-versions") == 2 and "a.io/v1" in seen["a"] and "a.io/v1 b.io/v1beta1" not in seen["a"])

    seen2 = {}
    render_chart("n", "dir", ["a.io/v1"], runner=lambda args: (seen2.update(a=args) or (0, "", "")), values={"k": 1})
    check("render-only values are passed as a -f file", "-f" in seen2["a"])
    try:
        sweep(pins, lambda k: ("dir-" + k[1], None), lambda n, d, a, v: ("", None), lambda d: set(),
              lambda ds, p: [], {"ghost": {"values": {"x": 1}}})
        check("a render-values entry naming no pinned component is refused", False, "no Refuse raised")
    except Refuse as e:
        check("a render-values entry naming no pinned component is refused", "ghost" in str(e))
    check("Docker Hub spellings fold (docker.io/library/x == x)", identity("docker.io/library/postgres:16") == identity("postgres"))
    check("split registry/repository in values is covered by the rendered full path",
          covered((("cr.example.io", "controller")), {(None, "controller")}))

    got = {}
    sweep(pins[:1], lambda k: ("dir-a", None), lambda n, d, a, v: got.update(apis=list(a), vals=v) or ("", None),
          lambda d: set(), lambda ds, p: ["g.io/v1", "h.io/v1"],
          {"a": {"values": {"q": 1}, "omitApiVersions": ["h.io/v1"]}})
    check("omitApiVersions withholds exactly that api from that chart, values still passed",
          got["apis"] == ["g.io/v1"] and got["vals"] == {"q": 1}, str(got))

    print("self-test: %d failure(s)" % len(fails))
    return 1 if fails else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pins", default=PINS)
    ap.add_argument("--out", help="lock file to write (default: stdout)")
    ap.add_argument("--cache", help="directory holding pulled charts (reused if present)")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    try:
        pins = read_pins(a.pins)
        lock, diffs = real_sweep(pins, a.cache, a.jobs)
        failed, lines = summarize(pins, lock, diffs)
    except Refuse as e:
        print("REFUSED (exit 2): %s" % e, file=sys.stderr)
        return 2
    except Exception:
        import traceback
        traceback.print_exc()
        return 4
    text = dump_lock(lock)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    print("\n".join(lines), file=sys.stderr if not a.out else sys.stdout)
    print("RESULT: exit %d" % (3 if failed else 0), file=sys.stderr if not a.out else sys.stdout)
    return 3 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
