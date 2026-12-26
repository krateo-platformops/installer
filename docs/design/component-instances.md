---
type: Architecture
title: installer — N named instances per component
description: Design for installer#1932. A pin opts a component in with multiInstance; componentInstances.<component>[] = [{name, values}] adds extra composition CRs (own Helm release, own values) under the component's single CompositionDefinition. Why the node is generated, which derivations carry over, how removal works, and what the schema costs.
resource: oci://ghcr.io/krateo-platformops/charts/installer
tags: [design, componentInstances, multiInstance, schema]
timestamp: 2026-12-21T00:00:00Z
---

# N named instances per component

Design for installer#1932. First consumer: `git-provider-token` (a second, parent-only token with different GitHub App permissions next to the tenant-facing one).

## What it does

Today the installer emits exactly one composition CR per component: `metadata.name` and `krateo.io/release-name` are the component name, the spec is `componentValues.<component>` plus derivations. This adds **extra named instances** of an already-pinned component. All of them live under the component's single CompositionDefinition (core-provider supports any number of instances per CD; a second CD on the same chart+version would generate the same CRD and share one controller, so it buys nothing), and each is its own composition CR and Helm release with its own values.

The **primary instance is untouched**: same name, release name, namespace, spec and derivations. A cluster that declares no extra instances renders byte-identically (proof below).

## Values shape

```yaml
componentInstances:
  git-provider-token:
    - name: definitions            # unique within the component; DNS-1123 label
      values:                      # the SAME closed node as componentValues.git-provider-token
        tokenSecretName: definitions-token
        ...
```

A map keyed by component, each a list of `{name, values}`. Chosen over a flat list of `{component, name, values}` because the schema can then list exactly the opted-in components as closed properties (an unknown or non-opted-in component is refused by the schema, loudly, before any template runs), and the self-bootstrap merge patch can replace one component's list without touching another's. `maxItems: 8` per component, `x-kubernetes-list-type: map` keyed on `name` (a server-side-apply merge hint, not a uniqueness control: the template skips a later duplicate itself).

`values` is **not** merged with `componentValues.<component>`: an extra instance starts from nothing. The point of the feature is a different configuration (own Secret name, own permissions), and an implicit inheritance would make removing a leaf from the primary silently change every extra instance.

## The pin opt-in

`multiInstance: true` on the component's entry in `chart/files/component-pins.yaml`. It is **pin-owned**: it is not in the `components[]` override whitelist (a cluster cannot opt a component in) and it is stripped from the Installer CR by `inst.componentsPatchList` (as `namespace` and `readerGroups` are), so the CR of a cluster that never uses instances is unchanged. It is declared in `values.schema.json` `components[].items.properties` because `check-pin-fields` requires every pin-file field to be declared there.

git-provider-token and github-provider-kog-config opt in at their current pins. The `definitions` instance of git-provider-token needs chart >= 0.2.162; the pin is past that.

## The closed per-instance schema

`componentInstances` is a closed object (`additionalProperties: false`) whose properties are exactly the opted-in components. For each, `items.properties.values` is a copy of `properties.componentValues.properties.<component>`. The Installer CRD cannot hold `$ref` (crdgen compiles this file verbatim), so the node is inlined a second time.

Two hand-kept copies drift, and the drift is silent in one direction: a key declared under `componentValues` and absent under the instance node is pruned by the apiserver on the way into the Installer CR while the write reports success. So the copy is **generated**:

- `hack/component-instances-schema.py` reads the pins, and for every `multiInstance: true` pin writes the node into `chart/values.schema.json` (right after `componentValuesUnset`), including the name bound below.
- `hack/component-instances-schema.py --check` is the gate (`.github/workflows/check-component-instances.yaml`, no path filter): it fails when the committed schema is not byte-for-byte what the script writes. `--self-test` proves the gate detects a drifted copy, a dropped key, an opt-in with no `componentValues` node, and a wrong name bound.

Changing `componentValues.<component>` for an opted-in component therefore needs one more command, `python3 hack/component-instances-schema.py`, and the gate says so when it is forgotten.

## Naming

