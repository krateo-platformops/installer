#!/usr/bin/env python3
"""CI guard: features.trialReaper on, and nothing else chosen, must only report.

trial-reaper can delete expired trials and block customers over their allowance. Its own default is dryRun true: it reports and does
neither. Starting to delete is the operator's decision and never part of a version change, so neither the installer's defaults nor a new
version of the chart may make it for them.

Three places could: a value in chart/values.yaml, a `default` in chart/values.schema.json (the API server fills it into the Installer
object, so no unit test of the templates sees it), and the chart's own default at the pinned version. So this check collects what the
installer's two files give the component, renders the PINNED chart with that, and reads the two switches the program itself reads:
DRY_RUN and DRY_TEARDOWN must both be "true". What the templates write is covered by chart/tests/trial_reaper_trial_test.yaml.

    python3 .github/scripts/check-trial-reaper-reports-only.py              -> check the pinned chart
    python3 .github/scripts/check-trial-reaper-reports-only.py --self-test  -> offline cases, planted faults included
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

import yaml

NAME = "trial-reaper"
PINS = "chart/files/component-pins.yaml"
VALUES = "chart/values.yaml"
SCHEMA = "chart/values.schema.json"
SWITCHES = ("DRY_RUN", "DRY_TEARDOWN")
# The chart refuses a render without these two, and has no default for them. Neither is a switch.
NEEDED = {"trial": {"defaultPlan": "standard", "durationHours": 168}}


def merge(low, high):
    out = dict(low)
    for k, v in high.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def schema_defaults(node):
    """The values a schema node gives by itself: its own default, with the defaults of its properties underneath."""
    below = {}
    for k, sub in (node.get("properties") or {}).items():
        v = schema_defaults(sub)
        if v is not None:
            below[k] = v
    own = node.get("default")
    if isinstance(own, dict):
        return merge(below, own)
    if own is not None:
        return own
    return below or None


def installer_gives(values, schema):
    """What the component gets when an operator sets nothing."""
    node = schema["properties"]["componentValues"]["properties"][NAME]
    return merge(schema_defaults(node) or {}, (values.get("componentValues") or {}).get(NAME) or {})


def switches(docs):
    """{name: [values]} of the switches, from every container of every rendered Deployment."""
    seen = {}
    for d in docs:
        if not isinstance(d, dict) or d.get("kind") != "Deployment":
            continue
        for c in d["spec"]["template"]["spec"].get("containers") or []:
            for e in c.get("env") or []:
                if e.get("name") in SWITCHES:
                    seen.setdefault(e["name"], []).append(e.get("value"))
    return seen


def problems(seen):
    bad = []
    for s in SWITCHES:
        if not seen.get(s):
            bad.append("%s is in no rendered Deployment, so this check can't tell what the program would do" % s)
        elif any(v != "true" for v in seen[s]):
            bad.append("%s is %s: with the defaults alone the program would act, not report" % (s, seen[s]))
    return bad


def render(pin, given):
    with tempfile.TemporaryDirectory(prefix="reaper-") as tmp:
        r = subprocess.run(["helm", "pull", "%s/%s" % (pin["repo"], pin.get("chart") or NAME), "--version", str(pin["version"]),
                            "-d", tmp, "--untar"], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("helm pull failed: %s" % " ".join(r.stderr.split()))
        vf = os.path.join(tmp, "values-of-this-check.yaml")
        with open(vf, "w", encoding="utf-8") as f:
            yaml.safe_dump(merge(NEEDED, given), f)
        r = subprocess.run(["helm", "template", NAME, os.path.join(tmp, pin.get("chart") or NAME), "--kube-version", "1.36.0", "-f", vf],
                           capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("helm template failed: %s" % " ".join(r.stderr.split()))
        return list(yaml.safe_load_all(r.stdout))


def self_test():
    def dep(**env):
        return [{"kind": "Deployment", "spec": {"template": {"spec": {"containers": [
            {"env": [{"name": k, "value": v} for k, v in env.items()]}]}}}}]

    def schema(node):
        return {"properties": {"componentValues": {"properties": {NAME: node}}}}

    boolean = {"type": "boolean"}
    planted = {"type": "boolean", "default": False}
    cases = [
        ("both switches true: accepted", problems(switches(dep(DRY_RUN="true", DRY_TEARDOWN="true"))) == []),
        ("PLANTED: DRY_RUN false is refused", len(problems(switches(dep(DRY_RUN="false", DRY_TEARDOWN="true")))) == 1),
        ("PLANTED: DRY_TEARDOWN false is refused", len(problems(switches(dep(DRY_RUN="true", DRY_TEARDOWN="false")))) == 1),
        ("PLANTED: a render without the switches is refused", len(problems(switches(dep()))) == 2),
        ("nothing set anywhere gives nothing", installer_gives({}, schema({"properties": {"dryRun": boolean}})) == {}),
        ("PLANTED: dryRun false in values.yaml is seen",
         installer_gives({"componentValues": {NAME: {"dryRun": False}}}, schema({"properties": {"dryRun": boolean}})) == {"dryRun": False}),
        ("PLANTED: dryRun false as a schema default is seen",
         installer_gives({}, schema({"properties": {"dryRun": planted}})) == {"dryRun": False}),
        ("PLANTED: dryRun false in the default of the whole node is seen",
         installer_gives({}, schema({"properties": {"dryRun": boolean}, "default": {"dryRun": False}})) == {"dryRun": False}),
        ("a value in values.yaml wins over a schema default",
         installer_gives({"componentValues": {NAME: {"dryRun": True}}}, schema({"properties": {"dryRun": planted}})) == {"dryRun": True}),
    ]
    for label, ok in cases:
        print("%s  %s" % ("ok  " if ok else "FAIL", label))
    failed = sum(1 for _, ok in cases if not ok)
    print("self-test: %d case(s), %d failure(s)" % (len(cases), failed))
    return 1 if failed else 0


def main(argv):
    ap = argparse.ArgumentParser(prog="check-trial-reaper-reports-only.py", allow_abbrev=False,
                                 description="trial-reaper only reports by default. With no arguments, runs the gate.")
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    if ap.parse_args(argv).self_test:
        return self_test()
    with open(PINS, encoding="utf-8") as f:
        pin = [c for c in yaml.safe_load(f)["components"] if c["name"] == NAME]
    if len(pin) != 1:
        print("::error::check-trial-reaper-reports-only: %d pins named %s, expected one" % (len(pin), NAME))
        return 2
    with open(VALUES, encoding="utf-8") as f:
        values = yaml.safe_load(f)
    with open(SCHEMA, encoding="utf-8") as f:
        given = installer_gives(values, json.load(f))
    try:
        seen = switches(render(pin[0], given))
    except RuntimeError as e:
        print("::error::check-trial-reaper-reports-only: NOT CHECKED, %s" % e)
        return 2
    bad = problems(seen)
    for b in bad:
        print("::error::check-trial-reaper-reports-only: %s %s, given by the installer: %s. %s" % (NAME, pin[0]["version"], given, b))
    if not bad:
        print("check-trial-reaper-reports-only: OK, %s %s only reports with the installer's defaults: %s" % (NAME, pin[0]["version"], seen))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
