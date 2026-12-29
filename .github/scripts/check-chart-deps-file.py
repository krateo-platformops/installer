#!/usr/bin/env python3
"""Fail when chart/files/chart.yaml is not exactly what hack/chart-deps-file.py writes from chart/Chart.yaml.

Usage: check-chart-deps-file.py [--chart DIR | --self-test]
"""
import argparse
import importlib.util
import os
import shutil
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_spec = importlib.util.spec_from_file_location("gen", os.path.join(ROOT, "hack", "chart-deps-file.py"))
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


def check(chart):
    path = os.path.join(chart, "files", "chart.yaml")
    if os.path.islink(path):
        return "chart/files/chart.yaml is a link; it must be the generated file"
    with open(os.path.join(chart, "Chart.yaml"), encoding="utf-8") as f:
        want = gen.render(f.read())
    try:
        with open(path, encoding="utf-8") as f:
            have = f.read()
    except OSError:
        return "chart/files/chart.yaml is missing"
    if have != want:
        return "chart/files/chart.yaml differs from Chart.yaml: run python3 hack/chart-deps-file.py"
    return None


def self_test(chart):
    failures = 0
    work = tempfile.mkdtemp(prefix="chart-deps-")

    def arm(name, mutate, want_fail):
        nonlocal failures
        d = os.path.join(work, "c")
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(os.path.join(d, "files"))
        shutil.copy(os.path.join(chart, "Chart.yaml"), d)
        gen.main(["--chart", d])
        mutate(os.path.join(d, "files", "chart.yaml"))
        got = check(d) is not None
        print("  %s %s" % ("ok  " if got == want_fail else "FAIL", name))
        failures += got != want_fail

    def edit(fn):
        def do(p):
            with open(p, encoding="utf-8") as f:
                s = f.read()
            t = fn(s)
            assert t != s, "the mutant changed nothing"
            with open(p, "w", encoding="utf-8") as f:
                f.write(t)
        return do

    def changed_version(s):
        lines = s.split("\n")
        i = next(i for i, x in enumerate(lines) if x.strip().startswith("version:"))
        lines[i] = lines[i].split("version:")[0] + "version: 9.9.9"
        return "\n".join(lines)

    def missing_dependency(s):
        head, _, tail = s.rpartition("- name:")
        return head

    try:
        arm("the generated file passes", lambda p: None, False)
        arm("a changed version is refused", edit(changed_version), True)
        arm("a missing dependency is refused", edit(missing_dependency), True)
        arm("a file edited by hand is refused", edit(lambda s: s + "# a note\n"), True)
        arm("a missing file is refused", os.remove, True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("self-test: %d failure(s)" % failures)
    return 1 if failures else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chart", default=os.path.join(ROOT, "chart"))
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test(args.chart)
    err = check(args.chart)
    if err:
        print("::error::check-chart-deps-file: %s" % err)
        return 1
    print("check-chart-deps-file: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
