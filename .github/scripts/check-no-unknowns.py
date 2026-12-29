#!/usr/bin/env python3
"""CI guard: chart/values.schema.json must never reintroduce a free-form / unknown-value escape.

The installer's values.schema.json is fed verbatim to core-provider's crdgen, which turns it into
the Installer CRD's OpenAPI v3 structural schema. Two constructs let arbitrary, untyped values through
and are FORBIDDEN here:

  * `additionalProperties: true`            — an open object accepting any key with any value. crdgen
                                              rewrites it to x-kubernetes-preserve-unknown-fields, so it
                                              is exactly as unbounded on the live CRD.
  * `x-kubernetes-preserve-unknown-fields`  — the k8s structural-schema escape hatch (any subtree).
  * AN IMPLICITLY-OPEN OBJECT              — `type: object` with NEITHER `properties` NOR
                                              `additionalProperties`. JSON Schema treats a missing
                                              `additionalProperties` as `true`, so this is exactly as
                                              unbounded as the first case, and crdgen emits
                                              x-kubernetes-preserve-unknown-fields for it. VERIFIED on
                                              krateo-057: the live Installer CRD's `core-provider` field
                                              reads type=object, properties=0,
                                              x-kubernetes-preserve-unknown-fields=True. The guard
                                              greps the two LITERAL forms and missed this shape
                                              entirely, so the docstring's old claim that "no free-form
                                              escapes remain anywhere" was false for 62 subtrees.

`componentValues` is a HAND-CURATED, deliberately fully-typed override surface (see its description):
every object is `additionalProperties: false` with enumerated, typed properties; open string maps use
`additionalProperties: {type: string}` (a typed value, allowed). Reintroducing any forbidden
construct silently reopens the surface — this guard fails the PR instead.

WHY THE IMPLICITLY-OPEN ONES ARE ALLOWLISTED RATHER THAN TYPED. Most are Kubernetes-native
structures — podSecurityContext, affinity, tolerations, probes, volumes, annotation maps. Mirroring
upstream's PodSpec surface here would be enormous and would DRIFT from the real API every k8s
release, which is a worse failure than an unbounded subtree an operator opted into. So the honest
position is: these holes are DECLARED, with a reason, and a NEW one fails the build. That converts
62 silent escapes into 62 reviewed ones, and it makes the docstring true. To expose a new override knob,
add it explicitly and typed; do not reach for a wildcard.

Structural (JSON-walk) check, not a text grep: prose in `description`/`title` that merely names these
constructs is ignored — only real schema keywords are inspected.
"""
import sys, json

SCHEMA = "chart/values.schema.json"

