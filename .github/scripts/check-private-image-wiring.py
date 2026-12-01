#!/usr/bin/env python3
"""CI guard: a component whose chart declares a PRIVATE image must be wired for an image pull secret.

WHY. Installer tag 0.3.740 added `agentiko-mcp-server` 0.3.0. Its image
ghcr.io/krateo-agentiko/agentiko-mcp-server is PRIVATE and its chart supports a top-level
`imagePullSecrets`, but nothing wired it: inst.privateImageComponents (chart/templates/_helpers.tpl)
did not list it, so the rendered CompositionDefinition carried no pull secret and the pod would have
been ImagePullBackOff. Every other check was green, because no check compared a component's IMAGES
against that list. The list is the single source of truth for two consumers (compositions.yaml injects
the path; imagepull-secret.yaml derives the registry credential), so one missing entry breaks both.

WHAT IT DOES, for every component in chart/files/component-pins.yaml:
  1. `helm pull` its pinned chart (every pull's stderr is kept and reported);
  2. extract every image repository its values declare (all values.yaml in the tree, subcharts too);
  3. for every ghcr.io repository, test visibility by the ANONYMOUS TOKEN EXCHANGE
        GET https://ghcr.io/token?scope=repository:<repo>:pull&service=ghcr.io
        200 = PUBLIC, 401 = PRIVATE.
     A bare manifest GET is NOT a visibility test: it answers 401 for public and private alike;
  4. REFUSE (exit 3) when a component with a PRIVATE image is absent from inst.privateImageComponents.

HOW THE LIST IS READ. The block is PARSED (define ... matching end, comments stripped, YAML-loaded),
never grepped: the block holds long comments that NAME components deliberately left out, and a grep
for a name would match them.

UNCHECKED IS NOT PUBLIC. A chart that cannot be pulled, a probe answering anything but 200/401, a
repository on a registry other than ghcr.io (cannot be probed this way), or an image declared without
a registry host is reported UNCHECKED and named. It is never read as public. Set STRICT_UNCHECKED=1
(CI does) and an UNCHECKED ghcr component is a refusal too; without it, it is printed and does not
change the exit code. The output always states "N of M components checked" and names the rest.

DELIBERATE EXCLUSIONS live in EXCLUSIONS below. Each entry carries its justification and where it is
recorded; an entry with no reason does NOT exclude -- the component still fails.

KNOWN LIMIT. Images are read from values.yaml, not from a render: an image built inside a template
from a non-values source is not seen.

EXIT CODES. 0 every private-image component is wired (or excluded with a reason); 2 the helper or the
pins file could not be read/parsed; 3 at least one private-image component is NOT wired (or a
STRICT_UNCHECKED component is unchecked, or an exclusion has no reason); 4 internal error.

    python3 .github/scripts/check-private-image-wiring.py
Env overrides (used by the offline fixtures): HELPERS, PINS, EXCLUSIONS_FILE, FIXTURE_PROBES (a JSON
file replacing the chart pulls and the network; see check-private-image-wiring-fixtures.py).
"""
import concurrent.futures
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

try:
    import yaml
except ImportError:
    print("PyYAML is required by check-private-image-wiring.py", file=sys.stderr)
    sys.exit(4)

HELPERS = os.environ.get("HELPERS", "chart/templates/_helpers.tpl")
PINS = os.environ.get("PINS", "chart/files/component-pins.yaml")
DEFAULT_REPO = os.environ.get("OCI_REPO", "oci://ghcr.io/krateo-platformops/charts")
DEFINE = "inst.privateImageComponents"

# Components that declare NO private image, or whose private image is deliberately not wired. An
# entry is only honoured when `reason` is non-blank. `source` says where the reasoning is recorded.
EXCLUSIONS = {
    "zendesk-organisations": {
        "reason": "NO workload and NO image: the only template renders Namespace, "
                  "ZendeskRequestConfiguration, Role and RoleBinding (acmp confirmed). The CHART "
                  "package is private but nothing in-cluster needs an image pull secret.",
        "source": "chart/files/component-pins.yaml: comment above `- name: zendesk-organisations` "
                  "('deliberately absent from inst.privateImageComponents')",
    },
}


class Refuse(Exception):
    """Exit 2: an input could not be read."""


def strip_template_comments(text):
    return re.sub(r"\{\{-?\s*/\*.*?\*/\s*-?\}\}", "", text, flags=re.S)