- Instance name: a DNS-1123 label, so lowercase letters, digits and `-`, starting and ending with a letter or a digit. The exact pattern is in `chart/values.schema.json`.
- Emitted CR **and** `krateo.io/release-name`: `<component>-<name>`.
- Helm's release-name limit is 53, so the instance name is at most `53 - len(component) - 1` characters. The generator writes that as the schema `maxLength` per component (34 for `git-provider-token`); the template repeats the check.
- Two kinds of refusal in `inst.componentInstances` (called from `compositions.yaml`, `withheld-components.yaml` and the fresh-install CR). The upgrade patch writes the Installer CR before the umbrella renders, and the CR's spec arrives as `.Values` on every later render, chart-inspector's included. A `fail` on state the CR can hold would therefore freeze the cluster in a way `helm rollback` cannot clear (the class documented in `inst.componentsYaml`). So:
  - **Skipped and reported, never failed**: an unknown component, a component that is not (or no longer) opted in, a `registerOnly` component, a name equal to another component's name or produced by another instance, and a **duplicate** name within a component (the first entry wins). The first four appear after the CR was written (a later pin, a later override). A duplicate is not rejected by the apiserver: `x-kubernetes-list-type: map` is a server-side-apply merge hint, not validation (measured on a live apiserver, PR #1239 / 0.3.726: a duplicate was accepted by both an RFC-7386 merge patch, the self-bootstrap's write path, and a full replace). No extra is emitted for a skipped one; the reason is reported inside `withheld.yaml` of `krateo-withheld-report` under `instances/<component>` and counted in `withheld`.
  - **Failed**: an invalid DNS-1123 name and a name over the Helm release-name limit. `pattern` and `maxLength` **are** enforced on CR writes (measured on the served CRD), so a CR cannot hold them; they can only come from a values file, where refusing is the point.
  - **Early refusal of a duplicate in a values file**: `self-bootstrap.yaml` calls the helper in strict mode and fails on a duplicate. It renders from the operator's values, never from the CR, so it cannot freeze a running cluster. `uniqueItems` is not used: on objects it compares whole items, so two entries with the same name and different `values` would pass.
- The schema is also the first door for an unknown or non-opted-in component in a values file.

## Emission gate and withheld reporting

An extra instance is emitted **inside the component's own emit block** in `compositions.yaml`, so it is governed by exactly the same `inst.emitDecision` as the primary: feature, `requiresApiGroups`, `requiresKinds`, deps, the served-tag choice at a version bump, and the reverse-dependency drain when the feature goes off. There is no second copy of the gate to drift.