# Kubernetes-native structures whose full surface belongs to upstream, not to this schema. Matched
# on the LEAF NAME, so a new component reusing the same k8s structure is covered without an edit.
K8S_NATIVE_OPEN = {
    "affinity", "podSecurityContext", "securityContext", "containerSecurityContext",
    "livenessProbe", "readinessProbe", "startupProbe", "nodeSelector",
    "podAnnotations", "podLabels", "annotations", "labels",
    # A container's `resources` is a k8s ResourceRequirements object, the same kind of thing as
    # securityContext above. `resources` is ALSO in K8S_NATIVE_ARRAYS (RBAC rules[].resources is a
    # real array of strings); since #1638 the two uses no longer collide, because the ARRAYS list
    # only matches a node whose path ends in `/items`.
    "resources",
}
# RULE for opening a node of a component's own values (decided 2026-12-22). A node may be made open
# here, to save shipped schema, ONLY when the pinned chart's OWN schema is closed and typed at that
# node (named `properties` and `additionalProperties: false`). Then the chart refuses a typo at
# render, with the exact path (ChartRenderable=False / ValuesSchemaViolation on the component's
# composition; the Installer shows only the component's name). If the chart is open there too,
# nothing refuses a typo and it vanishes silently: type the node instead. A Kubernetes-native
# passthrough is a different case and lives in K8S_NATIVE_OPEN / DECLARED_OPEN with its own reason.
# The closed-in-the-chart half is VERIFIED against the published chart, every run, by
# check-open-verified-against-chart.py (table OPEN_OVER_CLOSED_CHART): add the path there too.
# Open objects that are NOT k8s-native and are deliberate. Each needs a reason, because an entry
# here is a reviewed decision to accept an unbounded subtree on the live CRD.
DECLARED_OPEN = {
    "/properties/componentValues/properties/agentgateway-policies/properties/pamHop/properties/recording":
        "agentgateway-policies pamHop.recording: open on purpose, the chart's own schema is closed and typed there and refuses a mistake at render "
        "with its path; verified against the pinned chart by check-open-verified-against-chart. Path-exact",
    "/properties/componentValues/properties/agentgateway-policies/properties/externalProviders":
        "agentgateway-policies externalProviders: open on purpose, the chart's own schema is closed and typed there and refuses a mistake at render "
        "with its path; verified against the pinned chart by check-open-verified-against-chart. Path-exact",
    "/properties/componentValues/properties/agentgateway-policies/properties/sessionReplay":
        "agentgateway-policies sessionReplay: open on purpose, the chart's own schema is closed and typed there and refuses a mistake at render "
        "with its path; verified against the pinned chart by check-open-verified-against-chart. Path-exact",
    "/properties/componentValues/properties/kagent/properties/postgres":
        "kagent postgres: open on purpose, the chart's own schema is closed and typed there and refuses a mistake at render "
        "with its path; verified against the pinned chart by check-open-verified-against-chart. Path-exact",
    "/properties/componentValues/properties/krateo-observability/properties/clickstack/properties/clickhouse/properties/cluster/properties/spec/properties/settings/properties/extraConfig":
        "krateo-observability clickstack.clickhouse.cluster.spec.settings.extraConfig: vendor passthrough. The "
        "ClickHouse operator takes any config file name here and merges each one into the server's config "
        "directory, so a list of names would drop valid settings. The literal x-kubernetes-preserve-unknown-fields "
        "is needed because the node also has a declared property (send_crash_reports): without the literal, the "
        "cluster would prune every key that is not declared. All enclosing objects (componentValues, "
        "krateo-observability, clickstack, clickhouse, cluster, spec, settings) stay closed. Path-exact. Delete "
        "this entry if the chart ever types the node",
    "/properties/componentValues/properties/identity-lifecycle/properties/accessRequest/properties/hubspot":
        "identity-lifecycle accessRequest.hubspot: the node has to stay and stay open. The chart refuses an "
        "active old block with a message that names the new keys (accessRequest.crm.*). If the installer closed "
        "or dropped the node, the API server would prune the block silently, the refusal would never fire, and a "
        "configured CRM copy would vanish without a word. Path-exact",
    "/properties/componentValues/properties/otel-collector-export/properties/networkPolicy/properties/peers/items/properties/podSelector/properties/matchLabels":
        "otel-collector-export networkPolicy.peers[].podSelector.matchLabels: a Kubernetes "
        "LabelSelector matchLabels map. The chart's own schema leaves peers[] items fully open "
        "and gives matchLabels no type, so this node mirrors that and does not add a stricter "
        "one: a mirror that refuses what the chart accepts moves the failure from the component "
        "to admission. Path-exact, not a name match",
    "/properties/componentValues/properties/agentgateway-policies/properties/realtimeRelayHop/properties/networkPolicy/properties/extraAllowedFrom/items":
        "agentgateway-policies realtimeRelayHop.networkPolicy.extraAllowedFrom: each element is a "
        "Kubernetes networking/v1 NetworkPolicyPeer, spliced verbatim by the chart. Typing it here "
        "would re-declare a Kubernetes API type and reject valid values. Path-exact, not a name "
        "match (#1638)",
    "/properties/componentValues/properties/agentgateway-policies/properties/pamHop/properties/networkPolicy/properties/extraAllowedFrom/items":
        "agentgateway-policies pamHop.networkPolicy.extraAllowedFrom: each element is a "
        "Kubernetes networking/v1 NetworkPolicyPeer, spliced verbatim by the chart. Typing it here "
        "would re-declare a Kubernetes API type and reject valid values. Path-exact, not a name "
        "match; same reasoning as realtimeRelayHop.networkPolicy.extraAllowedFrom",
    "/properties/componentValues/properties/restore-check/properties/networkPolicy/properties/keycloak/properties/storePeers/items":
        "restore-check networkPolicy.keycloak.storePeers: each element is a Kubernetes networking/v1 NetworkPolicyPeer, "
        "spliced verbatim by the chart, whose own schema leaves the items open. Typing it here would re-declare a "
        "Kubernetes API type and reject valid values. Path-exact, not a name match",
    "/properties/componentValues/properties/restore-check/properties/networkPolicy/properties/keycloak/properties/livePeers/items":
        "restore-check networkPolicy.keycloak.livePeers: same as storePeers, a NetworkPolicyPeer spliced verbatim by the "
        "chart, whose own schema leaves the items open. Path-exact, not a name match",
    "/properties/core-provider":
        "bootstrap subchart passthrough — core-provider's own values surface, not ours to enumerate",
    "/properties/core-provider-crds":
        "bootstrap subchart passthrough — the CRD chart's own values surface",
    "/properties/componentValues/properties/krateo-autopilot":
        "RETIRED-COMPONENT DRAIN WINDOW, temporary. The component was unpinned by 0.3.606 (#849) "
        "and its real 404-line node deleted in the same commit, which made the render fail closed "
        "for any cluster whose CR still set the key (componentValues is additionalProperties:false) "
        "-- krateo-demo did, so its catch-up roll would have been refused. The key is re-declared "
        "OPEN rather than typed because the point is to accept whatever a live CR already holds, "
        "which no longer has a maintained shape; typing it would mean restoring 404 lines of schema "
        "for a component that has no pin and therefore no release to read it. Being open, crdgen "
        "emits x-kubernetes-preserve-unknown-fields, so the contents are PRESERVED, not pruned: the "
        "key does not drain by itself and removing it is an explicit step (a CR merge patch setting "
        "componentValues.krateo-autopilot: null, or deleting this entry once no CR carries it). "
        "Delete this entry together with the schema node and the files/retired-components.yaml line; "
        "check-retired-components.py enforces the pairing",
    "/properties/core-provider/properties/resources":
        "core-provider CONTROLLER resources -- the subchart's own k8s ResourceRequirements. Open "
        "so a CHILD Installer CR can carry it: the HOST receives core-provider.* as a Chart.yaml "
        "dependency key that never passes this CRD, but a child's CR IS validated by it, and an "
        "undeclared key there is pruned SILENTLY while the write reports success. Listed here "
        "explicitly even though the `resources` leaf also matches K8S_NATIVE_OPEN: the per-node "
        "entry records this node's own decision (an earlier version of this note worked around a "
        "name collision with K8S_NATIVE_ARRAYS, fixed in #1638). check-required-open.py "
        "enforces the opposite direction -- that these two stay OPEN",
    "/properties/core-provider/properties/chartInspector/properties/resources":
        "core-provider CHART-INSPECTOR resources, same reasoning. This is the one a child needs "
        "most: chartInspector's CPU request is what blocked tenant scheduling on krateo-demo, and "
        "a child that cannot set it inherits the chart default",
    "/properties/components/items/properties/statusDataTemplate/items/properties/schema":
        "pass-through of CompositionDefinition spec.statusDataTemplate[].schema, which the live "
        "core.krateo.io/v1alpha1 CRD declares as a free-form object holding an arbitrary JSON Schema "
        "fragment. It MUST be open: a typed or closed node would make the Installer CRD prune the "
        "fragment's inner content and deliver an empty object while reporting success. crdgen emits "
        "x-kubernetes-preserve-unknown-fields for it, so the content is preserved",
    "/properties/componentValues/properties/agentgateway-policies/properties/guardrails/properties/bedrockGuardrails/properties/auth/properties/aws/properties/assumeRole":
        "STS AssumeRole settings, passed through verbatim to the AWS SDK (mutually exclusive with "
        "secretRef). A vendor passthrough, not a k8s-native structure and not an array: a reviewed "
        "decision. (It sat in K8S_NATIVE_ARRAYS only through the name collision fixed in #1638.)",
    "/properties/componentValues/properties/agentgateway-policies/properties/llm/properties/bedrock/properties/auth/properties/aws/properties/assumeRole":
        "STS AssumeRole settings, same passthrough as guardrails.bedrockGuardrails.auth.aws.assumeRole.",
    "/properties/componentValues/properties/agentgateway-policies/properties/costCatalog/properties/overrides":
        "per-model price overrides; the KEYS are model names, so there is no fixed set to enumerate",
    "/properties/componentValues/properties/agentgateway-policies/properties/gateway/properties/parameters/properties/deployment":
        "agentgateway's own Deployment override block, owned by that chart",
    "/properties/componentValues/properties/agentgateway-policies/properties/gateway/properties/parameters/properties/service":
        "agentgateway's own Service override block, owned by that chart",
    "/properties/componentValues/properties/kyverno/properties/kyverno":
        "BLUEPRINT-WRAPPER PASSTHROUGH, and the open node is the point rather than an omission. "
        "krateo-blueprints/kyverno is a thin wrapper whose single top-level values key is `kyverno`, "
        "under which sits UPSTREAM Kyverno's entire values surface -- measured on 3.9.4: the wrapper "
        "offers exactly one top-level key and `global` lives one level down, inside the subchart. "
        "Enumerating that subtree would mean mirroring a third-party chart's values into this schema "
        "and re-mirroring it on every upstream bump, which is the coupling the other subchart "
        "passthroughs above are open to avoid. "
        "WHAT IT IS FOR: Diego ruled 2026-11-17 that the wrapper carries the 18 extraResources RBAC "
        "rules as DEFAULTS (shipped in 3.9.4, byte-equal to krateo-platformops/saas's "
        "policies/kyverno/kyverno-values.yaml) and the schema takes the TUNING. Without this node "
        "componentValues.kyverno was undeclared entirely, so an operator tuning those rules would "
        "have had the key PRUNED silently by the Installer CRD and seen success with no effect -- "
        "which is how four values keys were lost in one day. "
        "BOUNDED WHERE IT MATTERS: the enclosing componentValues.kyverno IS closed "
        "(additionalProperties: false, one key), so only this one subtree is open, and crdgen's "
        "x-kubernetes-preserve-unknown-fields on it means a live CR's contents are preserved rather "
        "than pruned -- which is the behaviour an adoption needs. "
        "Delete this entry if the wrapper ever gains a typed values schema worth mirroring.",
    "/properties/componentValues/properties/krateo-secret-stores/properties/stores/items/properties/provider/additionalProperties":
        "VENDOR PASSTHROUGH, the open node is the point. krateo-secret-stores 0.9.0 takes `provider` as ONE generic "
        "key (the External Secrets Operator provider name) whose value is that provider's spec exactly as ESO "
        "declares it, passed verbatim to ClusterSecretStore spec.provider. The chart enumerates no provider and "
        "this schema must not either: typing one would re-declare ESO's API and prune or refuse every provider "
        "but the one typed. The literal x-kubernetes-preserve-unknown-fields is allowed ONLY at a DECLARED_OPEN "
        "path, so that nothing below it is pruned. The enclosing provider object is bounded (exactly one key) and "
        "the store itself is closed (name, provider, conditions). Delete this entry if the chart ever types the node.",
    "/properties/componentValues/properties/child-platform-profile/properties/vcluster":
        "VENDOR PASSTHROUGH, the open node is the point. child-platform-profile's `vcluster` is the "
        "loft/vcluster chart's own values (controlPlane, sync, experimental, ...), spread by the "
        "selfservice-krateo blueprint onto each child's Vcluster CR; the chart's own schema declares it "
        "free-form for the same reason. Enumerating a third-party chart's values here would drift on "
        "every upstream bump. The enclosing componentValues.child-platform-profile IS closed "
        "(additionalProperties: false), so only this subtree is open, and crdgen's "
        "x-kubernetes-preserve-unknown-fields on it means a live CR's contents are preserved, not pruned. "
        "Delete this entry if the chart ever types the node.",
}