def parse_helper(text):
    """The inst.privateImageComponents block parsed as YAML -> list of {name, path}. Raises Refuse."""
    m = re.search(r'\{\{-?\s*define\s+"%s"\s*-?\}\}' % re.escape(DEFINE), text)
    if not m:
        raise Refuse('no `define "%s"` found in the helper' % DEFINE)
    body = strip_template_comments(text[m.end():])
    depth, end = 1, None
    for t in re.finditer(r"\{\{-?\s*(define|if|range|with|end)\b", body):
        if t.group(1) == "end":
            depth -= 1
            if depth == 0:
                end = t.start()
                break
        else:
            depth += 1
    if end is None:
        raise Refuse("the define block has no matching end")
    block = body[:end]
    if "{{" in block:
        raise Refuse("the block contains template actions besides comments; refusing to guess")
    try:
        doc = yaml.safe_load(block)
    except yaml.YAMLError as e:
        raise Refuse("the block is not valid YAML: %s" % e)
    comps = doc.get("components") if isinstance(doc, dict) else None
    if not isinstance(comps, list) or not comps:
        raise Refuse("the block parsed but has no non-empty `components` list")
    out = []
    for i, c in enumerate(comps):
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not isinstance(c.get("path"), list):
            raise Refuse("entry %d is not {name: str, path: list}: %r" % (i, c))
        out.append({"name": c["name"], "path": c["path"]})
    return out


def read_pins(path):
    try:
        with open(path) as f:
            doc = yaml.safe_load(f)
        comps = doc["components"]
    except Exception as e:
        raise Refuse("cannot read pins file %s: %s" % (path, e))
    if not isinstance(comps, list) or not comps:
        raise Refuse("pins file %s has no components" % path)
    for c in comps:
        for k in ("name", "version"):
            if not isinstance(c, dict) or not isinstance(c.get(k), str):
                raise Refuse("pin entry without string %r: %r" % (k, c))
        c.setdefault("chart", c["name"])  # a pin without `chart` names its chart after the component
    return comps


def norm_image(repo, registry=None):
    """-> (host or None, path) with tag and digest removed."""
    r = repo.strip()
    if registry:
        r = registry.strip().rstrip("/") + "/" + r
    r = re.sub(r"^oci://", "", r)
    r = r.split("@", 1)[0]
    head, _, last = r.rpartition("/")
    last = last.split(":", 1)[0]
    r = (head + "/" + last) if head else last
    parts = r.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        return parts[0], "/".join(parts[1:])
    return None, r


def extract_images(node, out=None, registry=None):
    """Every image repository a values tree declares, as (host, path) pairs. A `registry` string on the
    declaring dict or on the nearest ancestor that has one (or global.imageRegistry) supplies the host."""
    out = set() if out is None else out
    if isinstance(node, dict):
        reg = node.get("registry") if isinstance(node.get("registry"), str) and node.get("registry") else registry
        g = node.get("global")
        if isinstance(g, dict) and isinstance(g.get("imageRegistry"), str) and g["imageRegistry"]:
            reg = g["imageRegistry"]
        repo = node.get("repository")
        if isinstance(repo, str) and repo.strip():
            out.add(norm_image(repo, reg))
        for k, v in node.items():
            if k == "image" and isinstance(v, str) and ("/" in v or ":" in v):
                out.add(norm_image(v))
            else:
                extract_images(v, out, reg)
    elif isinstance(node, list):
        for v in node:
            extract_images(v, out, registry)
    return out


