---
type: Configuration
title: installer — configuration
description: The whole values surface — feature gates, the exposure model (LoadBalancer/NodePort lookups), componentValues deep-merge, registryAuth, the three LLM paths (vertexAI / localModel / Gemini API key), git-provider SCM publishing, hitlApproval and the bootstrap switch — with the render-time mechanics behind each.
resource: oci://ghcr.io/krateo-platformops/charts/installer
tags: [configuration, values, exposure, features]
timestamp: 2026-08-20T00:00:00Z
---

# Configuration

Ground truth: [`chart/values.yaml`](../chart/values.yaml) (defaults + design notes) and
[`chart/values.schema.json`](../chart/values.schema.json) (the typed contract —
`additionalProperties: false` at every level, and the source the `Installer` CRD is
generated from, see [api](./api.md)). Everything here is also the **spec of the live
Installer CR**: after bootstrap, you set these keys by patching the CR, not by
`helm upgrade` ([usage](./usage.md#day-2-edit-the-installer-cr-not-the-components)).

## Which keys a values file reaches the CR with

`helm install -f values.yaml` writes the Installer CR from these values; every top-level key a composition
render reads is carried onto it: `ociRepo`, `installDefinitions`, `namespaces`, `exposure`, `features`,
`vertexAI`, `hitlApproval`, `componentValues`, `registryAuth`, `internalTls`, `adminsGroups`, `authn`,
`externalDns`, `groupsFullPath`, `groupsFullPathTransition`, `localModel` and `selfservicePlatform`
(plus `components` from the pins file and `bootstrap`, always off). Before installer#1187 the last seven
were accepted and silently dropped on a fresh install. `componentValuesUnset` and `valuesOwnedFeatures`
are not carried: only the upgrade patch reads them. `helm upgrade` is narrower: its patch carries only
`components`, `componentValues`, `exposure`, `vertexAI`, `registryAuth`, `hitlApproval`, `internalTls` (when
set) and the `features` named in `valuesOwnedFeatures`. Any other key changed in a values file on an upgrade
changes nothing on a running cluster; patch the live CR. The CI guard `check-self-cr-carries-keys` fails a
new top-level schema key that is neither carried nor excluded with a reason.

A `default:` in `values.schema.json` is documentation for the key, not a value the install carries: the
composition CRD that core-provider builds follows `values.yaml` (core-provider#686), so a schema default
reaches the Installer CR only when `values.yaml` has the same key. Where one of this chart's own templates
reads the leaf and has no fallback, put the key in `values.yaml` (as `componentValues.break-glass` does);
the CI guard `check-schema-defaults-reach-the-cr` renders the chart with and without the defaults that
`values.yaml` lacks and fails when the two differ.

## Top-level surface

| Key | Default | What it does |
|---|---|---|
| `ociRepo` | `oci://ghcr.io/krateo-platformops/charts` | Registry base for every component chart URL (per-component `repo` in the pins overrides it). |
| `installDefinitions` | `true` | Whether Pass A (CompositionDefinition registration) runs at all. |
| `bootstrap.coreProvider.enabled` | `false` | THE mode switch: `true` = bootstrap render (engine subcharts + self-registration), `false` = composition render (Pass A + Pass B). See [overview](./overview.md). |
| `namespaces.krateo` | `krateo-system` | The one namespace the umbrella manages (the old clickhouse-system split is gone). |
| `exposure.type` / `exposure.port` | `LoadBalancer` / unset | How browser-facing components are exposed — below. |
| `features.*` | see below | Feature gates over the component DAG. |
| `hitlApproval` | `true` | Human-in-the-loop gate on the agents' mutating tools — below. |
| `vertexAI.*` | `enabled: false`, `location: global` | Opt-in Gemini via Vertex AI for the agent fleet; enabling needs `secretName` or `ambient: true` — below. |
| `localModel.*` | `enabled: false` | Opt-in: run the whole fleet on one local Ollama model — below. |
| `componentValues.<name>` | curated defaults | Per-component Composition-spec overrides, deep-merged — below. |
| `registryAuth.*` | `enabled: false` | Credentials for in-cluster chart pulls from private registries — below. |
| `components` | unset (pins file) | Advanced. Per-entry (matched by `name`): **override** a pinned component's `version` / `registerOnly` / `tier` / `pool` (e.g. `registerOnly: true` demotes it to registered-but-not-installed — how a nested/multi-tenant child opts out of a pinned component like `otel-collector-daemonset`), or **append** a new `registerOnly` catalog blueprint (optionally in its own `namespace`, visible to `readerGroups`). Only `name` is required for an override; an append needs `kind`+`version`. See [api](./api.md#component-pinsyaml--the-version-source-of-truth). |
| `core-provider.*` | `otel.endpoint` preset | Bootstrap-subchart passthrough (only used while `bootstrap.coreProvider.enabled=true`); engine OTel export stays off until `core-provider.otel.enabled=true`. |

## `features` — the gates over the DAG

Every component in [`component-pins.yaml`](../chart/files/component-pins.yaml) carries
a `feature`; Pass A/B gate on it via `inst.featureEnabled`. No feature is
force-enabled, so a minimal install can disable everything and let an agent enable it
later on the CR.

> **`features` is applied at INSTALL time only, unless you list the flag in `valuesOwnedFeatures`.**
> By default (`valuesOwnedFeatures: []`) editing a flag in a values file and running
> `helm upgrade` has **no effect** — the self-bootstrap upgrade merge-patch **excludes**
> `features`, preserving `spec.features` as live runtime state so an operator toggle is never
> clobbered on a chart bump. To change an unlisted feature on a running platform, **patch the CR**
> (the change is preserved by future upgrades):
>
> ```bash
> kubectl patch installers.v<ver>.composition.krateo.io installer -n krateo-system \
>   --type merge -p '{"spec":{"features":{"<key>":true}}}'
> ```
>
> ### `valuesOwnedFeatures` — let values own named flags
>
> ```yaml
> valuesOwnedFeatures: [serviceDesk, portal]
> features:
>   serviceDesk: true
>   portal: false
> ```
>
> - Each listed key is carried in the upgrade patch with its value from `features.<key>`, `true`
>   **or `false`**, so a values change (including turning a feature off) reaches an existing
>   cluster. Unlisted flags are never touched.
> - **A listed flag overrides the installer-agent.** If the agent toggles a listed flag at runtime,
>   the next upgrade re-asserts the values value and reverts it.
> - Listing a flag whose value equals the chart default is legal and still carried.
> - A listed key with no value under `features` **fails the render** (it would write `null`).
> - A feature whose value **differs from the chart default** and is **not listed fails the
>   render**, naming the key: a fresh install would apply it but an upgrade never would. The
>   comparison is against the defaults of **this chart version**, so a later version that changes
>   a default can newly require a previously-unlisted key to be listed. **List every feature your
>   values set, whether or not it currently differs from the default**, and a values file is
>   immune to that.
> - The fresh-install CR still applies all of `features`; only the upgrade patch is selective.
>
> Switching showback on is such a case: it is off by default, so list it (add it to the list you
> already have), or the render fails.
>
> ```yaml
> valuesOwnedFeatures: [showback]
> features:
>   showback: true
> ```
>
> No ClickHouse login is needed with the platform's own ClickHouse: the installer sets showback's
> user and Secret. With another `componentValues.showback.clickhouse.address`, set its
> `username`, `existingSecret` and `existingSecretKey` yourself.
>
> **Prices (`demo-pricing`).**
>
> With `features.showback` on, showback runs without prices. The price list and the meter catalog come from the `demo-pricing`
> component, which is installed only when both of these are set:
>
> - `componentValues.demo-pricing.priceSet` (the name of one of its chart's price sets) or `componentValues.demo-pricing.priceList`;
> - `componentValues.showback.compositionShowback.enabled: true`, because showback installs the `PriceList` kind only then.
>   It also brings controllers, rights and admission policies, so the installer does not switch it on for you.
>
> When one is missing, `krateo-withheld-report` says which. A `demo-pricing` that is already installed is never removed by
> this condition.
>
> ```yaml
> componentValues:
>   showback:
>     compositionShowback:
>       enabled: true
>   demo-pricing:
>     priceSet: <name of a price set>
> ```
>
> The `demo-pricing` chart is private. With both settings in place and no `registryAuth` entry for its repository, its
> CompositionDefinition cannot pull it and the Installer does not become Ready.
>
> Taking the price set away again (`componentValuesUnset: [demo-pricing.priceSet]`) removes nothing: the component and its
> price data stay. It reports that it cannot render, and the Installer is not Ready, until the value is back.

Conversations with the assistants are kept for 90 days after their last message, then deleted for good. Set
`componentValues.kagent.postgres.retention.sessionDays` to another number of days, or to `0` to keep them for ever. The deletion runs
once a day, the first time a day after kagent's controller has started.

`features.openstack` also creates the namespace `openstack-system` (the openstack-capabilities chart renders a Role and a RoleBinding into it and is not ready while it is missing). The namespace is kept when the feature is switched off, and one that already exists and is not this release's, such as one made with `kubectl create namespace openstack-system`, is left alone.

| Flag | Default | Gates |
|---|---|---|
| `coreProvider` | `true` | Nothing — an engine-present *marker* (the engine is always-on via bootstrap). |
| `portal` | `true` | The non-agent platform: `authn` → `snowplow` → `git-provider` → `frontend` → `portal` + `krateo-helm-render-service`, their `*-crd` charts, **and the observability tier** (clickhouse/mongodb operators, `krateo-observability`, both OTel collectors, `krateo-sse-proxy`). `git-provider` (ordered before `portal`) supplies the `git.krateo.io` CRDs the portal's Autopilot Builders publish through — [below](#git-provider--scm-agnostic-portal-builder-publishing). |
| `oasgenProvider` | `true` | `oasgen-provider` + its CRD chart. |
| `coreAgents` | `false` | The base agent layer: `kagent-crds` → `kagent` → `model-configs` + `repo-mcp-server` + `installer-agent` + `krateo-autopilot` + `incident-agent` + `core-provider-agent` (the sole blueprint author). `model-configs` owns the kagent ModelConfigs the whole fleet references by name — one place to pin a model or switch provider. `repo-mcp-server` is the grounding server every agent reads through, and a `deps:` prerequisite of each of them. |
| `specialistAgents` | `false` | The 4 component specialist agents (`authn/snowplow/frontend/clickstack`) + `clickhouse-mcp-server`, the [alert and incident pipeline](#the-alert-and-incident-pipeline) (`alert-provider`, `incident-controller`, their `*-crd` charts) and `nightly-review`. Needs `coreAgents` (they all dep on `kagent`, and the pipeline's RCA runs on `incident-agent`). |
| `structureGraph` | `false` | Opt-in **code-structure grounding**: `structure-graph-mcp-server` (a Graphify tree-sitter AST graph of the engine repos). Both consumers — `krateo-autopilot` and `core-provider-agent` — reference it off by default, so turning this on without also setting their `mcpServers.structureGraph.enabled` deploys a server nothing names. Needs `coreAgents`. |
| `webSearch` | `false` | Opt-in **web access for Agentiko**: `web-search-mcp-server` (`web_search` and `web_url_read` over a private SearXNG), its agentgateway-policies `mcpServersEnabled` entry, and Agentiko's `mcpServers.webSearch.enabled`, all from this one flag; off clears all three. Needs `coreAgents`. |
| `ingress` | `false` | Opt-in **edge layer**, dep-chained: `gateway-api-crds` (the Gateway API CRDs) → `agentgateway` (the Gateway API controller + CRDs + the platform `GatewayClass`/`Gateway`) → `cert-manager` (operator + CRDs) → `cert-manager-issuers` (ACME/CA Issuers) → `external-dns` (DNS records) — all **public** `oci://ghcr.io/krateo-blueprints/charts`. Off by default; the base install pulls nothing from `krateo-blueprints` unless enabled. Leave off if you front Krateo another way (an existing ingress controller / cloud LB / mesh, or your own Gateway). |
| `agentGateway` | `false` | Opt-in **agent gateway**, dep-chained: `agentgateway-controller` (Gateway API CRDs + the agentgateway controller) → `agentgateway-policies` (the `GatewayClass`, the agent `Gateway`, the routes, the JWT/RBAC policies, and the guardrails on the fleet's LLM traffic) — both **private** `oci://ghcr.io/krateo-agentiko/charts`, so `registryAuth` applies. Needs `coreAgents`, and an issuer whose JWKS the gateway trusts (`authn`, via `portal`, by default) — below. |

**`ingress` is the whole edge, no BYO Gateway.** Everything-is-a-blueprint: the Gateway
itself (`agentgateway`) and its CRDs (`gateway-api-crds`) are installer components too, so
`exposure.type: Gateway` ([exposure](#exposure--one-model-for-browser-facing-components))
has a Gateway to attach its per-component `HTTPRoute`s to without a manual step. The
components are dep-ordered so the CRDs are served before the Gateway, and the Gateway exists
before cert-manager's `acme.gatewayRef` and external-dns' `HTTPRoute` watching.
`componentValues.agentgateway.gateway.name` defaults to `krateo-gateway`, matching
`exposure.gatewayRef.name` and `acme.gatewayRef.name` — override all three together to rename.

**`ingress` preconditions (when enabled).** Public charts (no `registryAuth` needed), but
`external-dns` reads its DNS-provider credential from a Secret you place yourself (referenced
via `env`) — enabling `ingress` without it is like enabling the agent tier without `vertexAI`:
the component registers but can't do its job until the Secret exists.

**Configuring each edge component.** The installer ships no default spec for these, and
their charts have **required** fields — so `ingress` is only useful once you set each
component's spec through [`componentValues`](#componentvalues--the-durable-per-component-override-channel)
(the same durable per-component channel as everything else; deep-merged into the
Composition at reconcile, editable later on the live CR). **external-dns config lives under
its `external-dns` subchart-passthrough key** (0.3.x; a top-level curated field is accepted
by the CRD but never reaches the workload):

```yaml
valuesOwnedFeatures: [ingress]   # an upgrade only carries the flags listed here
features:
  ingress: true
componentValues:
  external-dns:
    external-dns:              # the upstream-chart passthrough (required: provider, domainFilters, txtOwnerId, env)
      provider:
        name: cloudflare       # cloudflare | google | aws | azure
      domainFilters:
        - example.com
      txtOwnerId: krateo
      policy: upsert-only      # optional: sync | upsert-only | create-only
      env:                     # the out-of-band Secret holding the provider token (never in the blueprint)
        - name: CF_API_TOKEN
          valueFrom:
            secretKeyRef:
              name: external-dns-cloudflare
              key: api-token
  cert-manager-issuers:        # required: internalCA, acme
    internalCA:
      enabled: false
    acme:
      enabled: true
      email: platform@example.com
      gatewayRef:              # points the ACME HTTP-01 solver at the Gateway API edge
        name: krateo-gateway
        namespace: krateo-system
```

Turning a feature **off** on the live CR triggers the reverse-dependency drain
(`inst.dependentsGone`): components disappear leaves-first, never out from under a
dependent ([overview](./overview.md#composition-mode--pass-a--pass-b-every-reconcile)).

## `exposure` — one model for browser-facing components

Components marked `expose: true` in the pins (authn, snowplow, frontend,
krateo-sse-proxy) get `spec.service.type = exposure.type` injected by Pass B;
everything is resolved from live Services at reconcile time via Helm `lookup` — no
post-install `kubectl patch`.

`components: [{name: <component>, expose: false}]` takes the public address of one of them away; what
people lose then is in [api](./api.md#take-the-public-address-of-one-component-away).

- **`type: LoadBalancer`** (default) — each exposed component gets its own cloud L4 LB.
  The frontend (the `consumer: true` component) gets `spec.config.<KEY>` for every peer
  that declares `configKeys` (`AUTHN_API_BASE_URL`, `SNOWPLOW_API_BASE_URL`,
  `EVENTS_API_BASE_URL`, `EVENTS_PUSH_API_BASE_URL`), each a browser-reachable
  `http://<lb-ip>:<port>` resolved by `inst.peerurl`/`inst.lbip`. Until an LB IP is
  assigned the key is *omitted* — the next reconcile fills it in, and the frontend
  serves `config.json` statically so a page reload picks it up.
- **`type: NodePort`** — for kind/bare-metal. `inst.peerurl` reads the Service's
  allocated `nodePort` and `inst.nodeip` resolves a browser-reachable node IP
  (ExternalIP preferred, first InternalIP as fallback) by listing Nodes. That `lookup`
  needs cluster-scoped `nodes` read on the cdc SA, which the chart itself ships:
  the `installers-nodeip-nodes` ClusterRole+Binding in
  [`self-bootstrap.yaml`](../chart/templates/self-bootstrap.yaml) — granted
  unconditionally because `exposure` is runtime-editable and a later switch to
  NodePort must not depend on a bootstrap-time gate (before 0.3.11 every fresh
  `installers-v<ver>` SA failed the render with `nodes is forbidden`).
- **`type: Gateway`** — for a Gateway API edge (agentgateway / any Gateway controller).
  Exposed components' Services stay **`ClusterIP`** (snowplow's `LoadBalancer` chart default
  is forced down too), and the installer emits **one `HTTPRoute` per exposed component**
  ([`httproutes.yaml`](../chart/templates/httproutes.yaml)) routing its hostname to that
  Service. The frontend's peer URLs become `https://<host>`. Config:
  - **`gatewayRef: {name, namespace}`** — the BYO `Gateway` the routes attach to (`parentRef`).
    Required for `Gateway`; `namespace` defaults to `namespaces.krateo`.
  - **`baseDomain`** — per-component hostnames derived as `<svcMatch>.<baseDomain>`
    (`authn.<domain>`, `snowplow.<domain>`, `sse-proxy.<domain>`).
  - **`hosts.<component-name>`** — override a single component's host (e.g.
    `hosts.frontend: portal.<domain>` or the apex).

  The installer creates **neither** the `Gateway` nor the Gateway API CRDs — emission is
  gated on the `HTTPRoute` CRD being served, so setting `Gateway` before the CRDs exist is
  **inert** (no wedge) and fills in once they're installed. Pair with
  [`features.ingress`](#features--the-gates-over-the-dag) so external-dns publishes the
  records from the routes and `cert-manager-issuers` issues certs via the same `gatewayRef`
  (see installer#27). `componentValues.<c>.ingress` remains the *classic* `Ingress`
  alternative for an Ingress-controller deployment.

  **Required inputs / caveats when `type: Gateway`:**
  - `gatewayRef.name` **and** a host source (`baseDomain` or a `hosts.<name>` override) are
    both required. With neither, no routes are emitted **and** the frontend keeps its
    `localhost` dev-defaults — a *silent* misconfiguration (the same failure #203 guards
    against, reached via a different path), so always set both.
  - `sse-proxy` is routed like the others, but it is a **single-replica** stateful in-memory
    hub (its own chart pins `replicaCount: 1`) — a plain `HTTPRoute` gives no session
    stickiness, so do **not** scale it under `Gateway` without `sessionPersistence` (same
    constraint the LB path already carries).
  - A `gatewayRef.namespace` other than `namespaces.krateo` is a cross-namespace attach — the
    Gateway's listener must permit these routes via `allowedRoutes.namespaces`.

A **static override wins**: a real external hostname pinned in
`componentValues.frontend.config.<KEY>` (e.g. behind a Gateway) suppresses the
auto-compute for that key — but a *loopback* value (`http://localhost…`,
`http://127.0.0.1…`) is treated as unset, because `values.schema.json` seeds those
dev-defaults into the spec and they must not leak to the browser
([`compositions.yaml`](../chart/templates/compositions.yaml), installer #203).

### Take the public sign-in routes offline for maintenance

An installation can take its public sign-in routes offline for maintenance:

```yaml
exposure:
  type: Gateway
  signInMaintenance: true
```

While it is true, the gateway refuses every request to the public addresses of authn and Keycloak, in host
and in path mode, including the hosts in `additionalRealmHosts`. Hostnames, listeners, certificates and DNS
records stay, so taking the setting out opens the same addresses again. No component is restarted.

Before you use it, know what it does not do and what else stops:

- **Alerts on server errors can fire.** agentgateway answers refused requests with 500, "no backends available".
- **Existing sessions go on.** A session stays valid until it expires. The setting stops new sign-ins only.
- **Inside the cluster** the Services of authn and Keycloak answer as before. A complete sign-in through
  Keycloak doesn't work there either, because authn reads Keycloak's settings and keys at its public address.
  For the same reason, tools that exchange a Keycloak token at authn are refused.
- **Access requests and invitations:** if `componentValues.identity-lifecycle.accessRequest.keycloak.url` is
  the public address (what the installer fills in when you write nothing), identity-lifecycle can't create
  or change accounts meanwhile. It goes on afterwards. Links in e-mails that lead to Keycloak don't open.
- **Other platforms that sign people in through this Keycloak:** their own addresses and sign-in methods
  aren't touched, but people who sign in there through this Keycloak can't, until it is open again. Tell
  them beforehand.

The setting closes only the routes the installer writes. It is refused, with a sentence that names the
reason, when authn or Keycloak is public another way: `exposure.type` other than `Gateway`, an ingress or a
public Service type of their own, or a hand-written `platformRoutes` list in path mode. A route you made
yourself isn't seen: close it yourself.

## `componentValues` — the durable per-component override channel

`componentValues.<component-name>` is deep-merged into that component's rendered
Composition **spec** in Pass B. Two rules
([`compositions.yaml`](../chart/templates/compositions.yaml)):

1. **Installer-computed wiring wins.** The merge gives the installer-rendered spec
   precedence on leaf conflicts, so `service.type`, the frontend `config` URLs,
   `vertexAI`/`hitlApproval` injection and the autopilot `extraAgents` stay
   authoritative; you can safely add anything else (`resources`, `replicaCount`,
   `service.annotations`, nested keys).
2. **It is the only durable channel.** Pass B re-renders the component CRs every
   reconcile, so a direct `kubectl edit` of a component CR reverts; edits to
   `componentValues` on the live Installer CR stick.

The schema types this map **strictly** against each pinned component chart's own
schema (`additionalProperties: false` — a typo'd key fails validation instead of
silently doing nothing). Shipped defaults worth knowing
([`values.yaml`](../chart/values.yaml)): `kagent.kagentapp.fullnameOverride: kagent`
(the fleet references the `kagent-tool-server` RemoteMCPServer by its default-install
name) and `krateo-autopilot.agents.{k8s,helm}.enabled: true` (generic Kubernetes +
Helm sub-agents on in every profile).

For the autopilot, `componentValues.krateo-autopilot.extraAgents` pins an explicit
orchestration fleet; when absent the installer **auto-derives** it from every
feature-enabled `agent` component (excluding the autopilot itself), and
either way the list is filtered to deployed agents — a reference to an absent Agent
would fail kagent's compile.

### Request-access consent text, per locale

`componentValues.public-pages.requestAccess` carries the consent wording on the public
request-access form. Each text key has a plain string and a parallel locale map, so a string set
today keeps working:

| String key | Locale-map key |
|---|---|
| `processingConsent` | `processingConsentI18n` |
| `newsletterConsent` | `newsletterConsentI18n` |
| `privacyPolicy.text` | `privacyPolicy.textI18n` |

A locale map is an object from locale code to text, and every value must be a string. Precedence,
highest first:

1. a **non-empty** locale map;
2. the plain string;
3. the chart's generic fallback.

It is a non-empty map that wins, not a present one: `processingConsentI18n: {}` falls through to
the string rather than blanking the sentence. The map keys have no schema default.

```yaml
componentValues:
  public-pages:
    requestAccess:
      processingConsentI18n:
        en: I agree to my details being processed to handle this request.
        it: Acconsento al trattamento dei miei dati per gestire questa richiesta.
```

> **Do not set a locale map before the `public-pages` chart that reads it is pinned.** The installer
> declares these keys from the release that introduces them, so the Installer CRD accepts them and
> the apiserver reports the write as successful. An older `public-pages` chart does not read them:
> the form keeps showing the plain string (or the chart default) and nothing logs. The keys have no
> schema default, so leaving them unset changes nothing. If you set a map and see no change, check
> the pinned `public-pages` version first: the chart that reads the maps ships in the portal release
> after frontend 1.8.206.

### Where the access-request mail lands (`identity-lifecycle.accessRequest.email`)

The mail that lets an invited or approved person set a password can end on the portal's sign-in page. That needs
`accessRequest.email.clientId` and `.redirectUri`. **When access requests are on and you wrote neither, the installer writes both**:
the realm's client `krateo-email-actions` and `https://<portal host>/login`. It does so only when Keycloak is certain to accept the address:

- the installer installs the platform realm, `krateo-keycloak-realm` 0.10.0 or later, with `emailActionsClient` on and without its own
  `redirectUris`, and with `parentClient` on;
- the portal's https address is known from `exposure` (Gateway: the frontend's host name, or `exposure.tls.host` in path mode with TLS);
- that address is an origin of `componentValues.krateo-keycloak-realm.parentClient.redirectUris`.

Otherwise nothing is written and the mail is sent without a landing page. `krateo-withheld-report` then says why under
`not-derived/identity-lifecycle`. If you write either key yourself, the installer adds nothing.

**To keep the mail without a landing page**, write both as empty strings:

```yaml
componentValues:
  identity-lifecycle:
    accessRequest:
      email:
        clientId: ""
        redirectUri: ""
```

## The alert and incident pipeline

Three components under `features.specialistAgents` turn a firing Alert into Incidents and close
them again:

- `alert-provider` (+ `alert-provider-crd`, the Alert CRD) reconciles each Alert into a HyperDX
  alert (a ClickHouse `where`) and reads its state every 60 s. While the state is `ALERT`, each
  pass is a firing:
  - It opens a new Incident, with an `incident-agent` root-cause analysis and how-to-fix scripts,
    unless `autopilot` judges one of the alert's open Incidents to be the same problem. That
    Incident's `status.firings` counts up instead.
  - An Incident still Analyzing, or whose analysis failed, takes the firing without a comparison.
  - For one `spec.interval` after the alert's latest Incident is Resolved, firings count on it.

  An alert therefore has any number of Incidents. The HyperDX webhook triggers nothing.
- `incident-controller-crd` installs the Incident CRD (`observability.krateo.io/v1alpha1`) first;
  `alert-provider` and `incident-controller` both dep on it.
- `incident-controller` runs each Incident's precondition and verify scripts in a read-only check
  pod and moves it through Open, Verifying, Resolved and Closed. A human runs the apply script, and
  the optional rollback script to undo it.

Values worth knowing:

| Key | Notes |
|---|---|
| `componentValues.alert-provider.config.autopilotA2aUrl` | The agent that writes the root-cause analysis, `incident-agent`. With `features.agentGateway` the installer fills it with the gateway's `/api/a2a/<namespace>/incident-agent` route. |
| `componentValues.alert-provider.config.compareModelConfig` | The ModelConfig slot whose model compares a firing with the alert's open Incidents, in one chat completion per firing: `gemini-flash` by default. Behind the agent gateway it runs on the gateway's `/llm/v1` route, like the agents. |
| `componentValues.alert-provider.config.platformNamespaces` | An Alert outside the platform's namespace sees only rows of its own namespace; this names further namespaces of the platform. None by default. |
| `componentValues.alert-provider.config.authnUrl` | Where the service exchanges its token for the Krateo JWT that authenticates its A2A calls through the agent gateway. With `features.agentGateway` the installer fills it. |
| `componentValues.incident-controller.checks.readerRefresh` | How often incident-controller rewrites the check pods' read role from discovery (`5m`). Check scripts read every resource the cluster serves except Secrets and subresources; nothing to list. |
| `componentValues.incident-controller.checks.networkPolicy.apiServer` | The check pods' only egress. Empty means the chart looks up the `kubernetes` Service and EndpointSlice in `default` while it renders; set it explicitly where that lookup is not allowed. |
| `componentValues.incident-controller.controller.{pollInterval,settleWindow}` | Check cadence (`1m`) and how long a failing verify is retried (`5m`). |

### Upgrading from `alert-troubleshooter`

`alert-provider` and `alert-provider-crd` replace the `alert-troubleshooter` and
`alert-troubleshooter-crd` components (same repository, renamed charts). Right before
`helm upgrade`, in this order:

1. **Move the overrides.** In the values file you upgrade with, rename
   `componentValues.alert-troubleshooter` to `componentValues.alert-provider`, and drop
   `config.reportCooldown` (a firing on an open Incident only counts) and `config.snowplowUrl`
   (`apiRef` alerts are gone): the chart's schema is `additionalProperties: false` and rejects
   both. The upgrade does not carry over overrides set only on the live Installer CR, so copy those
   into the file too. Then remove the old key from the CR (skip this if the first command prints
   `null`):

   ```bash
   kubectl get installer installer -n krateo-system -o json \
     | jq '.spec.componentValues["alert-troubleshooter"]'
   # name the version: without it kubectl may write through an older one that is still served
   V=$(kubectl get compositiondefinitions.core.krateo.io installer -n krateo-system \
     -o jsonpath='{.status.apiVersion}' | cut -d/ -f2)
   kubectl patch "installers.$V.composition.krateo.io" installer -n krateo-system --type json \
     -p '[{"op":"remove","path":"/spec/componentValues/alert-troubleshooter"}]'
   ```

2. **Keep the Alert CRD.** A component's helm release is named after the component and lives in
   its Composition's namespace, so the `alert-troubleshooter-crd` release in `krateo-system` owns
   `alerts.observability.krateo.io` (a chart template, not a `crds/` file). The upgrade deletes the
   `alert-troubleshooter-crd` Composition, and its controller then runs `helm uninstall`, which
   deletes the CRD and every Alert with it. A `helm.sh/resource-policy: keep` annotation on the live
   CRD does not stop that: `helm uninstall` reads the policy from the release's stored manifest.
   Mark the Composition `orphan` instead, so its controller drops the finalizer without
   uninstalling:

   ```bash
   # name the version, as above
   V=$(kubectl get compositiondefinitions.core.krateo.io alert-troubleshooter-crd -n krateo-system \
     -o jsonpath='{.status.apiVersion}' | cut -d/ -f2)
   kubectl annotate "alerttroubleshootercrds.$V.composition.krateo.io" alert-troubleshooter-crd -n krateo-system \
     krateo.io/deletion-policy=orphan
   # MUST be exactly ["composition.krateo.io/finalizer"] -- a SECOND finalizer makes the
   # uninstall run anyway (40/40 measured). Presence of ours is not sufficient; ALONENESS is.
   kubectl get alerttroubleshootercrds alert-troubleshooter-crd -n krateo-system \
     -o jsonpath='{.metadata.finalizers}'
   ```

   > [!IMPORTANT]
   > **SETTLED BY MEASUREMENT: this is safe if and only if `composition.krateo.io/finalizer` is the
   > SOLE finalizer on the object. It is not a race — it is deterministic in both directions, and the
   > variable is finalizer COUNT, not timing.**
   >
   > 400 trials against the runtime's real `tools.Update`, asserting `meta.ShouldDelete` is false per
   > trial so no trial could measure a branch the shipped code would not enter:
   >
   > ```
   > arm                        gap        uninstall fires
   > orphan, sole finalizer       0us          0/40
   > orphan, sole finalizer     500us          0/40
   > orphan, sole finalizer    2000us          0/40
   > orphan, sole finalizer   10000us          0/40
   > orphan + extra finalizer     0us         40/40
   >
   > byte-identical on kind v1.35.0 AND GKE v1.37.1; controls passing on both
   > (absent -> NotFound; present-with-finalizer -> found)
   > ```
   >
   > **Why there is no window to widen:** when ours is the only finalizer, removing it completes the
   > deletion *inside that same update request*. By the time `tools.Update` returns the object is
   > gone, so the fall-through GET at `worker.go:907` always 404s and `externalClient.Delete` is never
   > reached — hence identical results from 0 to 10ms. With a second finalizer present our removal
   > does **not** complete the deletion, the GET succeeds, and the uninstall runs: **40 of 40**.
   >
   > **THE PRE-CHECK BELOW WAS WRONG AND IS CORRECTED.** Confirming our finalizer is *present* does
   > not confirm it is *alone*, so the original check passes in exactly the case that fails. Assert
   > the list has **exactly one element**:
   >
   > ```bash
   > kubectl get <kind> <name> -n <ns> -o jsonpath='{.metadata.finalizers}'
   > # SAFE only if this is exactly ["composition.krateo.io/finalizer"].
   > # Any second finalizer -> the uninstall runs anyway, every time.
   > ```
   >
   > **This holds for all 83 compositions on the measured GKE cluster** — verified independently, every one
   > carries ours and only ours. But nothing enforces it: one `kubectl patch`, one admission webhook
   > or one other controller adding a finalizer flips it to the 40/40 arm, silently and completely.
   >
   > **Fidelity, stated rather than smoothed:** the measured cluster runs a version between the two tested ones, so they
   > **bracket** it rather than matching it — the GKE run was launched with `--cluster-version latest`
   > and landed on 1.37.1 instead of the intended 1.36.4. core-provider disclosed that themselves. A
   > bracket with identical ends is arguably stronger than one exact match, but it is a bracket.
   >
   > **KOG CRs are in the safe case too**, by an independent check: rest-dynamic-controller adds no
   > finalizer of its own, so a KOG CR can carry only the runtime's one. The KOG sessions strip it
   > explicitly anyway, on the reasoning that being safe by a property nothing enforces is not the
   > same as being safe — **and that reasoning applies here. For Alert data, prefer stripping
   > `composition.krateo.io/finalizer` explicitly, then deleting.**
   >
   > **FIXED UPSTREAM IN `unstructured-runtime` v1.6.1** (issue #23, PR #24, tests run with `-race`
   > and verified to fail without the fix). So this is version-scoped rather than open-ended:
   >
   > | | |
   > |---|---|
   > | **affected** | any component embedding unstructured-runtime **< v1.6.1** |
   > | behaviour when affected | orphan defeated **100%** of the time for an object carrying any finalizer besides `composition.krateo.io/finalizer`; reliable when that finalizer is alone |
   > | **a GKE cluster on core-provider 2.13.42** | core-provider 2.13.42 embeds **v1.6.0** — affected. rest-dynamic-controller pins **v1.4.0** — affected (branch identical at `worker.go:307`) |
   >
   > So **strip the finalizer explicitly, then delete** remains the recommendation for Alert data
   > **until the cdc is on v1.6.1**; after that it becomes belt-and-braces rather than the procedure.
   >
   > The cdc was deliberately **not** re-pinned to v1.6.1 for installer 0.3.470: with all 83
   > compositions carrying a sole finalizer the live blast radius is zero, so a third re-pin before
   > an already-slipped roll was not worth it. It arrives in whatever core-provider release follows.
   >
   > **A note on how this survived.** `TestProcessItem_DeleteOrphan` existed in that repo throughout
   > and was green. It drives the event as `EventType: Observe`, so the fall-through landed in
   > `handleObserve` and **the branch carrying the bug never executed** — and it asserted only that
   > the finalizer was removed, never that no external delete fired. A test named for the scenario,
   > testing a different code path. **Mis-tested, not untested**, which is worse: it carried a green
   > check for months and anyone auditing coverage would have ticked it off.

   **Why the annotation is consulted at all, and the three sharp edges.** Verified at the primary source rather than from
   core-provider's tree, where the string does not appear: the annotation is defined in the
   **dependency**, `krateo-platformops/unstructured-runtime` at `v1.6.0` --
   `AnnotationKeyDeletionPolicy = "krateo.io/deletion-policy"` (`pkg/meta/meta.go:70`),
   `DeletionPolicyOrphan = "orphan"` (`:86`). `ShouldDelete` (`:335`) defaults `dp` to `delete` and
   returns true only when `dp == delete && mp == default`, or when `mp == observe-delete`; with
   `orphan` it returns **false**. The cdc embeds that runtime, and its worker acts on the annotation
   before any uninstall: `pkg/controller/worker.go:333` reads
   `if meta.WasDeleted(el) && !meta.ShouldDelete(el)` and removes the finalizer, so the apiserver
   reaps the object and `helm uninstall` never runs.

   1. **There is a race.** The finalizer removal and the apiserver's reap are not atomic with the
      dispatch in the same pass. If the delete handler's fetch wins, the uninstall *does* run. So
      **annotate as a separate, verified step** and confirm the annotation is on the live object
      before deleting anything -- the `jsonpath` check above is that confirmation, not a formality.
   2. **`krateo.io/management-policy: observe-delete` silently defeats it.** `ShouldDelete` returns
      true for that management policy whatever the deletion policy says. Check for it first.
   3. **It travels with the runtime version, not the core-provider tag.** "Which release is this safe
      in" has a different answer than it would for a core-provider annotation; core-provider 2.13.41
      reports embedding `unstructured-runtime v1.6.0`.

   **What decides whether the annotation does anything is the FINALIZER, not the controller.** The
   worker removes exactly one: `finalizerName = "composition.krateo.io/finalizer"`
   (`pkg/controller/worker.go:30`, identical in v1.4.0 and v1.6.0). So before relying on
   `deletion-policy: orphan` for any resource, confirm that resource carries that finalizer:

   ```bash
   kubectl get <kind> <name> -n <ns> -o jsonpath='{.metadata.finalizers}'
   ```

   A CR with **no** finalizer, or with a **different** one, is unaffected: the annotation applies
   cleanly and does nothing. Measured on a GKE cluster running the platform:

   | kind | finalizers | governed? |
   |---|---|---|
   | `portals.composition.krateo.io` | `composition.krateo.io/finalizer` | **yes** |
   | `repositories.github.krateo.io` (15 CRs) | `composition.krateo.io/finalizer` | **yes** |
   | `actionsvariableorgconfigurations.github.krateo.io` | `[]` | no |
   | `localresources.git.krateo.io` (127 CRs) | `finalizer.managedresource.krateo.io` | no -- a **provider-runtime** finalizer, a different runtime with a different name |

   **Do not reason from the controller.** "KOG kinds are exempt because the rest-dynamic controller
   never calls `ShouldDelete`" is wrong twice over: rdc embeds the same worker (it pins
   unstructured-runtime v1.4.0, which carries the same block), and `repositories.github.krateo.io`
   is a KOG kind whose 15 live CRs on the measured cluster **do** carry the governed finalizer. The finalizer is the
   test; the controller is not.

   Three axes have to be pinned for any claim of the form "X is honoured": **which repo** (the
   annotation is in the dependency, not core-provider), **which runtime version** (rdc v1.4.0 vs cdc
   v1.6.0), and **which finalizer the CR carries**.

   The CRD's helm ownership needs no hand edit: the composition controller installs with helm's
   take-ownership, so the `alert-provider-crd` release adopts the CRD. Leave the
   `alert-troubleshooter` Composition alone; its uninstall removes the old service.

After the upgrade:

```bash
# alert-provider-crd owns the CRD, and every Alert is still there:
kubectl get crd alerts.observability.krateo.io \
  -o jsonpath='{.metadata.annotations.meta\.helm\.sh/release-name}'
kubectl get alerts -A
# The orphaned release's storage. Never `helm uninstall` it: that deletes the CRD.
kubectl delete secret -n krateo-system -l owner=helm,name=alert-troubleshooter-crd
# alert-provider-crd ships no TroubleshootingReport CRD; the orphaned release leaves it behind.
kubectl delete crd troubleshootingreports.observability.krateo.io
```

`alert-provider` registers its own HyperDX webhook, so its first pass creates it and re-creates
every HyperDX alert on it, a one-time churn. The old `krateo-autopilot` webhook stays in HyperDX,
unused and harmless.

## Portal users, demo content, and a custom portal

This is the `componentValues.portal` surface.
The **login credentials are provisioned by the `portal` component** (chart `portal`, kind
`Portal`, pinned in [`component-pins.yaml`](../chart/files/component-pins.yaml)) — **not**
by the installer or authn. When `features.portal` is on, the Portal composition seeds the
User CRs and their `kubernetes.io/basic-auth` Secrets, controlled by
`componentValues.portal`:

| Key | Default | What it creates |
|---|---|---|
| `enableAdminUser` | `true` | the `admin` User + the **`admin-password`** Secret (key `password`), **cluster-admin** |
| `enableCyberjokerUser` | `true` | the `cyberjoker` demo User + `cyberjoker-password` Secret, namespace-scoped |
| `enableDemoSystemNamespace` | `true` | the `demo-system` namespace + demo `Route`s (and grants to `cyberjoker` if enabled) |

Retrieve the admin password from the Secret the portal created:

```sh
kubectl -n krateo-system get secret admin-password -o jsonpath='{.data.password}' | base64 -d
```

For a **custom portal**, override `componentValues.portal` on the Installer CR — e.g. keep
your admin, drop the demo user and demo content:

```yaml
componentValues:
  portal:
    enableAdminUser: true
    enableCyberjokerUser: false
    enableDemoSystemNamespace: false
    # additionalProperties: true on this key — any other `portal` chart value passes through.
```

Because it is `componentValues`, this is the durable channel: set it at install time or as
a merge patch on the live Installer CR (a direct edit of the Portal CR reverts on the next
reconcile — see the two rules above).

> **Deeper portal content is a blueprint-layer topic, not an installer value.** The portal
> *UI content* — columns/rows/cards/widgets and the compositions surfaced in it — is
> authored as portal blueprints and marketplace CompositionDefinitions at the composition
> layer, outside this chart. `componentValues.portal` only governs the users, the demo
> content, and the `portal` chart's own values; for custom UI content see the `portal`
> component and the Krateo marketplace/blueprint documentation.

## `git-provider` — SCM-agnostic Portal Builder publishing

`git-provider` is a mandatory `portal`-feature component, ordered **before** `portal`. It supplies
the `git.krateo.io` CRDs — chiefly `LocalResource` — that the portal's three **Autopilot Builders**
(Portal Builder = pages, Blueprint Builder, Controller Builder = KOG/RestDefinition) publish
through. When you build an artifact and confirm the blast-radius dialog, the path is:

```
Builder ──▶ BuilderPublish claim ──▶ builder-publish composition ──▶ git-provider LocalResource ──▶ git push (PR)
```

`builder-publish` is the SCM-publish consumer. It is **co-released with `portal`** (chart
`charts/builder-publish:<portal version>`, registered by the `portal` chart) — *not* a separate
installer pin — so bumping `portal` moves it too.

**Publishing to github.com needs two things from you: a Secret with BOTH keys, and the two
install-level Configurations.**

`builder-publish`'s chart defaults, read from `builder-publish` 1.8.94 `values.yaml`:

```yaml
git:
  host: github.com
  scheme: https
  scm: github
credentials:
  authMethod: basic                                      # NOT bearer
  secretRef:   { name: git-provider-credentials, key: token }
  usernameRef: { name: git-provider-credentials, key: username }
```

**`authMethod` is `basic`, so the Secret needs a `username` key as well as `token`.** An earlier
version of this page said `authMethod=bearer` and showed a Secret with only `token`; following it
exactly makes the publish render **fail**. `templates/localresources.yaml` looks the Secret up and
refuses:

> builder-publish: Secret krateo-system/git-provider-credentials has no "username" key — every
> publish would push an empty username and be rejected by the git server.

That guard exists because `git-provider`'s `GetSecret` returns `""` for a missing key **with no
error**, so without it the push would go out with an empty username and fail hours later on a stuck
`LocalResource` instead of at render. Note the check uses `lookup`, so it is skipped by
`helm template` and only fires against a real cluster.

```bash
kubectl -n krateo-system create secret generic git-provider-credentials \
  --from-literal=username='<the GitHub account the PAT belongs to>' \
  --from-literal=token='<a GitHub PAT with repo push scope>'
```

The portal registers `builder-publish` without values, so the method can't be changed through the installer today.

**The two install-level Configurations.** Builder publishing also needs a `RepositoryConfiguration`
and a `PullRequestConfiguration` in the release namespace — without them the publish has no
`github.krateo.io` configuration to resolve against. These are **not** created by the base install.
Since installer 0.3.516 they ship as the `github-provider-kog-config` component, gated on
`features.githubProviderKogConfig`, **off by default**:

```yaml
valuesOwnedFeatures: [githubProviderKogConfig]   # an upgrade only carries the flags listed here
features:
  githubProviderKogConfig: true
```

It renders both objects named `github-blueprints-config` into the release namespace. **Leave it off
on a cluster where you have already applied those Configurations by hand** — enabling it there takes
them over, which is untested. On such clusters the hand-applied objects keep working; this component
is for fresh installs.

Publish **destinations** are frontend config prefills that the publish form overrides per-artifact:
PAGE is one repo (the portal chart); Controller/KOG and Blueprint are per-artifact (each new
artifact its own repo, chosen at publish). A **non-github.com host** (GitLab, Gitea, GitHub
Enterprise) would need a `portal → builder-publish` `git.host` passthrough, which is not present
today.

### The OpenStack version of the customers' platforms (`child-platform-profile`)

`componentValues.child-platform-profile.childKrateo.openstack.version` is the version of the OpenStack blueprint that every customer's
platform registers. Left unset, the profile chart's own default applies, and it moves with the chart: 0.3.77 in 0.2.172, 0.3.82 in
0.2.173. A platform that means to stay on 0.3.77 writes the key **before** it takes the 0.2.173 line:

```yaml
componentValues:
  child-platform-profile:
    childKrateo:
      openstack:
        version: "0.3.77"
```

It is one value for all customers, whether they use OpenStack or not: raising it restarts the control plane of every customer at its next
pass. The customers' blueprint is approved once for all of them too; to move one customer at a time, pause the others first
(`krateo.io/paused=true` on their composition) and release them one by one. Keep the value at 0.3.77 while any customer is still on
0.2.172.

### The sign-in chart of the customers' platforms (`child-platform-profile`)

`componentValues.child-platform-profile.childKrateo.ssoFederation.chart.version` is the version of `child-sso-federation` that every
customer's platform gets. Left unset, the profile chart's own default applies: 0.4.1 in 0.2.173, 0.5.2 in 0.2.177. From 0.5.0 on that chart
needs the PostgreSQL image of the Keycloak database, for every customer platform with a Keycloak of its own. The image comes from the platform
key `postgres-image`, and `selfservice-krateo` passes it on from 0.2.175; without it the sign-in of such a platform can't be updated. So:

1. **Before** the platform takes the 0.2.177 line, stay on the earlier chart:

   ```yaml
   componentValues:
     child-platform-profile:
       childKrateo:
         ssoFederation:
           chart:
             version: "0.4.1"
   ```

2. Update the installer and set the platform keys, then raise `selfservice-krateo` to the same version. From 0.2.177 it hands the platform's Git
   login (`git-provider-token-store`, `git-provider-token-secret`) only to the customers named in `git-provider-token-tenants`; unset, nobody gets it.

   ```yaml
   selfservicePlatform:
     git-provider-token-tenants: "<owner>.<instance>"   # only where the platform hands out a Git login
     postgres-image: "<name>:<tag>@sha256:<digest>"   # the image the databases run today, or a newer patch of the same major version and OS variant
   ```

3. Take the version out of `componentValues` again.

### Snapshots of the customers' etcd disks (`child-platform-profile`)

The 0.2.177 profile chart takes a snapshot about every 6 hours, keeps 28 and raises an alert after 8 hours without one (before: 24, 7 and 26).
A new platform gets these numbers. A running platform keeps the ones its Installer object holds under
`componentValues.child-platform-profile.etcdSnapshots`. To move to the new ones, take all three out of your own values and name them here, in
the same update:

```yaml
componentValuesUnset:   # replaces the installer's own list: keep the entries of chart/values.yaml in it
  - child-platform-profile.etcdSnapshots.maxAgeHours
  - child-platform-profile.etcdSnapshots.keep
  - child-platform-profile.etcdSnapshots.alertAfterHours
```

Never take out `maxAgeHours` alone: a snapshot every 6 hours with 7 kept covers less than two days.

### Who writes the platform's labels on a composition (`tenant-admission`)

From 0.2.175, `tenant-admission` lets only the platform write the labels `krateo.io/release-name` and `krateo.io/composition-definition-*` on
compositions in a tenant's namespace. It knows core-provider by its account, `installer-core-provider` in `krateo-system`. If the installer's
Helm release has another name, or core-provider runs in another namespace, set both in the same update that takes the 0.2.177 line (an earlier
installer doesn't know the key):

```yaml
componentValues:
  tenant-admission:
    platformWriters:
      serviceAccountNamespaces: ["<namespace>"]
      accounts: ["system:serviceaccount:<namespace>:<release>-core-provider"]
```

### gate-writer (`features.gateWriter`)

gate-writer is off by default. gate-writer-crd comes with it.

`features.gateWriter` installs it and needs `features.blueprintRollout`. Its keys are under `componentValues.gate-writer`; `levels`,
`recordNamespace` and `recordPrefix` are copied from `componentValues.blueprint-rollout` unless set on gate-writer itself.

### The tag list and the organization's tag properties (`features.githubPropertyDefinitions`)

`github-property-definitions` keeps the ConfigMap `cmp-tag-properties` (the tag keys that child platforms receive) and, only when asked,
defines the organization's GitHub custom properties for the platform's tags. It is gated on `features.githubPropertyDefinitions`,
**off by default**, and nothing else switches it on.

Without a GitHub organization (the tag list only):

```yaml
valuesOwnedFeatures: [githubPropertyDefinitions]   # add it to the list you already have
features:
  githubPropertyDefinitions: true
componentValues:
  github-property-definitions:
    githubDefinitions: false   # no GitHub definition is rendered; org and configurationName are not needed
    publishToChildren: true    # keep the ConfigMap cmp-tag-properties
    readForSignedIn: true      # optional: everybody signed in may read exactly that one ConfigMap
```

The component then needs no GitHub provider, no token and no organization: it is not held back by any of them.

With `githubDefinitions: true` (the chart's own default) the chart also renders the GitHub custom property definitions, and refuses to
render until `org` and `configurationName` are set; the installer defaults neither. The provider has to serve the `CustomProperty` kind
(`componentValues.github-provider-kog.kinds`, when it is set at all, must list it) and the Configuration named by `configurationName`
has to exist. Until the kind is served the chart cannot be rendered and the component retries by itself.

That Configuration, and a token that may write definitions, are **extra instances** of two components
(`componentInstances`, see [component instances](design/component-instances.md)):

```yaml
valuesOwnedFeatures: [gitProviderToken, githubProviderKogConfig, githubPropertyDefinitions]   # keep the flags you already list
features:
  gitProviderToken: true
  githubProviderKogConfig: true
  githubPropertyDefinitions: true
componentValues:
  github-provider-kog:                 # only if `kinds` is set at all: CustomProperty must be in it (unset = every kind)
    kinds: [Repository, PullRequest, CustomProperty]
  github-property-definitions:
    org: <github-organization>
    configurationName: github-property-definitions
    publishToChildren: false           # true last, see the order below
componentInstances:
  git-provider-token:                  # the token that may write DEFINITIONS: its own Secret, no tenant door
    - name: definitions
      values:
        tokenSecretName: github-property-definitions-token
        tenantStore: {enabled: false}
        permissions: {metadata: read, organization_custom_properties: admin}   # never administration: write
        # plus the same `github` and `privateKeyStore` values as the primary: an instance starts from nothing
  github-provider-kog-config:          # the Configuration the definitions use
    - name: definitions
      values:
        kinds: [CustomProperty]
        configurationName: github-property-definitions
        secretName: github-property-definitions-token
        secretKey: token
```

- `valuesOwnedFeatures` **replaces** the list the platform already has, it does not add to it.
- With `tenantStore.enabled: false` the token gets **no** default permission, so it holds exactly what is named. The primary
  token, which tenants read, never gets `organization_custom_properties: admin`.
- Order on a cluster: (1) the `definitions` token instance; (2) the `definitions` github-provider-kog-config instance; (3)
  `github-property-definitions` with `publishToChildren: false`; (4) add `repository_custom_properties: write` to the **primary**
  token's `permissions`; (5) only then `publishToChildren: true`. Doing 5 before 4 makes tag writes be refused with 403 until the
  new token arrives.
- The definitions are orphaned on removal: turning the component off leaves them on GitHub.
- An extra instance is emitted only with its primary, so `features.githubProviderKogConfig` also renders the primary's two
  Configurations (`github-blueprints-config`). On a cluster that applied those by hand, read the warning above first.

On `helm upgrade` a feature that differs from its default must be listed in `valuesOwnedFeatures` (see above).

## `registryAuth`

core-provider pulls every component chart **in-cluster** (and the umbrella's
self-reconcile pulls this installer chart), so a private/authenticated OCI registry
needs credentials beyond your local `helm registry login`:

```yaml
registryAuth:
  enabled: true
  username: <registry-user>
  passwordRef:
    name: <secret-name>
    namespace: ""          # empty = namespaces.krateo
    key: <secret-key>
  insecureSkipVerifyTLS: false
```

When enabled, every component CompositionDefinition **and** the installer's own get
`spec.chart.credentials` (rendered by `inst.chartExtras` in
[`_helpers.tpl`](../chart/templates/_helpers.tpl));
`insecureSkipVerifyTLS` maps to `spec.chart.insecureSkipVerifyTLS` independently of
auth. Required for the private `oci://ghcr.io/krateo-agentiko/charts` agent pins;
`krateo-platformops/*` is public.

### Multiple registries — `registryAuth.registries`

The global `username`/`passwordRef` above are applied to **every** component, so they
authenticate at most one registry, and the token is attached to every component's pull —
including a component pointing (via `repo`) at a different registry. For installs that pull
from **more than one authenticated registry**, use `registries` instead — credentials keyed
by registry base:

```yaml
registryAuth:
  registries:
    - repo: oci://ghcr.io/krateo-platformops/charts   # the platform tier (ociRepo)
      username: <user>
      passwordRef:
        name: platform-registry-pull
        key: token
    - repo: oci://ghcr.io/krateo-agentiko/charts       # the agent tier
      username: <user>
      passwordRef:
        name: agentiko-registry-pull
        key: token
```

Each component's credentials are selected by matching its **effective registry base** (its
`repo` override, else `ociRepo`) against `registries[].repo`. Two consequences:

- **Multiple authenticated registries** are now expressible (one entry each).
- **No over-sharing.** A component whose registry has **no** entry gets **no** credentials —
  so a token is never presented to a registry it does not belong to. (A component pulling
  from a public registry needs no entry.)

When `registries` is set, the global `username`/`passwordRef` are **ignored** (registry-keyed
mode). When it is empty (the default), the legacy global behaviour is unchanged, so existing
installs are unaffected. `insecureSkipVerifyTLS` stays a global toggle; a `registries[]` entry
may raise it for its own registry.

## `vertexAI`

Opt-in: `enabled` defaults to `false`. Enabling it needs a credential you chose: `secretName`
(a Secret holding a JSON credential file) or `ambient: true` (the identity the
cluster gives the pods, such as the GKE node service account, which is an ambient credential).
With neither, the render is refused, naming both keys; the check runs in the umbrella render
(`helm template` / `helm upgrade`), never when `enabled` is false or `localModel` is on. The
value is injected verbatim (including `false`) as `spec.vertexAI` into every component pinned
`agent: true`, plus the model owner (`modelOwner: true`) —
`model-configs`, which uses it to render the fleet's ModelConfigs with provider
GeminiVertexAI when enabled, plus every agent, which uses it to set its pods up for the matching
credentials:

- `projectID` — **required when enabled**, no default: your GCP project hosting Vertex.
- `location` — `global` by default (Google's recommended cross-region routing for
  Gemini; override for regional data residency).
- `secretName` / `secretKey` — a k8s Secret holding a GCP JSON credential file (a
  service-account key, or a workload identity federation credential config) under
  `secretKey`; the agent pods mount it and point `GOOGLE_APPLICATION_CREDENTIALS` at it, so it
  works on any cluster (kind/EKS/on-prem). Used in preference to `ambient`.
- `ambient` — default `false`. `true` opts in to the identity the cluster gives the
  pods when `secretName` is empty (GKE: node service account via the metadata server, needing the
  `cloud-platform` scope and an `aiplatform.*` role). Read by the installer only; not passed into
  the component specs. **An install that relied on the node identity must set
  `ambient: true`, or its next upgrade is refused.**

## `localModel`

Opt-in (default off); when enabled it **takes precedence over `vertexAI`** in Pass B:
the model owner (`model-configs`, `modelOwner: true` in the pins) renders **every** slot in
its `models` map — `gemini-flash`, `gemini-pro` — as provider Ollama pointing at `host` with
model id `model`. Nothing else needs wiring: each agent already references a slot by name
(`componentValues.<agent>.modelConfig.name`), and on this path every one of those slots is a
local-LLM ModelConfig, so the whole fleet runs on the one local model with no per-agent-chart
change. Use a tool-calling-capable model (`qwen3.6` is the default; `gemma ≤ 3` cannot
tool-call).

## Gemini API key — the Vertex-free path

A third LLM option, for clusters with **no GCP/Vertex** (any distribution — EKS, AKS, on-prem,
kind). It runs the same Gemini models as the Vertex path but authenticates with a plain
[Google AI Studio](https://aistudio.google.com/apikey) API key instead of ADC, and it lives at
the **gateway**, so it needs `features.agentGateway` on (the gateway holds the key; no agent
does). Set two things together:

- `vertexAI.enabled: false` — this is the selector. It stops the installer injecting
  `llm.vertexai.*` into the gateway, and reaches every agent verbatim so their pods get
  `GOOGLE_GENAI_USE_VERTEXAI=0` — without it a Vertex-shaped call carrying an API key is
  rejected `401 API keys are not supported by this API`.
- `componentValues.agentgateway-policies.llm` — point the gateway's LLM upstream at Gemini and
  the key:

  ```yaml
  componentValues:
    agentgateway-policies:
      llm:
        provider: gemini
        gemini:
          auth:
            secretRef:
              name: gemini-api-key   # an out-of-band Secret you create; its `apiKey` key holds the AI Studio key
              key: apiKey
  ```

The fleet's ModelConfigs stay **gateway-routed** (provider `OpenAI` → the gateway `/llm/v1`
route), so the key sits in exactly one place. `llm.provider: auto` already resolves to `gemini`
once no Vertex project is present — it is pinned above for clarity. Pair it with
`tracing.enabled: true` (needs `agentgateway-policies ≥ 0.1.10`) to export the `/llm/v1` route's
`gen_ai.*` token/cost spans to ClickStack. Full profile:
[`examples/agent-gateway-apikey`](../examples/agent-gateway-apikey/README.md).

## Who may use the ClickHouse tool (`mcpServerSubjects.clickhouse-mcp-server`)

Access to the gateway's `clickhouse-mcp-server` must be granted to named groups. When the server is installed and you wrote nothing for
it, the installer names the administrators, exactly as `adminsGroups` lists them (the same subjects as the audit-read binding), and,
when `alert-provider` is installed, `krateo:alert-provider`, the login of the automatic incident analysis. To give others
telemetry from the agents that use this tool, `clickstack-agent` and `incident-agent` among them, add their group.

The installer adds no other form of a name. With full-path group claims, list the paths in `adminsGroups` (`/admins`; during the
transition both), as *Group names have two forms* below describes; otherwise the Keycloak administrators are not let in.

To add a group, write the whole entry. What you write replaces the installer's, so keep the administrators and, if you have it,
`krateo:alert-provider` in it:

```yaml
componentValues:
  agentgateway-policies:
    mcpServerSubjects:
      clickhouse-mcp-server:
        groups: [admins, sre, "krateo:alert-provider"]   # with full-path groups: /admins, /sre
```

An entry that names nobody (`{}`, `null` or `groups: []`) is refused by the chart. If the installer can name nobody, it writes
nothing and `krateo-withheld-report` says why under `not-derived/agentgateway-policies`.

## `features.agentGateway` — JWT auth, per-user RBAC and guardrails for the agent fleet

Opt-in, `false`. Without it a kagent agent sees one static identity for every caller, and
anyone who can reach an agent can make it run any tool it owns. Turning it on puts an
agentgateway data plane in front of the fleet and makes the **calling user's** JWT (issued by
`authn`) the thing every access decision is keyed on — through every hop:

```
user ──▶ gateway ──▶ kagent-controller ──▶ agent ──▶ tool
                                             └──▶ sub-agent
```

Enabling it is a **breaking change for existing callers**: a valid token becomes mandatory.
That is why no upgrade turns it on.

### What the flag installs, and what it wires

| | |
|---|---|
| `agentgateway-controller` | The Gateway API CRDs, the agentgateway CRDs and the agentgateway controller — the upstream charts from `oci://cr.agentgateway.dev/charts` (the registry the agentgateway install docs publish), wrapped only so they can be a Composition. Separate from the policies component because helm maps every kind in a manifest before applying any of it, so the release shipping the Gateway API CRDs can carry no Gateway API resource. |
| `agentgateway-policies` | The `GatewayClass`, the agent `Gateway`, the routes to the controller / the agents / their MCP servers, and the JWT + authorization policies. Deps: `agentgateway-controller` + `kagent`. |
| `kagent` (wired) | `controller.auth.mode=trusted-proxy` + `userIdClaim`, so it trusts and forwards the caller's token instead of stamping a static `admin@kagent.dev`; and `proxy.url`, so agent egress flows back through the gateway. |
| every agent (wired) | `agentgateway.enabled: true` (`KAGENT_PROPAGATE_TOKEN` in the pod), so each re-attaches the caller's token to its own outbound MCP/A2A calls. |
| `frontend` (wired) | the same `agentgateway.enabled: true`. The portal is not an agent but it *is* a caller: the flag points its Autopilot A2A requests at the gateway instead of kagent-ui, which is the only way the user Bearer they carry is ever validated. The gateway's browser-reachable origin reaches it through the ordinary exposure model — `agentgateway-policies` is an `expose: true` peer with `configKeys: [AUTOPILOT_API_BASE_URL]`, exactly like authn/snowplow/sse-proxy — and the frontend chart appends the A2A path. |
| `agentgateway-policies` (wired) | `cors.enabled: true`. That portal call is a cross-origin *browser* call, so the gateway has to answer the unauthenticated `OPTIONS` preflight the browser sends first; its own authorization policy would `403` it and the rail would never start. Only the preflight is short-circuited — a real request with no or a bad token is still `403`/`401`. Plus, when `vertexAI.enabled`, `llm.vertexai.projectId`/`region` (and the SA-key Secret when set), so the guardrail route reaches the same provider the agents were reaching directly. |
| `model-configs` (wired) | `agentgateway.enabled: true`, from which the chart derives `agentgateway.modelRoute` — every ModelConfig it owns is rendered as provider `OpenAI` with `openAI.baseUrl` at the gateway's `llm` route, so the whole fleet's model calls go through it. This is what makes anything attached to that route act at all — the **guardrails** today, and rate limits, token budgets, cost controls, model aliases or failover if they get added: they are `backend.ai` policies and only run on a route whose backend declares an LLM provider, so an agent calling Gemini directly is invisible to every one of them. The route URL is **composed by the installer** from the values that actually render the Gateway and its route (`agentgateway-policies`' `gateway.name`, `gateway.port`, `llm.routePrefix`, plus `namespaces.krateo`) and filled if-absent into `agentgateway.modelRoute.url`, so one file decides it; the chart's own default is the fallback for a standalone install, and `componentValues.model-configs.agentgateway.modelRoute.url` still overrides both. The chart derives the route OFF on a `localModel` install, whose ModelConfigs deliberately point at an in-cluster Ollama while the gateway's default upstream is Gemini. **If you set `componentValues.agentgateway-policies.llm.enabled: false`** there is no LLM route on the Gateway at all, and the installer follows it — it fills `componentValues.model-configs.agentgateway.modelRoute.enabled: false` so the ModelConfigs go straight back to the provider instead of 404ing on a route that no longer exists. There is no second flag to keep in sync by hand. |

The agent and controller entries are what make **tool** and **delegation** RBAC possible at all;
without them only "which agent may this user reach" is enforceable. The `model-configs` entry is
what makes the guardrails inspect anything. All of them are injected
**fill-if-absent**, so a
`componentValues` override wins on every leaf — including `componentValues.kagent.kagentapp.proxy.url`.
This is the opposite of the exposure/vertexAI wiring, which stays authoritative.

### Everything else is the charts' own values

There is no second copy of the policies chart's surface in this chart: every setting — the gateway
name and port, the JWKS endpoint, the claims, all three RBAC layers and every guardrail knob — is
`componentValues.agentgateway-policies`, with the defaults chosen by that chart. The installer
reads `gateway.name`/`gateway.port`, `jwt.userClaim` and the `llm` block back out, so `proxy.url`,
the controller's claim, `alert-provider`'s A2A URLs and `model-configs`'
`agentgateway.modelRoute` (both its `url` and, when `llm.enabled` is off, its `enabled`) all follow
an override of them.

```yaml
componentValues:
  agentgateway-policies:
    endpointRules:                     # layer 1: who may reach which agent
      - agents: [installer-agent, core-provider-agent]
        subjects: { groups: [admins] }
      - agents: [autopilot, clickstack-agent]
        subjects: { groups: [admins, devs] }
    mcpServers:                        # layer 2: which tools — and the routes that reach them
      - name: kagent-tools
        port: 8084
        toolRules:
          - tools: [k8s_apply_manifest, k8s_delete_resource, helm_upgrade]
            subjects: { groups: [admins] }
    subAgents:                         # layer 3: who may delegate to which agent
      - name: installer-agent
        subjects: { groups: [admins] }
```

Guardrails are the one part that is **on** by default, because the regex layer costs under a
millisecond and has no external dependency. Two flags, meaning two different things:

```yaml
componentValues:
  agentgateway-policies:
    guardrails:
      enabled: false                   # drop the guards; traffic still goes through the gateway
    llm:
      enabled: false                   # drop the route too — agents go back to direct calls
```

The split is deliberate: `llm` is the AI backend and the route the agents' model calls arrive on,
and it is where every other `backend.ai` policy would attach (rate limits, token budgets, cost
controls, model aliases, failover). Guardrails are its first consumer, not its owner. Enabling the
guards with `llm.enabled: false` and no `guardrails.targetRefs` is a render-time failure rather than
a silently inert policy.

Or keep it on and add an ML moderator — the template lives in your cloud account, so the platform
only carries the wiring:

```yaml
componentValues:
  agentgateway-policies:
    guardrails:
      regex:
        harmfulContent: { enabled: true }        # ships off: its vocabulary overlaps platform work
      googleModelArmor:
        enabled: true
        templateId: autopilot
        projectId: my-gcp-project
        location: <region>                       # a template is REGIONAL
      webhook:                                   # or your own DLP service
        enabled: true
        backendRef: { name: acme-dlp-guardrail, port: 8000 }
        failureMode: FailClosed
      llm:
        callerAuth:
          subjects: { groups: [platform-operators] }   # who may spend provider budget
```

The RBAC defaults, with no rules set, authenticate every caller and gate nothing.

**Group names have two forms.** The `groups` above are bare Keycloak group names. Krateo is moving group
claims to full paths (`/admins`, `/org-a/dev`). During the transition a rule must list both forms,
for example `groups: [admins, /admins]`, for a temporary dual window of about 26 hours (one 24h authn
certificate lifetime plus margin); a later cleanup removes the bare names. The installer's own
group-valued keys are lists for the same reason: `adminsGroups` (default `[admins]`) and
`componentValues.<component>.readerGroups`. The platform switch is `groupsFullPath` (default `false`),
which feeds `krateo-keycloak-realm`, selfservice's `groups-full-path` platform key and, through
selfservice, `child-sso-federation`; `groupsFullPathTransition` (default `false`, requires
`groupsFullPath: true`) marks the dual window. Both are inert at their defaults, and turning them on is a
coordinated, separately approved step. No Kubernetes object name is derived from a group string, so a
leading `/` needs no name handling; a group is only ever an RBAC subject.

Ten things worth knowing before turning it on:

- **The gateway's Service is not this chart's to flip.** The agentgateway controller creates the
  proxy Service from the `Gateway`, so `agentgateway-policies` is named directly in the exposure
  template (not a pin field) to skip the service-flip: the exposure layer *reads* that Service
  (and routes to it under `exposure.type: Gateway`) but never writes a `service` value the policies
  chart has no key for. It is a `LoadBalancer` by default, so
  `AUTOPILOT_API_BASE_URL` resolves on any cluster with an LB controller; without one (kind), pin
  `componentValues.frontend.config.AUTOPILOT_API_BASE_URL` to a reachable **origin** — the frontend
  chart adds the path — and keep `componentValues.agentgateway-policies.cors.allowOrigins` in step
  with the portal's own origin.
- **Three settings say which websites may read an answer in a browser.** They only tell browsers who may
  read and aren't access control: a request is judged by its sign-in or token, not by the website it comes
  from.

  | Setting | Without the key | Empty list | `*` |
  |---|---|---|---|
  | `componentValues.agentgateway-policies.cors.allowOrigins` | every website; in path mode with HTTPS only `https://<exposure.tls.host>` | no website; in path mode with HTTPS as without the key | every website; in path mode with HTTPS as without the key, and refused beside addresses |
  | `componentValues.snowplow.cors.allowedOrigins` | every website | refused | every website |
  | `componentValues.authn.cors.allowedOrigins` (authn 0.128.0 and later) | every website | refused | every website |

  Path mode with HTTPS means `exposure.type: Gateway`, `exposure.gatewayMode: path`, `exposure.tls.enabled`
  and `exposure.tls.host`. The Installer then writes the gateway's address by itself. Addresses of your own
  win over it, and the host isn't added to them. It never writes an address for snowplow or authn.

  A refusal in `helm upgrade` shows the whole sentence. After a change to the Installer object itself, the
  object's condition `ChartRenderable` is `False` with the reason `TemplateRefused`, and it names only the file
  and the line, for example `installer/templates/browser-origins-guard.yaml:31`. Events and logs don't say more.
  This shows the whole sentence. Put in the Installer's version and your cluster's Kubernetes version, for
  example `1.36.0`:

  ```sh
  kubectl -n krateo-system get installers.composition.krateo.io installer -o jsonpath='{.spec}' |
    helm template installer oci://ghcr.io/krateo-platformops/charts/installer --version <version> \
      --kube-version <kubernetes version> -n krateo-system -f -
  ```

  Until the value is corrected, the platform goes on as it was, but the Installer applies no other change.
- **`mcpServers` is load-bearing.** With `proxy.url` set, every agent's MCP call is rewritten
  through the gateway, so an in-cluster server missing from that list `404`s and its agents lose
  every tool. If you replace the chart's list, cross-check it against
  `kubectl -n krateo-system get remotemcpserver`. To *add* a server, use `extraMcpServers`, which
  appends to the default list instead of replacing it.
- **External MCP servers are proxied too, as `extraMcpServers` entries with `external.host`**
  (chart >= 0.7.0; the installer ships `flux-schema-mcp-server` this way, replacing the earlier
  rule that external servers must not be listed). `name` is an in-cluster alias, and `port` and
  `path` are the **upstream's**, not the gateway's: the RemoteMCPServer URL is
  `http://<name>.<namespace>:<gateway.port><path>`, so the gateway's port appears there and the
  upstream's (443) does not. TLS to the host is always on and verified. A public catalogue whose
  tools kagent lists without a token needs `anonymousDiscovery: true`, which admits only
  `initialize`, `notifications/initialized` and `tools/list` without a token, on that entry's front
  route; `tools/call` stays token-only. The proxy pods need egress to the host on 443. Roll this
  chart first and flip the RemoteMCPServer second.
- **A per-server rate limit is opt-in, and a refusal is NOT an HTTP 429.** Set
  `rateLimit: {requestsPerMinute: N, burst: M}` on any `mcpServers` / `extraMcpServers` item (it is
  off when absent). One bucket per JWT subject, per proxy replica, counting every HTTP request to
  that server, not only `tools/call`. **Verified on both agentgateway v1.7.0 (the pinned controller,
  0.3.3) and v1.8.1:** a refused `tools/call` is returned as **HTTP 200** with plain JSON (not SSE) and
  a result with `isError: true` and the text "rate limit exceeded (retry after Ns; limit L,
  remaining 0)", plus the `x-ratelimit-limit`, `x-ratelimit-remaining` and `x-ratelimit-reset`
  headers. **There is no 429, on either version.** Searching logs or dashboards for 429 finds nothing
  while every request is being refused, which reads as "rate limiting is off". Enforcement is per
  `jwt.sub`: one user being refused does not refuse another, and a route with no limit is never
  refused.
  A method other than `tools/call` (`tools/list`, `ping`) past the limit gets HTTP 200,
  `application/json`, JSON-RPC error `-32003` with the message "rate limit exceeded", **no**
  `isError`, and the same `x-ratelimit-*` headers. Every refused row in the access log carries
  `reason=RateLimit` and no served row does (7 of 7 and 0 of 5). All of this is measured on **both**
  v1.7.0 (controller 0.3.3) and v1.8.1 (controller 0.5.1), 10/10 checks each, with the proxy version
  asserted from the pod image (the agentgateway-policies regression script, agp PR #183).
- **The chart removes agentgateway's three standard log attributes, and what that does depends on the
  proxy.** `frontend.accessLog.attributes.remove: [agentgateway.user, agentgateway.group,
  agentgateway.session]` is the chart's default (they carry email, group and session id). Measured
  on both versions: none of the three appears in any access-log row (225 and 231 rows scanned). The
  cause differs. **On v1.7.0 they are absent because the proxy never emits them, so the `remove` is
  inert. On v1.8.1 the proxy emits them and the `remove` is what keeps them out.** So a controller
  bump from 0.3.3 to a v1.8.x one is the point at which that `remove` starts doing work, not a no-op.
  A suggested starting point is `requestsPerMinute: 300`, `burst: 100`. That is a
  **measurement, not a default**: roughly 3x the busiest minute observed for one user on one
  cluster. It is not a capacity figure, and nothing in the schema sets it. The installer does not
  set a limit on `flux-schema-mcp-server`.
- **With `ingress` also on**, the edge blueprint already owns the Gateway API CRDs, an
  agentgateway controller and a `GatewayClass` of the same name — all cluster-scoped. The
  installer stands this feature's copies down (`controlPlane.*: false`,
  `gatewayClass.create: false`). The two dep chains are independent, so `agentgateway-policies` may
  fail its first apply or two while `gateway-api-crds` is still coming up; it converges on the
  next reconcile.
- **Turning it back off unwinds cleanly but not atomically.** Setting it `false` drops both
  components and removes the controller injections in the same reconcile; the controller rolls
  back to direct egress, and tool calls fail for the moment between the routes going away and the
  new controller pod being ready.
- **The gateway joins the critical path of every agent turn.** With guardrails on, the
  orchestrator's model calls go through it, so a `Gateway` that is not `Programmed`, a missing
  authorization clause on the LLM route, or an external guardrail that is unreachable with
  `failureMode: FailClosed` all surface as an agent that cannot answer. `openAIModeration` has no
  failure mode at all: a wrong key fails every turn with
  `503 processing failed: prompt guard failed`.
- **A guardrail rejection is not user-facing copy.** kagent streams, so the portal shows
  `LLM error: STREAM_ERROR … 403 Forbidden` rather than the guard's own `message`. The message is in
  the proxy log.
- **Guardrails cover the orchestrator, not yet the whole fleet.** Only `krateo-autopilot` is
  repointed (and with it the agents that share its ModelConfigs). Every specialist keeps its own
  direct provider path, so their prompts are unguarded until they are repointed the same way — a
  deliberate first step, since the rail users actually touch is Autopilot's and the blast radius of
  the whole fleet behind one gateway is a fleet-wide outage.

## `hitlApproval`

The coarse human-in-the-loop gate, injected as `spec.hitlApproval` into every
`agent` component — orchestrator and subagents alike (kagent ≥ 0.9.9 bubbles a
subagent's tool-approval interrupt up to the user's chat, so delegation does not
deadlock). `true` (default) pauses for approval before any mutating cluster tool;
`false` is autonomous remediation. A component may instead declare its own granular
`requireApproval: [tool, …]` list in the pins — then that exact list is threaded onto
the agent spec and the coarse boolean is skipped (the frontend-agent ships
`requireApproval: []` because its only mutating-shaped tool is a server dry-run).

## `bootstrap.*` and the engine subchart passthrough

`bootstrap.coreProvider.enabled` is fully specified in
[overview](./overview.md#overview); the subchart passthroughs (top-level
`core-provider:` values) apply **only** while it is `true` — the engine is a subchart,
not a component, so its knobs are *not* `componentValues` entries. The chart presets
`core-provider.otel.endpoint` to the collector daemonset Service (the only one with an
OTLP :4318 listener) so that flipping `core-provider.otel.enabled=true` at deploy time
is the whole story of turning on engine telemetry — don't also pass an endpoint.
