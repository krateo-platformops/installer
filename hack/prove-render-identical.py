#!/usr/bin/env python3
"""Prove that a change leaves the render of a values file unchanged, against a base ref.

Written for installer#1932 (componentInstances), whose requirement 1 is: a cluster that declares no extra
instances renders byte-identically. It is general, though: pass any ref as --base.

TWO INSTRUMENTS, because neither alone covers the chart:

 1. `helm template` of the base chart and of this checkout, byte-diffed, over a matrix of values files and
    --set scenarios, in both bootstrap modes. helm DISABLES `lookup`, so compositions.yaml (lookup-gated)
    renders nothing here; everything else (self-bootstrap, definitions, the withheld ConfigMap, ...) is
    compared byte for byte. The vendored `dependencies:` are removed from BOTH copies (they are subcharts of
    core-provider and are identical in both by construction).

 2. helm-unittest snapshots, for the lookup-gated emission path: the scenarios in
    hack/prove-render-identical-scenarios.yaml serve a CRD fixture so compositions.yaml emits real documents.
    The snapshot is WRITTEN by the BASE chart and then VERIFIED by this checkout, which fails on any
    difference. The snapshot is structural (parsed YAML per document), the helm template diff is byte-level.

A comparison that renders nothing on either side is not a pass: each scenario must produce a minimum number
of documents on the base side, and the run fails if the number of compared scenarios is below the floor.

Usage: python3 hack/prove-render-identical.py --base origin/main
Exit 0 identical, 1 a difference or an error. Needs helm and the helm-unittest plugin.
"""
import argparse
import difflib
import os
import re
import shutil
import subprocess
import sys
import tempfile

KUBE = "1.36.0"
SCENARIOS = [
    ("defaults, bootstrap", [], ["bootstrap.coreProvider.enabled=true"]),
    ("defaults, compositions", [], ["bootstrap.coreProvider.enabled=false"]),
    ("agent-only values, bootstrap", ["values-agent-only.yaml"], ["bootstrap.coreProvider.enabled=true"]),
    ("agent-only values, compositions", ["values-agent-only.yaml"], ["bootstrap.coreProvider.enabled=false"]),
    ("gitProviderToken on, bootstrap", [], ["bootstrap.coreProvider.enabled=true", "features.gitProviderToken=true",
                                            "componentValues.git-provider-token.tokenSecretName=t"]),
    ("gitProviderToken on, compositions", [], ["bootstrap.coreProvider.enabled=false", "features.gitProviderToken=true",
                                               "componentValues.git-provider-token.tokenSecretName=t"]),
    ("portal + identityLifecycle on, bootstrap", [], ["bootstrap.coreProvider.enabled=true", "features.portal=true",
                                                      "features.identityLifecycle=true"]),
]
MIN_DOCS = 5
MIN_SCENARIOS = 6


def sh(args, cwd=None, check=True):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        print("::error::%s failed (exit %d)\n%s" % (" ".join(args[:3]), p.returncode, (p.stderr or p.stdout)[-1500:]))
        sys.exit(1)
    return p


def prep(chart_dir):
    cy = os.path.join(chart_dir, "Chart.yaml")
    t = open(cy).read()
    t = re.sub(r"(?m)^version: CHART_VERSION$", "version: 0.0.0", t)
    # drop the dependencies block (to end of file or the next top-level key)
    t = re.sub(r"(?ms)^dependencies:.*?(?=^[A-Za-z][A-Za-z0-9]*:|\Z)", "", t)
    open(cy, "w").write(t)


def owned_features(chart_dir, values, sets):
    """A fresh install refuses a feature set away from its default unless valuesOwnedFeatures lists it, so list every one the scenario sets."""
    import yaml
    names = set()
    for v in values:
        names |= set(((yaml.safe_load(open(os.path.join(chart_dir, v))) or {}).get("features") or {}).keys())
    for s in sets:
        if s.startswith("features."):
            names.add(s.split("=")[0].split(".", 1)[1])
    return sorted(names)


