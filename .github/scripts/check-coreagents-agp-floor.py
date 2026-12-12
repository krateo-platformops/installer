#!/usr/bin/env python3
"""Refuse a chart whose agent-gateway + per-user-RBAC + step-up combination sits on an
agentgateway-policies pin below the floor at which that combination works.

THE CONSTRAINT. Wherever features.agentGateway AND features.coreAgents are BOTH on and at least one
componentValues.gatedActions entry is in force, agentgateway-policies must be pinned at >= AGP_FLOOR.
Below it, a user who has completed a step-up is still refused when their call goes through the
agentiko hop.

WHY BOTH FLAGS. chart/templates/compositions.yaml derives
`$kagentRbacOn := and features.agentGateway features.coreAgents` and, on that condition, forces
kagent perUserRbac.enabled=true and kagentapp['kagent-tools'].enabled=false. perUserRbac is what
makes kagent-tools mount the hop kubeconfig and replay calls AS THE USER. With only agentGateway on
the hop is installed but nothing calls it, so the floor does not bite.

WHY THE FLOOR. Versions below it ignore `krateo:loa:2` and replay the session cert, whose O lacks
loa:2, so the gatedActions ValidatingAdmissionPolicy refuses the write.

"IN FORCE" for gatedActions means componentValues.gatedActions.enabled is true AND `actions` is
non-empty: templates/gated-actions.yaml renders nothing unless both hold.

Every PASS prints the arm that made it pass. Reads repo files only: no cluster, no network, no token.

    python3 .github/scripts/check-coreagents-agp-floor.py [--values F] [--pins F]
Exit 0 pass, 1 floor violated, 2 input unreadable.
"""
import argparse
import re
import sys

import yaml

# The agentgateway-policies version from which a step-up (krateo:loa:2) survives the agentiko hop.
# Below it the hop replays the session cert and the gatedActions policy refuses the write.
# THE ONLY PLACE THE FLOOR IS WRITTEN: a future bump is one edit here.
AGP_FLOOR = "0.8.14"
AGP_NAME = "agentgateway-policies"


def parse_version(v):
    """Semantic tuple of ints. '0.8.9' < '0.8.14' (a string compare gets this backwards).
    A pre-release/build suffix is dropped; a non-numeric version is an error, never a pass."""
    m = re.match(r"^v?(\d+(?:\.\d+)*)", str(v).strip())
    if not m:
        raise ValueError("unparseable version %r" % (v,))
    parts = [int(x) for x in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def pinned_version(pins):
    """The pins file may parse as a bare list OR as {components: [...]}; accept both."""
    comps = pins.get("components") if isinstance(pins, dict) else pins
    if not isinstance(comps, list):
        raise ValueError("pins file is neither a list nor a {components: list}")
    for c in comps:
        if isinstance(c, dict) and c.get("name") == AGP_NAME:
            return c.get("version")
    return None


def evaluate(values, pins):
    """Return (exit_code, message)."""
    feats = (values or {}).get("features") or {}
    ga = ((values or {}).get("componentValues") or {}).get("gatedActions") or {}
    if not feats.get("agentGateway"):
        return 0, "PASS: features.agentGateway is false, so the floor does not apply"
    if not feats.get("coreAgents"):
        return 0, "PASS: features.coreAgents is false, so the floor does not apply"
    if not (ga.get("enabled") and ga.get("actions")):
        return 0, "PASS: no gatedActions in force (disabled or empty), so the floor does not apply"
    ver = pinned_version(pins)
    # DOCUMENTED CHOICE: with both flags and gated actions on, an absent pin is a REFUSAL, not a pass.
    # agentGateway on means the chart expects the component; "cannot read the version" must not read
    # as "version is fine".
    if ver is None:
        return 1, "FAIL: %s is not in the pins but agentGateway+coreAgents+gatedActions are in force" % AGP_NAME
    if parse_version(ver) >= parse_version(AGP_FLOOR):
        return 0, "PASS: pinned %s %s >= floor %s" % (AGP_NAME, ver, AGP_FLOOR)
    return 1, ("FAIL: agentGateway, coreAgents and gatedActions are all in force but %s is pinned %s "
               "< floor %s; a step-up user is still refused through the agentiko hop"
               % (AGP_NAME, ver, AGP_FLOOR))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--values", default="chart/values.yaml")
    ap.add_argument("--pins", default="chart/files/component-pins.min.yaml")
    a = ap.parse_args()
    try:
        with open(a.values) as f:
            values = yaml.safe_load(f)
        with open(a.pins) as f:
            pins = yaml.safe_load(f)
        code, msg = evaluate(values, pins)
    except (OSError, ValueError, yaml.YAMLError) as e:
        print("ERROR: %s" % e)
        return 2
    print(msg)
    return code


if __name__ == "__main__":
    sys.exit(main())
