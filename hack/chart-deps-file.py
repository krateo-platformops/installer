#!/usr/bin/env python3
"""Write chart/files/chart.yaml: the dependency names and versions of chart/Chart.yaml, and nothing else.

helm does not give a chart its own Chart.yaml, and krateo-installed-versions publishes a dependency's version, so the
list has to be a file under files/. A link to Chart.yaml would package it a second time, comments included; this file
carries only what the template reads, in the order of the source. check-chart-deps-file.py fails when it differs.

    python3 hack/chart-deps-file.py            rewrite chart/files/chart.yaml
    python3 hack/chart-deps-file.py --chart D  the same for the chart in D
"""
import argparse
import os
import sys

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
HEADER = "# GENERATED from ../Chart.yaml by hack/chart-deps-file.py. Do not edit.\n"


def render(chart_yaml_text):
    deps = (yaml.safe_load(chart_yaml_text) or {}).get("dependencies") or []
    if not deps:
        raise ValueError("Chart.yaml lists no dependencies")
    rows = [{"name": str(d["name"]), "version": str(d["version"])} for d in deps]
    return HEADER + yaml.safe_dump({"dependencies": rows}, sort_keys=False, default_flow_style=False)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--chart", default=os.path.join(ROOT, "chart"))
    args = ap.parse_args(argv)
    with open(os.path.join(args.chart, "Chart.yaml"), encoding="utf-8") as f:
        text = render(f.read())
    out = os.path.join(args.chart, "files", "chart.yaml")
    if os.path.islink(out):  # writing through a link would overwrite Chart.yaml
        os.remove(out)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    print("chart-deps-file: wrote %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
