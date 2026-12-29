#!/usr/bin/env python3
"""Refuse a krateo-installed-versions whose `core-provider` is not the version of the chart's core-provider dependency.

A typed number would be right until the next pin bump. So the chart is rendered twice, as it is and with the dependency moved
to a version that does not exist, and the key has to follow both times. The template reads Chart.yaml through the link
files/chart.yaml (helm does not give a chart its own Chart.yaml); a copy in its place would fall behind, so it is refused.
Needs helm with the unittest plugin and PyYAML.

Usage: check-installed-engine-version.py [--chart DIR]
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MOVED = "9.9.9"
SUITE = """suite: engine version
templates: [templates/installed-versions.yaml]
tests:
  - it: "the key is the dependency's version"
    set: {features.coreAgents: true}
    asserts:
      - equal: {path: 'data["core-provider"]', value: "%s"}
"""


def follows(chart, version, work):
    """True when a copy of the chart, with core-provider at `version` (None: as it is), publishes that version."""
    d = os.path.join(work, "installer")
    shutil.rmtree(d, ignore_errors=True)
    shutil.copytree(chart, d, symlinks=True, ignore=shutil.ignore_patterns("tests", "charts"))
    path = os.path.join(d, "Chart.yaml")
    with open(path, encoding="utf-8") as f:
        meta = yaml.safe_load(f)
    engine = [x for x in meta["dependencies"] if x["name"] == "core-provider"]
    if len(engine) != 1:
        raise SystemExit("::error::Chart.yaml has %d dependencies named core-provider, expected one" % len(engine))
    if version:
        engine[0]["version"] = version
    meta["version"] = "0.0.0"
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(meta, f)
    os.mkdir(os.path.join(d, "tests"))
    with open(os.path.join(d, "tests", "engine_test.yaml"), "w", encoding="utf-8") as f:
        f.write(SUITE % engine[0]["version"])
    r = subprocess.run(["helm", "unittest", "-f", "tests/engine_test.yaml", d], capture_output=True, text=True)
    if r.returncode:
        print(r.stdout[-1500:] + r.stderr[-500:])
    return r.returncode == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chart", default=os.path.join(ROOT, "chart"))
    args = ap.parse_args()
    link = os.path.join(args.chart, "files", "chart.yaml")
    if not os.path.islink(link) or os.readlink(link) != "../Chart.yaml":
        print("::error::chart/files/chart.yaml must be a link to ../Chart.yaml; a copy falls behind it")
        return 1
    work = tempfile.mkdtemp(prefix="engine-version-")
    try:
        for version in (None, MOVED):
            if not follows(args.chart, version, work):
                print("::error::krateo-installed-versions does not publish the core-provider dependency's version (%s)"
                      % (version or "as pinned"))
                return 1
        print("check-installed-engine-version: OK, the key follows the dependency")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