`krateo-withheld-report` counts each extra instance in `declared` and, when the component is emitted, in `emitted`; when the component is withheld, a line `<component>-<name>: extra instance of <component>, withheld with it: <reason>` is added next to the component's own. Instances of a component whose feature is off get `instances/<component>: N instance(s) not emitted: feature off` in `withheld.yaml`, and skipped ones (above) their reason; both count in `withheld`. When any instance is declared, the always-present `summary` gains a trailing ` instances=<component>=<n>,...` showing how many the effective spec holds, so a values file that dropped the key while the CR still holds instances is visible in a read. **No top-level key is added**: the ConfigMap's reader contract is exactly `summary`, `note`, `withheld.yaml` and `ignored-overrides.yaml` (#1928/#1929), because the writer never removes a key that is sometimes absent. Putting the count in `summary` (rather than a new `instances.yaml` that would render `{}` for everyone) keeps the no-instance render byte-identical. Nothing changes when there are no instances.

## Which derivations apply to an extra instance

`$spec` for the primary is built in layers. For an extra instance:

| Layer | Primary | Extra instance |
| --- | --- | --- |
| Pin-driven and forced derivations before the `componentValues` merge (service exposure from `exposure.type`, `internalUrls` / `internalPorts`, `forcePath` / `forceOrClear` derivations) | yes | **yes**: `compositions.yaml` takes a `deepCopy` snapshot immediately before the merge and merges the instance's own values into it, destination first, so a forced leaf beats an instance value exactly as it beats `componentValues` for the primary |
| `componentValues.<component>` | merged | **no** (see above) |
| Derivations after the merge (fill-if-absent wiring, registryAuth image-pull injection, the agentgateway and kagent blocks) | yes | **no** |

Honest limit: git-provider-token, the component the unit tests use here, has no pre-merge derivation, so the unit tests can show the negative rows (nothing from `componentValues` or from a post-merge block reaches an extra instance, case 14) but not a forced leaf reaching one. The snapshot is structural, taken at one point, so the rule is a property of the code and does not depend on which component opts in. A component whose chart needs a post-merge derivation (for example private-image pull secrets) must not opt in until that derivation is extended to instances in its own PR.

## Removal

Removing an instance from the values removes it from the CR (below), the composition is no longer rendered, the cdc deletes that CR and core-provider uninstalls that one Helm release. Nothing else is touched: the primary, the other instances and the CompositionDefinition stay. This is deliberate and it deletes whatever that release owns, so remove an instance only when its objects (Secrets, ExternalSecrets, ...) are meant to go.

## Going back to a release without componentInstances

An older chart's schema has no `componentInstances`, and core-provider writes the Installer object through that version's
schema, so the apiserver **drops the key without an error**. The older release renders, the extra composition objects are no
longer in it, and each extra instance's Helm release is **uninstalled** with what it owns. The primary instances stay. Going up
again does not bring the instances back by itself: the values have to declare them again. So before going back, either set each
list to `[]` and see the releases go (the same result, at a moment you choose), or accept that going back removes them.
Measured on kind with core-provider 2.13.194, from this change to the release before it and back.

## Self-bootstrap

`components-patch.json` is applied as an RFC-7386 merge patch, so an omitted key is preserved, an object is merged key by key and an **array is replaced wholesale**.

- Fresh install: `componentInstances` is picked into the Installer CR next to `componentValues`. An absent key is omitted, so a cluster that declares none writes the same CR as before.
- Upgrade patch: `componentInstances` is sent **only when the values declare the key**. Declared, a component's list becomes the CR's list exactly: dropping an entry removes it. Removing the **last** instance is written `componentInstances: {git-provider-token: []}`; deleting the key instead is a no-op, because an omitted key is preserved. That is the same trade as `componentValuesUnset`, and it is what keeps the default render byte-identical (an always-present `{<component>: []}` would change every cluster's patch).
- A roll that does not mention `componentInstances` leaves the CR's instances alone (they survive a roll).
- `inst.componentInstances` also runs in `self-bootstrap.yaml`, so a bad instance refuses the install or upgrade at the umbrella instead of surfacing on the first reconcile of the CR.

## github-provider-kog-config and the kinds guard

github-provider-kog-config opts in as well. An instance renders one `<Kind>Configuration` per entry of its own `kinds` (chart default `[Repository, PullRequest]`), named by its own `configurationName`, so a second instance with `kinds: [CustomProperty]` and its own `configurationName` and `secretName` adds exactly one `CustomPropertyConfiguration` and collides with nothing the primary renders.

`definitions.yaml` refuses a `componentValues.github-provider-kog.kinds` list that omits a kind github-provider-kog-config renders a Configuration for. The same rule applies to the primary (its own `componentValues.github-provider-kog-config.kinds`, otherwise the chart default Repository and PullRequest, which is the check as it was) and to each instance (its own `kinds`, same default). An empty or UNSET list passes, because it means every kind is rendered.

## Schema-size budget

Measured with `.github/scripts/check-schema-size-budget.py` without and with `componentInstances` and the two opt-ins:

| Quantity | Without | With | Delta | Budget / limit |
| --- | --- | --- | --- | --- |
| Shipped (description-stripped) minified schema, wall 1 and wall 2 | 502,707 | 505,719 | +3,012 | wall 2 budget 600,000; wall 1 hard limit 1,048,576 |
| Dep-free packaged archive, wall 3 | 311,604 | 316,704 | +5,100 | 350,000 |

Each opted-in component costs about as much again as its `componentValues` node. Wall 3 is the closest one (about 90% used), so
opting in large components needs the budget conversation the gate's header describes, not a quiet bump.

## Zero change for existing clusters: the proof

`python3 hack/prove-render-identical.py --base <ref>` renders the base chart and this checkout over a matrix of values (chart defaults, `values-agent-only.yaml`, `features.gitProviderToken`, `features.portal` + `identityLifecycle`, both bootstrap modes) and byte-compares the output of `helm template`; two renders of the base are compared first so the few lines that embed freshly generated secrets are masked and counted rather than hand-waved. `helm template` disables `lookup`, so the lookup-gated emission path is covered by `hack/prove-render-identical-scenarios.yaml`: helm-unittest snapshots written by the **base** chart and verified by this checkout. A control against a base that really differs (a newer `origin/main` with pin moves) reports DIFFERS in five scenarios, so the instrument detects a difference.

## Operator notes

- Removing the last instance is written `componentInstances: {<component>: []}`. Deleting the key is a no-op (a merge patch preserves an omitted key), so the CR keeps its instances; the `instances=` part of the `summary` of `krateo-withheld-report` shows what the effective spec holds.
- A pin bump of an opted-in component that changes its `componentValues` node must regenerate the instance node: `python3 hack/component-instances-schema.py`. The `check-component-instances` gate fails loudly otherwise.
