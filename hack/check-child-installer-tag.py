#!/usr/bin/env python3
"""Check that the selfservice-krateo blueprint names the PARENT's installer tag for its child installer.

The blueprint renders a CHILD Krateo installer inside each tenant vcluster. The child's version is
set ONLY by the blueprint release's values.yaml (`childKrateo.installer.version`); the composition
CRD forbids a per-tenant override. Policy: children run the parent's installer tag.

WHICH EXPECTED TAG TO USE
  The reference is the installer version the parent cluster is actually RUNNING (the deployed Helm
  release) at the moment of the children step, not the latest published tag. Usually they are the
  same; when they differ the deployed one is authoritative. So for a real children step use
  --from-release. --expect-tag and --from-pins exist for offline and test use only.

Usage:
  check-child-installer-tag.py --blueprint-version 0.2.121 --from-release installer \
      --namespace krateo-system --kube-context <ctx>                       (preferred)
  check-child-installer-tag.py --blueprint-version 0.2.120 --expect-tag 0.3.790   (offline/test)
  check-child-installer-tag.py --from-pins chart/files/component-pins.yaml --expect-tag 0.3.790
  --blueprint-version and --from-pins are mutually exclusive (both together exit 2). Exactly one
  expected-tag source is required; --expect-tag and --from-release are mutually exclusive (exit 2).
  --from-pins is a BLUEPRINT source (version, repo, chart of the `selfservice-krateo` entry), so
  --from-release cannot be combined with it either (exit 2). A missing entry is exit 2, never a pass.
  --from-release reads the chart version of the deployed release via `helm list -o json` (exact name
  match; --kube-context, when given, is passed to helm; the namespace defaults to krateo-system).
  Release absent, helm failing, or an unparsable chart string is exit 2, never 1.

Exit codes:  0 match   1 MEASURED mismatch   2 cannot determine (usage, registry error, key absent).
"Could not measure" and "measured a mismatch" are different outcomes and are never collapsed.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

import yaml

COMPONENT = "selfservice-krateo"
DEFAULT_REPO = "oci://ghcr.io/krateo-blueprints/charts"  # used only when no pins entry supplies one


def die(msg):
    print("CANNOT DETERMINE: " + msg, file=sys.stderr)
    sys.exit(2)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print("error: " + message, file=sys.stderr)
        sys.exit(2)


def pins_entry(path):
    try:
        with open(path) as f:
            doc = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as e:
        die("cannot read pins file %s: %s" % (path, e))
    comps = (doc or {}).get("components")
    if not isinstance(comps, list):
        die("%s has no `components` list" % path)
    for c in comps:
        if isinstance(c, dict) and c.get("name") == COMPONENT:
            return c
    die("no component named %r in %s" % (COMPONENT, path))


def release_tag(name, ns, ctx):
    """Return (tag, description) of the deployed Helm release `name` in `ns`. Exits 2 on any failure."""
    cmd = ["helm", "list", "-n", ns, "-o", "json"]
    if ctx:
        cmd += ["--kube-context", ctx]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as e:
        die("cannot run helm: %s" % e)
    if r.returncode != 0:
        die("%s failed (rc=%d). stderr:\n%s" % (" ".join(cmd), r.returncode, r.stderr.strip()))
    try:
        rels = json.loads(r.stdout)
    except ValueError as e:
        die("helm list output is not JSON (%s). stderr:\n%s" % (e, r.stderr.strip()))
    if not isinstance(rels, list):
        die("helm list output is not a list")
    hit = [x for x in rels if isinstance(x, dict) and x.get("name") == name]
    if not hit:
        die("release %r not found in namespace %s (context %s); releases seen: %s"
            % (name, ns, ctx or "(current)", sorted(str(x.get("name")) for x in rels if isinstance(x, dict))))
    chart = str(hit[0].get("chart", ""))
    m = re.fullmatch(r".+?-(\d+\.\d+\.\d+(?:[-+].+)?)", chart)
    if not m:
        die("chart string %r of release %r does not end in a version" % (chart, name))
    return m.group(1), "deployed release %s in %s" % (name, ns)


def main():
    p = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--blueprint-version", help="selfservice-krateo blueprint release to inspect")
    g.add_argument("--from-pins", metavar="FILE", help="read blueprint version (and repo/chart) from a pins file")
    p.add_argument("--expect-tag", help="the parent installer tag the child must carry (offline/test use)")
    p.add_argument("--from-release", metavar="NAME",
                   help="PREFERRED: take the expected tag from the deployed Helm release NAME")
    p.add_argument("--namespace", default="krateo-system", help="namespace for --from-release (default krateo-system)")
    p.add_argument("--kube-context", help="kube context passed to helm for --from-release")
    a = p.parse_args()

    if a.from_release and (a.expect_tag or a.from_pins):
        p.error("--from-release is mutually exclusive with --expect-tag and --from-pins")

    if not a.blueprint_version and not a.from_pins:
        p.error("one of --blueprint-version or --from-pins is required")

    repo, chart, version = DEFAULT_REPO, COMPONENT, a.blueprint_version
    if a.from_pins:
        e = pins_entry(a.from_pins)
        version = e.get("version")
        if not version:
            die("pins entry %r has no version" % COMPONENT)
        repo = e.get("repo") or DEFAULT_REPO
        chart = e.get("chart") or e.get("name") or COMPONENT
    version = str(version)
    if a.from_release:
        expect, src = release_tag(a.from_release, a.namespace, a.kube_context)
    elif a.expect_tag:
        expect, src = a.expect_tag, "--expect-tag (offline/test use; not the deployed version)"
    else:
        p.error("one of --expect-tag or --from-release is required")
    if not repo.startswith("oci://"):
        repo = "oci://" + repo
    ref = "%s/%s" % (repo.rstrip("/"), chart)
    assert not ref.startswith("oci://oci://"), ref

    tmp = tempfile.mkdtemp(prefix="child-tag-")
    try:
        r = subprocess.run(["helm", "pull", ref, "--version", version, "--destination", tmp],
                           capture_output=True, text=True)
        if r.returncode != 0:
            die("helm pull %s --version %s failed (rc=%d). stderr:\n%s" % (ref, version, r.returncode, r.stderr.strip()))
        tgzs = [f for f in os.listdir(tmp) if f.endswith(".tgz")]
        if len(tgzs) != 1:
            die("expected exactly one .tgz after helm pull, found %r. stderr:\n%s" % (tgzs, r.stderr.strip()))
        ex = os.path.join(tmp, "x")
        os.mkdir(ex)
        try:
            with tarfile.open(os.path.join(tmp, tgzs[0])) as t:
                try:
                    t.extractall(ex, filter="data")  # Python >= 3.12 (and patched 3.9-3.11)
                except TypeError as te:
                    if "filter" not in str(te):
                        raise
                    t.extractall(ex)  # no `filter` support; ex is a fresh temp dir holding no script
        except (tarfile.TarError, OSError) as e:
            die("cannot extract chart: %s" % e)
        vf = os.path.join(ex, chart, "values.yaml")
        if not os.path.isfile(vf):
            die("no %s/values.yaml in the pulled chart" % chart)
        with open(vf) as f:
            vals = yaml.safe_load(f) or {}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    ck = vals.get("childKrateo")
    inst = ck.get("installer") if isinstance(ck, dict) else None
    got = inst.get("version") if isinstance(inst, dict) else None
    if got is None:
        present = sorted(ck.keys()) if isinstance(ck, dict) else "(childKrateo absent or not a map)"
        extra = ""
        if isinstance(inst, dict):
            extra = "; keys under childKrateo.installer: %s" % sorted(inst.keys())
        die("childKrateo.installer.version is ABSENT in %s %s values.yaml; keys under childKrateo: %s%s"
            % (chart, version, present, extra))
    got, want = str(got), str(expect)
    print("blueprint:            %s %s" % (chart, version))
    print("child installer tag:  %s" % got)
    print("expected parent tag:  %s  (from %s)" % (want, src))
    if got == want:
        print("MATCH")
        return 0
    print("MISMATCH: blueprint %s carries child installer %s, parent is %s" % (version, got, want))
    return 1


if __name__ == "__main__":
    sys.exit(main())
