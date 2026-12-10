#!/usr/bin/env python3
"""Guard for the derived openstack-capabilities portalVisibility.groups (compositions.yaml).

compositions.yaml writes spec.portalVisibility.groups on the openstack-capabilities Composition.
The structural CRD PRUNES a field the pinned chart's schema does not declare, with kubectl
reporting success. So this gate fails unless the PINNED chart declares exactly the shape the
template writes:
  1. the pin is >= 0.3.76 (0.3.48 has no portalVisibility; the field would vanish silently);
  2. the chart's values.schema.json portalVisibility node has properties exactly
     {enabled, groups, namespace}, additionalProperties false, and groups is an array with
     minItems 1 / uniqueItems true of non-empty strings;
  3. the template still writes that exact path.
Set OSC_CHART_DIR to an already-pulled chart directory to skip `helm pull` (self-test).
"""
import glob, json, os, re, subprocess, sys, tempfile
import yaml

FLOOR = (0, 3, 76)
root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
pins = yaml.safe_load(open(os.path.join(root, "chart/files/component-pins.min.yaml")))["components"]
pin = next(c for c in pins if c["name"] == "openstack-capabilities")
ver = str(pin["version"])
m = re.match(r"^(\d+)\.(\d+)\.(\d+)", ver)
errs = []
if not m or tuple(int(x) for x in m.groups()) < FLOOR:
    errs.append(f"openstack-capabilities is pinned at {ver}; portalVisibility needs >= 0.3.76 "
                "(absent from the schema below that, so the derived field would be silently pruned)")

tpl = open(os.path.join(root, "chart/templates/compositions.yaml")).read()
if '(list "portalVisibility" "groups")' not in tpl:
    errs.append('compositions.yaml no longer writes (list "portalVisibility" "groups")')

d = os.environ.get("OSC_CHART_DIR")
if not d and not errs:
    d = tempfile.mkdtemp()
    r = subprocess.run(["helm", "pull", f"{pin['repo']}/{pin.get('chart', pin['name'])}",
                        "--version", ver, "--untar", "--untardir", d], capture_output=True, text=True)
    if r.returncode:
        errs.append(f"helm pull failed: {r.stderr.strip()}")
    d = os.path.join(d, pin.get("chart", pin["name"]))
if d and os.path.isdir(d):
    node = json.load(open(os.path.join(d, "values.schema.json")))["properties"].get("portalVisibility")
    if node is None:
        errs.append("chart schema declares no portalVisibility")
    else:
        if sorted(node.get("properties", {})) != ["enabled", "groups", "namespace"]:
            errs.append(f"portalVisibility props are {sorted(node.get('properties', {}))}, want [enabled, groups, namespace]")
        if node.get("additionalProperties") is not False:
            errs.append("portalVisibility.additionalProperties is not false")
        g = node.get("properties", {}).get("groups", {})
        if not (g.get("type") == "array" and g.get("minItems") == 1 and g.get("uniqueItems") is True
                and g.get("items", {}).get("type") == "string" and g.get("items", {}).get("minLength") == 1):
            errs.append(f"groups shape changed: {g}")
for e in errs:
    print("::error::" + e)
print("check-openstack-portalvisibility:", "FAIL" if errs else f"ok (pin {ver})")
sys.exit(1 if errs else 0)
