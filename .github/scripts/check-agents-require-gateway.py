#!/usr/bin/env python3
"""chart/values.schema.json: features carries the rule below, and kagent's controller node declares no `auth`
unless a rule on it or above it mentions `mode`."""
import json
import pathlib
import sys

SCHEMA = pathlib.Path("chart/values.schema.json")
MESSAGE = "agents require the agent gateway"
# The rule is evaluated against the EMPTY default object of `features` when the Installer definition is generated: every field read is guarded with has().
RULE = ("!(has(self.coreAgents) && self.coreAgents) || (has(self.agentGateway) && self.agentGateway) || "
        "(oldSelf.hasValue() && (has(oldSelf.value().coreAgents) && oldSelf.value().coreAgents) && "
        "!(has(oldSelf.value().agentGateway) && oldSelf.value().agentGateway))")


def walk_rules(node, path, found):
    if isinstance(node, dict):
        if "x-kubernetes-validations" in node:
            found.append((path, node["x-kubernetes-validations"]))
        for k, v in node.items():
            walk_rules(v, path + [k], found)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            walk_rules(v, path + [str(i)], found)


def main() -> int:
    schema = json.loads(SCHEMA.read_text())
    bad = 0

    feats = schema["properties"]["features"]
    rules = feats.get("x-kubernetes-validations") or []
    ok = [r for r in rules if r.get("message") == MESSAGE and r.get("optionalOldSelf") is True
          and r.get("rule") == RULE]
    if len(ok) != 1:
        print("::error::features must carry exactly one rule with the message %r (found %d)" % (MESSAGE, len(ok)))
        bad += 1

    kagent = schema["properties"]["componentValues"]["properties"]["kagent"]
    ctrl = kagent["properties"]["kagentapp"]["properties"]["controller"]
    if "auth" in (ctrl.get("properties") or {}):
        found = []
        walk_rules(kagent, ["componentValues", "kagent"], found)
        mentions = [p for p, rs in found if any("mode" in r.get("rule", "") for r in rs)]
        if not mentions:
            print("::error::kagent's controller declares `auth`: extend the features rule (%s)" % MESSAGE)
            bad += 1

    if bad:
        return 1
    print("check-agents-require-gateway: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