def template(chart_dir, values, sets):
    args = ["helm", "template", "ci", chart_dir, "--kube-version", KUBE]
    for v in values:
        args += ["-f", os.path.join(chart_dir, v)]
    for s in sets:
        args += ["--set", s]
    of = owned_features(chart_dir, values, sets)
    if of:
        import json
        args += ["--set-json", "valuesOwnedFeatures=" + json.dumps(of)]
    p = sh(args, check=False)
    if p.returncode != 0:
        return None, p.stderr
    return p.stdout, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    a = ap.parse_args()
    work = tempfile.mkdtemp(prefix="prove-render-")
    try:
        base = os.path.join(work, "base")
        head = os.path.join(work, "head")
        os.makedirs(base)
        arch = subprocess.run(["git", "archive", a.base, "chart"], capture_output=True)
        if arch.returncode != 0:
            print("::error::git archive %s failed: %s" % (a.base, arch.stderr.decode()[-500:]))
            return 1
        subprocess.run(["tar", "-x", "-C", base], input=arch.stdout, check=True)
        base_chart = os.path.join(base, "chart")
        shutil.copytree("chart", os.path.join(head, "chart"))
        head_chart = os.path.join(head, "chart")
        for c in (base_chart, head_chart):
            prep(c)

        compared = 0
        bad = 0
        for name, vals, sets in SCENARIOS:
            b, be = template(base_chart, vals, sets)
            b2, _ = template(base_chart, vals, sets)
            h, he = template(head_chart, vals, sets)
            if b is None or h is None or b2 is None:
                print("::error::scenario %r: render failed (base: %s | head: %s)" % (name, (be or "ok")[-300:], (he or "ok")[-300:]))
                bad += 1
                continue
            ndocs = len([d for d in re.split(r"(?m)^---$", b) if d.strip()])
            if ndocs < MIN_DOCS:
                print("::error::scenario %r: the base rendered only %d document(s); a comparison that small proves nothing" % (name, ndocs))
                bad += 1
                continue
            compared += 1
            # NONDETERMINISM: a few objects embed freshly generated secrets (an RSA key, a password). Two renders of the SAME base chart
            # differ on exactly those lines, so those line numbers are masked in the comparison and COUNTED; any other difference, and any
            # difference in line count, is a real difference.
            bl, b2l, hl = b.splitlines(), b2.splitlines(), h.splitlines()
            if len(bl) != len(b2l):
                print("::error::scenario %r: two renders of the base have different line counts; cannot mask nondeterminism" % name)
                bad += 1
                continue
            masked = {i for i in range(len(bl)) if bl[i] != b2l[i]}
            if len(hl) == len(bl):
                hl = ["<masked>" if i in masked else l for i, l in enumerate(hl)]
                bl = ["<masked>" if i in masked else l for i, l in enumerate(bl)]
            if bl == hl:
                print("  IDENTICAL  %-42s %5d documents, %9d bytes, %d nondeterministic line(s) masked" % (name, ndocs, len(b), len(masked)))
            else:
                b, h = "\n".join(bl), "\n".join(hl)
                bad += 1
                print("::error::scenario %r DIFFERS" % name)
                for line in list(difflib.unified_diff(b.splitlines(), h.splitlines(), "base", "head", lineterm="", n=1))[:40]:
                    print("    " + line)
        if compared < MIN_SCENARIOS:
            print("::error::only %d scenario(s) were compared (floor %d); the matrix did not run" % (compared, MIN_SCENARIOS))
            return 1

        # Instrument 2: the lookup-gated emission path, by snapshot.
        scen = "hack/prove-render-identical-scenarios.yaml"
        if os.path.exists(scen):
            for tag, root in (("base", base_chart), ("head", head_chart)):
                shutil.copy(scen, os.path.join(root, "tests", "zz_identity_snapshot_test.yaml"))
            sh(["helm", "plugin", "list"])
            r = sh(["helm", "unittest", "-u", "-f", "tests/zz_identity_snapshot_test.yaml", "chart"], cwd=base, check=False)
            if r.returncode != 0:
                print("::error::could not write the base snapshot:\n" + (r.stdout + r.stderr)[-1500:])
                return 1
            snap = os.path.join(base_chart, "tests", "__snapshot__")
            if not os.path.isdir(snap) or not os.listdir(snap):
                print("::error::the base wrote no snapshot; the emission comparison would be vacuous")
                return 1
            shutil.copytree(snap, os.path.join(head_chart, "tests", "__snapshot__"))
            r = sh(["helm", "unittest", "-f", "tests/zz_identity_snapshot_test.yaml", "chart"], cwd=head, check=False)
            out = r.stdout + r.stderr
            m = re.search(r"Snapshot:\s+(\d+) passed, (\d+) total", out)
            if r.returncode != 0 or not m or m.group(1) != m.group(2) or int(m.group(2)) < 5:
                print("::error::the emission snapshots DIFFER or did not run ):\n%s" % out[-2500:])
                bad += 1
            else:
                print("  IDENTICAL  lookup-gated emission snapshots: %s of %s passed" % (m.group(1), m.group(2)))
        if bad:
            print("prove-render-identical: %d difference(s)/error(s)" % bad)
            return 1
        print("prove-render-identical: OK -- %d scenario(s) byte-identical to %s, plus the emission snapshots" % (compared, a.base))
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
