---
type: API
title: installer — API
description: The contract the chart creates — the generated Installer CRD (crdgen from values.schema.json), the CompositionDefinitions and Compositions it emits, and component-pins.yaml as the version source of truth.
resource: installers.composition.krateo.io
tags: [crd, compositiondefinition, composition, pins]
timestamp: 2026-08-20T00:00:00Z
---

# API

This repo ships no code and serves no HTTP endpoint. Its API is the set of Kubernetes
objects the chart creates and the CRD the engine generates *from* it.

## The `Installer` CRD — generated, not authored

There is no CRD manifest in this repo. When the self-bootstrap hook registers the
`installer` CompositionDefinition (pointing at this same OCI chart —
[`self-bootstrap.yaml`](../chart/templates/self-bootstrap.yaml)), **core-provider
generates the CRD from the chart itself**:

- **Schema** — crdgen converts [`chart/values.schema.json`](../chart/values.schema.json)
  into the CRD's OpenAPI schema. The values contract *is* the CR spec contract: every
  key in [configuration](./configuration.md), strictly typed
  (`additionalProperties: false`), including the per-component `componentValues`
  sub-schemas imported from each pinned component chart's own schema. Schema defaults
  are applied by the apiserver to the CR, so an omitted key gets the schema default.
- **Kind** — PascalCase of the chart name: `installer` → `Installer`.
- **Group / version** — `composition.krateo.io` / `v<chart-version, dots→dashes>`
  (`inst.apiVersion` in [`_helpers.tpl`](../chart/templates/_helpers.tpl)): chart
  `0.3.11` serves `composition.krateo.io/v0-3-11`. **Every chart release is a new
  served version** — the GVK migration mechanics are in
  [release](./release.md#what-a-version-bump-means-downstream).

The one `Installer` CR (`installer`, in `namespaces.krateo`) is applied by the
bootstrap hook with this release's values as its spec (bootstrap flags forced off,
`components` injected from the pins file) and the Helm release name pinned via the
`krateo.io/release-name: krateo` label. It is the **runtime source of truth**: the
engine re-renders the umbrella from its spec on every reconcile, and upgrades
merge-patch only the chart-managed keys onto it ([usage](./usage.md#upgrade)).

## Emitted: CompositionDefinitions (Pass A)

One per gated component ([`definitions.yaml`](../chart/templates/definitions.yaml)),
named after the component, labeled `krateo.io/tier: <tier>`:

```yaml
apiVersion: core.krateo.io/v1alpha1
kind: CompositionDefinition
metadata:
  name: snowplow
  namespace: krateo-system
  labels:
    krateo.io/tier: platform
spec:
  chart:
    url: oci://ghcr.io/krateo-platformops/charts/snowplow
    version: "1.9.0"
```

`url` is `<ociRepo|component repo override>/<chart|name>`; `registryAuth` adds
`spec.chart.credentials` / `insecureSkipVerifyTLS` (`inst.chartExtras`). For each CD,
core-provider generates that component's own CRD (again from *that* chart's
`values.schema.json` — same pipeline as the Installer's) and deploys its cdc.
`app.kubernetes.io/managed-by` is deliberately not set: helm forces it to `Helm` at
apply time, so a chart-set value would never converge and would churn a revision every
reconcile.

## Emitted: Compositions (Pass B)

One CR per component whose gates pass, at that component's own served version:

```yaml
apiVersion: composition.krateo.io/v1-9-0
kind: Snowplow
metadata:
  name: snowplow
  namespace: krateo-system
  labels:
    krateo.io/tier: platform
    krateo.io/release-name: snowplow
spec:
  # installer-computed wiring + the componentValues.snowplow deep-merge
  service:
    type: LoadBalancer
```

The `krateo.io/release-name: <name>` label pins the cdc's Helm release name to the
stable component name (instead of `<name>-<hash(UID)>`), so a delete+recreate of the
CR adopts the existing release instead of colliding on pinned resources. The spec is
the render-time wiring described in [configuration](./configuration.md) (exposure,
frontend config, model injection, HITL, `extraAgents`) merged with
`componentValues.<name>`.

## `component-pins.yaml` — the version source of truth

[`chart/files/component-pins.yaml`](../chart/files/component-pins.yaml) is the
tested-together component set: for each component its `name`, `kind`, `chart`,
`version`, `deps`, `tier` (`platform` | `observability` | `catalog`), `feature` gate,
optional `repo` override and the wiring flags (`expose`/`exposePort`/`svcMatch`,
`configKeys`, `consumer`, `frontendConfigEnv`, `agent`, `modelOwner`, `orchestrator`,
`requireApproval`). Which ModelConfig each agent runs on is NOT a pin — it is operator policy in
`values.yaml` under `componentValues.<agent>.modelConfig.name`. It is **chart content**, sourced via `.Files.Get`
(`inst.componentsYaml`) — not values — so it is immune to
`helm upgrade --reuse-values` and a chart bump always propagates its pins.

The DAG at a glance (38 components): the `platform` tier
(`authn`/`snowplow`/`frontend` chain + `portal`, `krateo-helm-render-service`,
`oasgen-provider`, the four `*-crd` charts), the `observability` tier gated on
`portal` (clickhouse/mongodb operators → `krateo-observability` → OTel collectors,
`krateo-sse-proxy`) and the agent tiers gated on `coreAgents`/`specialistAgents`
(`kagent-crds` → `kagent` → `repo-mcp-server` → `installer-agent` + `krateo-autopilot` +
`incident-agent`, the five specialists + `clickhouse-mcp-server`, all pinned to the private
`oci://ghcr.io/krateo-agentiko/charts`). `repo-mcp-server` is the fleet's single grounding server
and a pinned component in its own right, ordered before every agent that reads through it.

Two `.Values.components` interactions (validated by name against the pins,
[`_helpers.tpl`](../chart/templates/_helpers.tpl)):

- **Version override** — an entry whose `name` matches a pinned component may override
  only `version`; it flows through Pass A (CD `spec.chart.version`) *and* Pass B (the
  instance apiVersion) in lockstep, so a live single-component bump via the Installer
  CR never skews served versions.
- **Pool override** — an entry whose `name` matches a pinned component may set `pool` to
  move its CompositionDefinition into that shared cdc (`spec.controller.pool`) instead of a
  dedicated controller. Dropping the entry on the next `helm upgrade` returns it to the pin's
  value. A pool's size is `core-provider.cdc.pool.default`/`overrides`. By default the pins put
  the page charts in `pages`, the CRD-only charts in `crds` and the platform components in
  `platform`; kyverno and the installer's own definition keep dedicated controllers.
- **Exposure override** — `expose: false` on a component that has a public address takes that address
  away. It can't be used the other way round. See [below](#take-the-public-address-of-one-component-away).
- **Catalog append** — an unknown `name` is accepted only with `registerOnly: true`
  (+ `tier: catalog`): a blueprint registered for the portal catalog but never
  auto-emitted. Anything else fails the render loudly — a typo'd component name would
  otherwise silently register a dead CompositionDefinition.
- **Blueprint namespace** — a catalog append may also set `namespace` (convention
  `krateo-bp-<name>`) to place its CompositionDefinition there instead of
  `namespaces.krateo`, and `readerGroups` to let those groups see it on the Blueprints
  page: the installer emits the namespace (kept on uninstall) and a namespaced `Role`
  (never a ClusterRole) reading `compositiondefinitions`, bound to each group. A
  blueprint's namespace is its visibility scope (portal#261). Only the definition moves:
  registerOnly emits no Composition, so nothing is stranded in `namespaces.krateo`.
  Each blueprint gets its own Role and RoleBinding, named `<name>-blueprint-readers`. Groups of blueprints that share a namespace see each other's definitions; use a namespace of its own for each blueprint to keep them apart.
  `readerGroups` without a blueprint `namespace` fails the render, because a reader Role
  in `namespaces.krateo` would expose every platform definition; so does either key on a
  pinned component. Moving a definition that already has instances is a
  create-then-delete inside one helm upgrade, which is safe only with core-provider's
  one-controller-per-version hand-over (core-provider#203).

### Take the public address of one component away

```yaml
components:
  - name: krateo-sse-proxy
    expose: false
```

The route, the listener and the name in the certificate of this component are no longer written, and its
Service is set to `ClusterIP`, in every exposure type. All other addresses stay as they are; the shared
certificate is issued again without the name. Take the line out and the address comes back. `expose: true`
changes nothing: a component without a public address is named in the `krateo-withheld-report` ConfigMap as
ignored. `expose: false` on a component without a public address does nothing, and isn't reported. Inside the
cluster the Service answers as before.

What people lose, depending on the component:

- **authn:** nobody can sign in to the portal from outside. Existing sessions go on until they expire.
- **snowplow:** the portal opens, but its pages stay empty.
- **keycloak:** every sign-in through Keycloak stops, also on other platforms that use it, and so do its
  account pages and the links in its e-mails. authn reads Keycloak's settings at its public address, so this
  sign-in stops inside the cluster too. Hosts in `exposure.additionalRealmHosts` stay public: take them out as well.
- **frontend:** the portal has no public address.
- **krateo-sse-proxy:** the portal shows no live notifications.
- **identity-lifecycle:** people can't send access requests through the installer's address. A route the
  component writes itself is not touched.

An `Ingress` you switched on for the component, or a route you made yourself, isn't touched either. In path
mode, a `platformRoutes` list you wrote by hand is used as it is.