# The nine guardrail classes of agentgateway-policies guardrails.regex. Each class is an open object here
# on purpose: the chart's own values.schema.json validates INSIDE a class (action, enabled, matches, request,
# response, builtins) and refuses a wrong key or value at render, naming the exact path, while declaring the
# same ~1.2 KB block nine times in this schema costs about 10 KB of the shipped-schema budget (the Installer
# CRD carries it once per served version). The class NAMES and the parent `regex` stay declared and closed, so
# an unknown class name is still pruned. Path-exact, not a name match. The price: a typo INSIDE a class is not
# caught by the Installer CRD and reaches the chart, which refuses it loudly on the child Composition.
GUARDRAIL_CLASSES = ("pii", "secrets", "companyData", "promptInjection", "jailbreak", "systemPromptLeak",
                     "encodingEvasion", "harmfulContent", "selfHarmAndHate")
DECLARED_OPEN.update({
    "/properties/componentValues/properties/agentgateway-policies/properties/guardrails/properties/regex/properties/" + c:
        "agentgateway-policies guardrails.regex." + c + ": open on purpose, the chart's own schema validates inside the "
        "class and refuses a mistake at render with its path; declaring the block here nine times costs about 10 KB of "
        "the shipped-schema budget. The class name stays declared, so an unknown class is still pruned. Path-exact"
    for c in GUARDRAIL_CLASSES})