def pull_images(repo, chart, version):
    """-> (images, None) | (None, reason). Never discards stderr."""
    with tempfile.TemporaryDirectory() as d:
        p = subprocess.run(["helm", "pull", "%s/%s" % (repo.rstrip("/"), chart), "--version", version,
                            "--untar", "--untardir", d], capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            return None, "helm pull exit %d: %s" % (p.returncode, (p.stderr or p.stdout).strip()[:300])
        files = glob.glob(os.path.join(d, "**", "values.yaml"), recursive=True)
        if not files:
            return None, "pulled chart has no values.yaml"
        imgs = set()
        for f in files:
            try:
                with open(f) as fh:
                    extract_images(yaml.safe_load(fh) or {}, imgs)
            except Exception as e:
                return None, "cannot parse %s: %s" % (os.path.relpath(f, d), e)
        return sorted(imgs, key=lambda x: (x[0] or "", x[1])), None


def probe_ghcr(path):
    """Anonymous token exchange -> 200 | 401 | other int | 'error: ...'."""
    url = "https://ghcr.io/token?scope=repository:%s:pull&service=ghcr.io" % path
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return "error: %s" % e


def load_exclusions():
    ex = EXCLUSIONS
    p = os.environ.get("EXCLUSIONS_FILE")
    if p:
        with open(p) as f:
            ex = json.load(f)
    return ex


def gather(pins):
    """Real mode: -> {component: {'pull': 'ok'|reason, 'images': [[host, path]...]}}, {path: verdict}."""
    seen, comps = {}, {}
    uniq = {}
    for c in pins:
        uniq.setdefault((c.get("repo") or DEFAULT_REPO, c["chart"], c["version"]), []).append(c["name"])

    def one(k):
        return k, pull_images(*k)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for k, (imgs, err) in ex.map(one, list(uniq)):
            for n in uniq[k]:
                comps[n] = ({"pull": "ok", "images": [list(i) for i in imgs]} if err is None
                            else {"pull": err, "images": []})
    ghcr = sorted({i[1] for v in comps.values() for i in v["images"] if i[0] == "ghcr.io"})
    probes = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for path, v in zip(ghcr, ex.map(probe_ghcr, ghcr)):
            probes[path] = v
    return comps, probes


def evaluate(listed, comps, probes, exclusions, strict):
    """Pure verdict. Returns (exit_code, lines)."""
    wired = {e["name"] for e in listed}
    L, unwired, unchecked, warnings, notprobed = [], [], [], [], []
    private_names, nprobes = set(), len(probes)
    for name in sorted(comps):
        c = comps[name]
        if c["pull"] != "ok":
            unchecked.append((name, "chart not pulled: %s" % c["pull"]))
            continue
        bad = []
        for host, path in c["images"]:
            if host is None:
                notprobed.append((name, path, "no registry host in the declaration"))
                continue
            if host != "ghcr.io":
                notprobed.append((name, "%s/%s" % (host, path), "not ghcr.io, no token-exchange probe"))
                continue
            v = probes.get(path)
            if v == 401:
                bad.append((path, "401 PRIVATE"))
            elif v == 200:
                pass
            else:
                unchecked.append((name, "probe of ghcr.io/%s returned %r, neither 200 nor 401" % (path, v)))
        if bad:
            private_names.add(name)
            if name not in wired:
                unwired.append((name, bad))
    refusals = []
    for name in sorted(private_names & wired):
        L.append("WIRED     %s: %s" % (name, ", ".join("ghcr.io/%s (%s)" % (p, v) for p, v in
                 sorted({(path, "401 PRIVATE") for host, path in comps[name]["images"]
                         if host == "ghcr.io" and probes.get(path) == 401}))))
    for name, bad in unwired:
        ex = exclusions.get(name)
        if ex and isinstance(ex.get("reason"), str) and ex["reason"].strip():
            L.append("EXCLUDED  %s -- %s [source: %s]" % (name, ex["reason"].strip(), ex.get("source", "?")))
            continue
        why = " (exclusion present but has NO reason, so it does not exclude)" if ex else ""
        refusals.append("UNWIRED   %s: private image %s%s" % (
            name, ", ".join("ghcr.io/%s -> %s" % b for b in bad), why))
    for e in sorted(wired):
        if e not in private_names and e in comps:
            warnings.append("WARNING   dead list entry: %s is in inst.privateImageComponents but its chart "
                            "declares no private image (may be deliberate)" % e)
        elif e not in comps:
            warnings.append("WARNING   list entry %s matches no component in the pins file" % e)
    for name, ex in sorted(exclusions.items()):
        if name in wired:
            warnings.append("WARNING   stale exclusion: %s is excluded AND wired" % name)
        elif name not in private_names and name in comps:
            warnings.append("WARNING   exclusion %s: its chart declares no private image (reason on file: %s)"
                            % (name, ex.get("reason", "none")))
    checked = [n for n in comps if comps[n]["pull"] == "ok"
               and not any(u[0] == n for u in unchecked)]
    L.append("%d of %d components checked; %d chart(s) could not be pulled; %d ghcr.io repositories probed; "
             "%d private-image component(s); %d non-ghcr/no-host image declaration(s) not probed"
             % (len(checked), len(comps), sum(1 for c in comps.values() if c["pull"] != "ok"), nprobes,
                len(private_names), len(notprobed)))
    uc = sorted({u[0] for u in unchecked})
    if uc:
        L.append("UNCHECKED (%d): %s" % (len(uc), ", ".join(uc)))
        for n, why in unchecked:
            L.append("  UNCHECKED %s -- %s" % (n, why))
    for n, img, why in notprobed:
        L.append("  not probed %s: %s (%s)" % (n, img, why))
    L.extend(warnings)
    L.extend(refusals)
    code = 3 if refusals else 0
    if strict and uc:
        L.append("STRICT_UNCHECKED: %d component(s) could not be judged; refusing rather than passing" % len(uc))
        code = 3
    if code:
        verdict = "REFUSED"
    elif uc:
        verdict = "no unwired private image among the %d checked; %d UNCHECKED, NOT judged" % (len(checked), len(uc))
    else:
        verdict = "every private-image component is wired"
    L.append("RESULT: exit %d (%s)" % (code, verdict))
    return code, L


def main():
    try:
        try:
            with open(HELPERS) as f:
                listed = parse_helper(f.read())
        except OSError as e:
            raise Refuse("cannot read %s: %s" % (HELPERS, e))
        pins = read_pins(PINS)
        fx = os.environ.get("FIXTURE_PROBES")
        if fx:
            with open(fx) as f:
                d = json.load(f)
            comps, probes = d["components"], {k: v for k, v in d["probes"].items()}
            comps = {n: c for n, c in comps.items() if n in {p["name"] for p in pins}}
        else:
            comps, probes = gather(pins)
        code, lines = evaluate(listed, comps, probes, load_exclusions(),
                               os.environ.get("STRICT_UNCHECKED") == "1")
    except Refuse as e:
        print("REFUSED (exit 2): %s" % e, file=sys.stderr)
        return 2
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("INTERNAL ERROR (exit 4): %s" % e, file=sys.stderr)
        return 4
    print("%d entries parsed from %s in %s (not grepped)" % (len(listed), DEFINE, HELPERS))
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