# An open object under one of these ARRAY paths is a k8s-native list element (volumes, tolerations,
# imagePullSecrets, env, listeners, tls): same reasoning as K8S_NATIVE_OPEN.
K8S_NATIVE_ARRAYS = {
    "volumes", "volumeMounts", "tolerations", "imagePullSecrets", "env", "listeners", "tls",
    "extraRequestGuards", "extraResponseGuards", "forwardHeaderMatches", "resources",
    # cmp-usage-collector `extraEnv`: each element is a Kubernetes core/v1 EnvVar (name plus
    # value or valueFrom), spliced verbatim into the container env by the chart. Typing it here
    # would re-declare a Kubernetes API type and reject valid valueFrom sources; same reasoning
    # as the existing `env` entry.
    "extraEnv",
}

violations = []  # (json-path, message)
undeclared_open = []

def walk(node, path):
    if isinstance(node, dict):
        # An object with neither `properties` nor `additionalProperties` is open by JSON Schema
        # default. Detect it, then decide: k8s-native or explicitly declared is fine, anything
        # else is a new hole and fails.
        if (node.get("type") == "object"
                and not node.get("properties")
                and "additionalProperties" not in node):
            # Paths are JSON-pointer style: /properties/componentValues/properties/foo/items.
            # So the identifying name is the last NON-structural segment — skipping `properties`
            # and `items`, which are keywords rather than field names. Getting this wrong is why
            # the first version of this check matched nothing: it split on "." against a
            # slash-separated path, so every allowlist entry silently missed.
            segs = [s for s in path.split("/") if s and s not in ("properties", "items")]
            leaf = segs[-1] if segs else ""
            # K8S_NATIVE_ARRAYS holds ARRAY names, so it may only match a node that is really an
            # array element: the node's own path ends in `/items`. A bare name match (the old
            # test) allowlisted any open OBJECT that merely shared a name with an array --
            # e.g. an object called `resources`, `env` or `tls` -- with no reviewer decision
            # (#1638). Such an object must now be listed in DECLARED_OPEN.
            is_array_element = path.endswith("/items")
            if not (leaf in K8S_NATIVE_OPEN
                    or (is_array_element and leaf in K8S_NATIVE_ARRAYS)
                    or path in DECLARED_OPEN):
                undeclared_open.append(path or "<root>")
        if node.get("additionalProperties") is True:
            violations.append((path or "<root>", "additionalProperties: true (use additionalProperties: false + typed properties, or a typed map)"))
        for k, v in node.items():
            if k == "x-kubernetes-preserve-unknown-fields" and v is True and path not in DECLARED_OPEN:
                violations.append((path or "<root>", "x-kubernetes-preserve-unknown-fields: true (type the subtree explicitly)"))
            # `additionalProperties` is a keyword whose value is a schema (or bool) — recurse into it
            # under a readable path; every other key recurses normally.
            walk(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            walk(v, f"{path}[{i}]")

def main():
    try:
        schema = json.load(open(SCHEMA))
    except FileNotFoundError:
        print(f"::error::{SCHEMA} not found (run from the installer repo root)")
        return 1
    except json.JSONDecodeError as e:
        print(f"::error::{SCHEMA} is not valid JSON: {e}")
        return 1

    walk(schema, "")

    if violations:
        print(f"::error::{SCHEMA} reintroduced {len(violations)} unknown-value escape(s) — the schema must stay fully typed:")
        for path, msg in violations:
            print(f"  {path}: {msg}")
        return 1
    if undeclared_open:
        print("::error::check-no-unknowns: object(s) open by JSON Schema DEFAULT — `type: object` with "
              "neither `properties` nor `additionalProperties`. crdgen emits "
              "x-kubernetes-preserve-unknown-fields for these, so they are as unbounded on the live "
              "CRD as `additionalProperties: true`:")
        for p in undeclared_open:
            print(f"  {p}")
        print("Either type the subtree, or — if it is a Kubernetes-native structure or a deliberate "
              "passthrough — add it to K8S_NATIVE_OPEN / K8S_NATIVE_ARRAYS / DECLARED_OPEN with a "
              "reason. An entry there is a reviewed decision; silence is not.")
        return 1
    print(f"check-no-unknowns: OK — {SCHEMA} has no additionalProperties:true, no "
          f"preserve-unknown-fields, and no UNDECLARED implicitly-open object "
          f"({len(K8S_NATIVE_OPEN)} k8s-native names + {len(K8S_NATIVE_ARRAYS)} array names + "
          f"{len(DECLARED_OPEN)} declared exceptions are allowed by name)")
    return 0

if __name__ == "__main__":
    sys.exit(main())
